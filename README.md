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

The fake accepts `--bind` (default `127.0.0.1`, IPv4 loopback only),
`--farbspiel-port` and `--control-port` (both default `0`, choosing free ports;
explicit values 0..65535). Its control listener exposes `GET /state`, `GET /calls`
and `POST /control` with JSON. A control body selects `service: "farbspiel"`,
optional `state` (`settings`, `mqtt`, `running`, `lamps`), optional `queue` and
boolean `clear_calls`/`clear_queue`. Outcomes are `mqtt_disconnected`,
`foreign_end`, `timer_end`, `stale`, `internal_error`, `slow_reply` and
`connection_refused`; only the last two accept `seconds` in `(0,30]`.
For example, `{"service":"farbspiel","queue":["mqtt_disconnected"]}` disconnects
the next controller-bound request. The control listener refuses browser Origins.
The service listener additionally accepts explicit documentation-only fixture
hosts and maps them to its selected port; it keeps the real same-origin checks.

## Test

```sh
./scripts/test.sh
```

The script runs both suites and checks the page's inline JavaScript and scene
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

The implemented service and fake retain the v1.1 status shape, without a
`contract_version` discriminator. [The agreed v2 contract](docs/contract-v2.md)
is **agreed v2, not yet implemented**. It records the future status and write
contract; it is not evidence that v2 routes, fields or persistence guarantees
exist today. Contract changes go through the agreed contract review process
before implementation, with reader/fake compatibility and rollout gates intact.

Deployment is owned by nixcfg through an immutable pinned lightycon input.
That module supplies deployment-specific network options, lamp topics,
credentials, state-directory provisioning and packaged assets. Update and review
the pin there through its normal controls; preserve the previous source pin and
compatible state for rollback. No deployment configuration or household topology
belongs here. Bootstrap does not change release versions, historical metadata
or deployment pins; calendar-version adoption needs its own approved migration.

Licensed under [GNU AGPL version 3](LICENSE).
