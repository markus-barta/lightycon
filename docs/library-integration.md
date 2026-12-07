# Library integration

## Storage-v3 controller integration

`service/library_v3.py` implements the contract-v3 §5 durable library. Construct
`Library(SnapshotStore(existing_state_directory), factory_catalogue, configs=...)`
with the complete trusted adapter configuration. A missing state directory fails
closed; a missing snapshot in an existing directory starts with defaults.
`APIv3` binds its controller lock and runtime capture to that library. Call
`commit()`, `transact()`, `save_background()` and `repair()` with the controller
lock released. Disk I/O uses the one store writer; final validation, the deadline
check, publication and coupled effects share the controller boundary. A late
rejected worker cannot clear a newer transaction's pending state or repair barrier.

After binding, `api.library.lock`, `api.lock` and `api.house.lock` are the same
RLock, for both the durable library and `MemoryLibrary`. The library's initial
state lock is replaced before requests or maintenance start. Runtime's startup
`LibraryPreview` deliberately does not rebind the writer: its projection only
reads the initial library during construction, before the serving API exists.

The library/controller lock order is admission/transaction serialization, then
the store writer (when needed), then the transaction fence guard (when needed),
then the shared controller state RLock, then any detached plan's private library
RLock. Skip locks that a path does not need; request and persistence workers
hold their own portions of this order. Never acquire a writer, serializer or
fence guard while holding the state lock. The operation-ledger lock is released
before state admission. A detached plan's `MemoryLibrary.view()` only copies its
private state under its own RLock and never calls back into the controller.

Keep `MemoryLibrary.lock` and `MemoryLibrary.serial` constructors on separate
source lines: creation-site lock tracers otherwise merge the serial-to-state
edge with the state-to-private-plan edge and report a false inversion. Binding
replaces the first lock only; it does not replace transaction serialization.

The v3 snapshot has exactly the nine v2 keys plus `light_states`, `scene_targets`
and `layout_overlays`, with `storage_version:3` and an independent 2 MiB limit.
V1/v2 imports retain their 128 KiB read ceiling and perform no startup write.
Unversioned v1.1 `{settings,last_end}` snapshots use the agreed v2 conversion,
including `warm` to `default`, and retain the original finite timestamp precision.
Stored timestamps keep their inherited precision; the recipe/geometry
four-decimal rule does not apply. V3's own stop timestamps are also stored at
full precision. Public output still applies the Time type's nearest-even
rounding to at most four fractional digits. Import failures log
only fixed labels: `stage=state field=settings.json check=import`.
Startup sweeps only private, service-owned regular crash temporaries with the
exact v2/v3 writer name patterns. It removes the temporary hardlink left by a
v2 backup crash before checking the retained backup's single-link invariant.
Unconfigured historical light state and overlays may be retained, and orphan
targets may be retained verbatim or removed. Candidates cannot invent or change
unconfigured state, targets or overlays. Listed-only policy masks the effective
house preference in runtime/status; library commits preserve its stored value.

Connection defaults follow each adapter's configured route, including an
explicitly configured optional Sky HA adapter; the reference Sky configuration
still selects direct. A refused restored mode/fallback logs only the fixed
`lightycon: saved connection preference refused` diagnostic. Startup continues
idle, retaining the stored preference. A refused restored HA mode stays selected
in the controller and blocks output with `400 ha-unbound`, including house and
pairing actions, unless an earlier §2 safety guard takes precedence. It cannot
silently use direct. A later valid, durable connection write or healthy restart
can apply the preference; a recovered observation alone cannot resume output.
A refused fallback alone does not block a healthy direct route. Status takes
mode and fallback from the effective applied configuration together, with the
refused HA selection overriding mode, while the saved preference stays intact.

Maintenance repairs first, even when settings/end are clean. Persistence failure
backs off for 1, 2, 4, 8, 16, 32, then 60 seconds, retaining the 60-second cap.
Only failure onset and recovery emit fixed diagnostics, without exception text;
success resets the delay. Busy writers keep pending work without starting a
failure streak. Explicit library writes still attempt once. `close()` stops
maintenance and attempts a final committed settings/end save or repair, bypassing
backoff, within a shared two-second budget. Native blocked I/O may outlive that
budget on its daemon writer; shutdown does not promise durability in that case.

Release note: a v3 build from before `f881d03` is not a rollback target for this
storage: its four-decimal timestamp validator can reject these snapshots. When
that older build rejects a snapshot, it starts with safe defaults, refuses
library writes with `persistence-failed`, and does not overwrite the file.

### V2 rollback and roll-forward

Stop the v3 process before rollback. **Set the live v3 `settings.json` aside** in
protected storage to preserve newer v3 state, then restore the exact private v2
backup as `settings.json` **before starting v2**. Do not start v2 against a v3
snapshot: its invalid-load path can save defaults over that file. Keep the
original backup and the protected v3 snapshot; a rollback does not merge them.
If the installation originated from v1 and has no v2 backup, prepare a reviewed
v2-compatible recovery snapshot before starting v2; never relabel v3 bytes as v2.

The pendant recovery journal has a separate rollback hazard: a journal containing
`no_profile_hold` fails the exact-key check in older code, which then treats the
journal as untrusted. Before starting that older pendant adapter, inspect the
lamp, preserve the current private journal with the rollback backup, and reset
the pendant journal to `{}` once while the service is stopped. This explicitly
discards its pending-write history; do not carry the newer journal into older
code unchanged.

Before roll-forward, stop v2; no state-file preparation is needed. V3 imports the
current v2 live snapshot. Its first write keeps the initial create-only
`settings-v2.json` untouched. If v2 changed the live bytes during rollback, v3
also creates `settings-v2.<sha256>.json` using the full lowercase SHA-256 of those
exact bytes and emits the fixed one-line diagnostic
`lightycon: v2 roll-forward backup preserved` once, after the backup exists and
its directory fsync succeeds. Both paths use private regular
files, file fsync, a create-only link, and directory fsync before replacing the
live snapshot. An identical content-named backup is verified and synced on retry;
a hostile object, different content or concurrent creator is refused without
overwrite. Commits and background saves continue normally after migration,
including after restart. An earlier rollback snapshot remains available under
its original name. When several backups exist, select the newest content-named
backup by modification time (mtime) that matches the intended rollback period;
verify that its full SHA-256 matches the filename and the recorded rollback
evidence. Content hashes do not encode order. The original `settings-v2.json`
is the initial import, not necessarily the latest rollback state. If times are
ambiguous or evidence does not match, establish the desired snapshot before
restoring it rather than guessing from the filename.

Library revisions can repeat with different content across rollback and
roll-forward. Readers must discard cached state and perform a full refresh after
a producer rollback/roll-forward; a cached revision alone cannot identify the
restored content. The protected v3 snapshot is separate evidence, not merged state.

Contract-v3 §11 A9 adapter recovery state is **outside library scope**. Each
adapter owns its separate recovery journal, including backoff, suspicion, epoch
and unresolved quarantine. Such journals must not use the library's exact
temporary-name patterns; no recovery journal belongs in the 12-key snapshot.

`service/library.py` implements the v2 library layer as a separate, device-free
module, connected to `farbspiel.py` through the callbacks below. The HTTP service,
German page and default fake expose the full v2 library. The frozen v1.1 fake
remains separate. Local integration does not authorize a producer rollout.

## Controller boundary

The production `Runtime` uses the producer's `ALLOWED_HOSTS` through its shared
request boundary. Omitting `Runtime(allowed_hosts=...)` inherits that policy;
an explicit value must contain exactly the same hosts (order does not matter),
or construction fails before state I/O. It is an assertion of the producer's
policy, not a second request filter. The former default `("127.0.0.1", "localhost")`
is not special: passing it explicitly must also equal the producer's hosts.

Create one `SnapshotStore(existing_state_directory)` and one `Library` per
controller. Do not accept a directory or filename from an HTTP request. Supply:

```python
library = Library(
    store,
    factory_catalogue,        # timestamp -> copies of all 31 unedited v2 entries
    lock=controller.lock,
    capture=capture_runtime,
    status=project_status,
    apply=apply_effects,
    consume=consume_operation,
    stale_exception=StaleOperation,  # omit if consume already raises LibraryError
    clock=clock.time,
    log=log,
)
```

The factory callback keeps shipped recipes immutable and resolves seasons at
the supplied timestamp. Overrides inherit the factory group and resolved season;
hidden entries keep their factory order. Never change the global factory map to
implement edits. Engine scene lookup must use the committed effective catalogue,
including hidden entries where the controller retains an idle selection.

All callbacks below run with the controller state lock held. They must be pure
reads or bounded state changes: no disk/network I/O, lock acquisition in the
opposite order, or synchronous handoffs. Call `request`, `save_background` and
`repair` with that lock **released**. Library requests and every persistence
writer acquire serialization locks before acquiring the state lock.

`capture_runtime()` returns a detached dict containing `settings`, `last_end`,
`running` and `sent` (the current `now.sent`). The ten settings fields and canonical
end/look labels must already be v2. The library snapshots and rebases against
current settings/end state; it never restores an old running state or generation.
The host must advance phase and process due timers before capturing runtime,
under this same state lock, so a due timer end precedes selection repair. Such
processing may schedule work but must not perform I/O in the callback.

`project_status(view, effects)` returns a complete detached StatusV2. `view` has
`programs`, `hidden_programs`, `favourites`, `chosen`, `library_revision` and
`library_pending`. `effects` is either None, or a proposed controller update as
described below. Projection must not change controller state. Overlay proposed
settings/last_end and stop/clear-sent behavior in both top-level playback and
`lights[0].playback`. Build aliases from one playback snapshot, with current phase
at server_time, current light readiness and the two runtime device references.
Read `library.view()` only with the controller lock held. Its copies always
contain the committed library; pending candidates are never exposed there.

`apply_effects(effects)` applies these instructions atomically under the same
lock after durable persistence:

| Field | Host action |
| --- | --- |
| `settings`, `last_end` | Install the projected values. Ordinary edits preserve user settings. Selection repair changes only program/transition/plays/direction and, when stopping a running scene, last_end. |
| `stop` | Advance/freeze phase at the current monotonic time, cancel running/timer state, queued looks, foreign work, retries and receipts; invalidate the handoff generation. Publish nothing and do not start a replacement. |
| `clear_sent` | Clear now.sent even when its named scene is not the selected one. Do not clear an unrelated sent snapshot. |
| `repaint` | Invalidate outstanding animation receipts/handoffs and request a repaint under the existing one-second floor. Preserve current phase, running timer and user settings. Schedule work; do not publish from this callback. |

`stop` never requests a look. `repaint` is true only for an active selected
recipe's changed kind/colours. Names, defaults, favourites and choice have no lamp
effect. Accepted no-ops still persist a new revision. An already hidden scene's
hide no-op does not cancel an unrelated pending look or reload defaults.

The host callback must not raise after partially applying instructions. An
unexpected callback/server exception yields `internal`, whose outcome is unknown;
only the fixed `persistence_failed` refusal promises in-memory library rollback.
The module emits only fixed diagnostics and returns no payload/path/exception on
refusal. It never publishes or automatically starts playback.

## HTTP and shared validation

Production v3 supplies the producer's existing `allowed_peer` and
`allowed_request` checks to `APIv3`, using the configured networks and Host
allowlist (including ports) for every API boundary. Standalone `APIv3` and the
v3 fake retain their loopback-only policy.

Keep the existing peer/Host/Origin/Sec-Fetch-Site boundary and exactly-one header
checks. Recognize only the nine exact paths in `ROUTES`. New routes require one
decimal Content-Length matching `[0-9]{1,4}`, at most 4096 bytes, no transfer
encoding, `X-Farbspiel: 1` and `Content-Type: application/json`. Enforce the limit
before reading; require exactly the declared bytes. Existing route limits stay
1024. GET on these write-only paths is 404. Unsupported methods retain their
existing refusal. No query, fragment, trailing-slash or alternate-path aliases.

Use `parse_body(bytes)` after the header/body boundary. It refuses invalid UTF-8,
non-object JSON, duplicate keys, nonfinite constants and oversize bodies before
operation consumption. Use `parse_operation(headers.get_all("X-Farbspiel-Op", []))`
before dispatch. Pass the parsed object and tuple (or None) to:

```python
code, body = library.request(path, value, operation)
```

Return that exact body/code with the existing JSON/no-store/nosniff headers.
Create returns 201 `{id, status}` only after durable commit; other successful
routes return 200 StatusV2. Every semantic route requires integer
`contract_version:2`, allows optional nonnegative integer `expect`, and uses the
exact contract action keys. Light routing is allowed only on favourites/chosen,
and only for pendant. Fixed refusal words are `bad_request`, `stale`,
`persistence_failed` and `internal` with codes 400/404, 409 and 500 respectively.

Supply the controller's existing shared operation-consumption callback as
`consume(operation, lane)`. It runs inside the controller serialization boundary;
all library routes use lane `library`. Semantic refusals, expect conflicts and
persistence failures consume their operation numbers. Do not roll back the
ledger/LRU. Pass the controller's stale exception class (or tuple of classes)
as `stale_exception`; only that exception from consumption is converted to
`LibraryError(409, "stale")`. Other unexpected exceptions remain `internal`.
`OperationLedger` is supplied for hosts/tests without an existing
ledger; do not install a second independent ledger beside the controller's.
Settings, play and library lanes share the 32-client LRU and retain independent
counters. No automatic replay, deduplication-result cache or new busy response.

Use the exported `valid_name`, `valid_colour`, `valid_entry`, `valid_catalogue`
and `valid_scene_input` helpers for **both** factory/status catalogue validation
and library validation. The engine's existing `valid_programs` can delegate to
`valid_catalogue`; the full catalogue call takes visible and hidden arrays, checks
their combined 63-entry bound and own capacity, and enforces ownership/order.
SceneInput and stored/effective entries pass the same recipe validator, including
canonical still defaults and the strict own-loop span. A settings plays override
is separate and may loop a 0/1-stop pingpong recipe with the agreed hard seam.
No input sorting, rounding, clamping, trimming or partial imports occur.

Use `encode_status(status)` for **every** final status serialization and for
the status inside a create response (serialize the enclosing `{id, status}`
object with the same JSON options; the 131072-byte bound is on StatusV2).
It bounds exactly the default escaped UTF-8 JSON serialization at 131072 bytes.
The entire projected successful status,
including both playback/favourite aliases, is checked before a library write and
again after rebasing. Library-only or snapshot-only size checks are insufficient.
Do not append response fields or change whitespace/escaping after preflight.
The successful response is the last validated projection, captured under the
commit lock before applying effects. It is not reprojected after publication;
clock/phase serialization growth cannot turn a committed change into a 400.
Projection must exactly match the status immediately after applying its effects
at the same clock instant: stop clears running/started_at/ends_at/sent, and
now.interval uses the candidate effective recipe. The integrated controller tests
compare the complete returned and applied snapshots, including both aliases.

## Storage, concurrency and recovery

Call `load()` only at startup and install its `(settings, last_end)` result with
running false, no timer, sent snapshot, retry or pending look. Missing/corrupt
state yields safe defaults. Invalid files remain untouched with a fixed
diagnostic. The trusted configured state-directory path is resolved once at
store construction, supporting systemd DynamicUser/StateDirectory symlinks.
Only bounded UTF-8 regular snapshot files are accepted. Snapshot, temporary and
backup files retain `O_NOFOLLOW`. Unknown storage versions are refused as a whole.
Import of unversioned
v1 data canonicalizes warm to default, derives scene defaults, initializes empty
library layers and six favourites, and performs no startup write. The first
explicit save preserves original v1 bytes in private, create-only
`settings-v1.json`; temporary write/fsync and create-only link prevent a partial
backup. An existing backup is never replaced. This filename agrees with the
parallel engine build's migration backup.
After the backup's file and directory fsync succeed, the pending legacy bytes
are released; later writes on that store neither resync nor recreate the backup.

Every snapshot has exactly storage_version, library_revision, settings, last_end,
scenes, builtin_overrides, hidden_builtins, favourites and chosen. Runtime pending
is not stored. The sole writer creates a private same-directory temporary file,
flushes, fsyncs the file, atomically replaces settings.json, then fsyncs the
directory. It cleans up only its own temporary file. Startup also sweeps regular
files owned by the service user matching exactly `.settings-<32 hex digits>`
and `.settings-backup-<32 hex digits>`; symlinks, directories, foreign-owned
files and other names are retained. Run startup load before starting any writer.
Cleanup failure emits a fixed diagnostic and does not invalidate saved state.
Settings and selection repair persist together, with no dangling IDs. Successful library calls survive
restart; failures never queue their rejected candidate for background retry.

Replace the old background `_save` path with `save_background(blocking=False)`;
retaining a second writer would violate ordering. It captures committed library/current
runtime only **after** acquiring the shared writer. It returns `(success,
saved_runtime)`. Clear dirty under the state lock only if success is true and
the current persisted settings/last_end still equal that returned capture.
Otherwise keep dirty. Background save failures never roll back accepted
settings/play. A busy writer immediately returns `(False, None)`: keep dirty
and try again next tick, without capturing runtime or changing repair state.
The final shutdown save may pass `timeout=remaining_drain_budget` to wait for
writer ownership within the shared two-second drain deadline. This bounds lock
waiting; an acquired writer still uses the existing synchronous filesystem calls.
Use `repair(blocking=False)` on that worker too; busy returns False and retains
the repair flag. The default blocking modes are for callers outside the
MQTT/timer worker that may wait for writer ownership. Try-lock avoids waiting
behind library I/O; a successful acquisition still performs synchronous disk
I/O, as the existing background save does. Keep today's pending-look priority and
bounded shutdown; do not call a synchronous library request from the MQTT/timer
safety worker.

During a library save, status keeps the prior library with pending true. Other
lanes, MQTT cancellation and timers may use the controller lock normally.
The module always recomputes effects against current runtime before publication.
It durably rewrites only if program, transition, plays, direction or last_end
changed in the staged snapshot. Other settings, including brightness presses,
remain current in memory and dirty for background persistence; they do not
exhaust the rebase cap. There are at most three candidate writes per request.
If coupled state continues changing, refuse with `persistence_failed` and attempt one committed
repair; never automatically retry that mutation. Changes only to sent/running
still recompute effects, even when the persistent snapshot needs no rewrite.
A queued library request stages against the latest committed revision;
an obsolete expect is refused. No library candidate affects default-look capture.

A failure after replace can leave the complete candidate on disk. The module
discards it in memory and attempts a fresh durable snapshot of committed library
plus current independent settings/end state, under the same writer. Failure
returns 500 persistence_failed regardless of repair outcome. If repair also
fails, `repair_pending` stays true and further library commits return the same
refusal. The controller's background worker must use `repair(blocking=False)`
until it succeeds, without waiting behind library I/O or retrying the rejected
mutation.
A successful fresh `save_background()` also repairs the committed image. Do not
retry library requests automatically. If the process crashes before repair is
durable, restart may find either complete snapshot; a failed directory fsync
does not prove the old disk image survived.
An invalidated candidate whose repair fails also returns `persistence_failed`,
since the rejected candidate may still be on disk. Unexpected callback failures
after a write schedule committed-state repair and return `internal`; the outcome
remains unknown if the host has already changed memory.

## Default-look intents and rollout

At creation of a user/timer/shutdown default-look intent, under the state lock,
call `capture_look(look, view["favourites"], view["chosen"])`. Store its detached
wire payload **in that intent**, and reuse it for both lamps, repeats and
reconnect retries. Never re-read the choice for an old intent. `warm` and
`default` capture the same chosen colour; serialize only the default label.
Initial choice is slot 4, Warm at 370 mired. ON uses fixed brightness 200 and
transition 2; off remains OFF/transition 2. Choosing/editing never turns lamps
on. Keep the existing foreign bare-ON correction at 427, without a brightness
override; do not route foreign colour/OFF intent through this helper.

The combined controller/fake exercise the same module and storage seam,
with isolated state and in-memory devices. Keep all existing environment,
loopback, request and capture guards. The fake adds one-shot file-fsync, replace and directory-fsync failures at that
seam without global monkeypatching; normal committed-state repair still runs.
Its pending-commit test proves the old library remains visible while status and
independent settings presses proceed. Run the complete local gate, then the
coordinator's combined reader/fake gates. Preserve both fake
pins. Producer v2 waits for **two consecutive reader releases** carrying the
dual reader and the contract review group's explicit readiness signal. Preserve
the prior artifact/state backup and reader rollback floor. No push, release,
deployment or version-migration work is part of this module handoff.
