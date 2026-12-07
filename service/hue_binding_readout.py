"""Read private Hue binding candidates as the stopped service's identity.

No enrollment, key creation or device writes. Only counts and fixed refusal
words leave stdout; candidate identifiers stay in a new private output file.
Importing performs no I/O.
"""

from dataclasses import asdict
import json
import os
import stat

from . import v3_runtime as v3
from .adapters import hue
from .adapters.base import canonical_bytes
from .ha_route_check import Parser, Refused, stopped_runtime


def candidates(resources):
    """Deterministic proposals, never a reviewed spatial/physical allowlist.

    Resource ownership must resolve completely. Names and physical roles are
    conservative placeholders; the operator reviews them and channel order.
    Unrepresentable areas refuse the entire readout, never a partial file.
    """
    result = []
    for identity, area in sorted(resources["entertainment_configuration"].items()):
        elements = []
        for index, service_id in enumerate(sorted(hue._services(area))):
            service = resources["entertainment"].get(service_id, {})
            light_id = hue._ref(service.get("renderer_reference"), "light")
            device_id = hue._ref(service.get("owner"), "device")
            light = resources["light"].get(light_id, {})
            device = resources["device"].get(device_id, {})
            if (service.get("renderer") is not True or hue._ref(light.get("owner"), "device") != device_id
                    or not isinstance(device.get("services"), list)
                    or {("light", light_id), ("entertainment", service_id)} - {
                        (r.get("rtype"), r.get("rid")) for r in device["services"] if isinstance(r, dict)}):
                raise Refused("unsupported-area")
            elements.append(hue.HueElement(index, f"Element {index + 1}", "other", "outer",
                                           service_id, light_id, device_id))
        channels = tuple((channel_id, index) for index, channel_id in enumerate(
            sorted(c["channel_id"] for c in area["channels"])))
        binding = hue.HueBinding(identity, tuple(elements), channels, tuple(range(len(channels))))
        # Ownership is resolved above. Physical roles and the TV path require
        # operator review; never infer those from product names or coordinates.
        value = json.loads(canonical_bytes(asdict(binding)))
        v3._hue_binding(value)
        result.append(value)
    return result


def output_directory(path):
    target = v3._path(path)
    v3._directory(target.parent)
    if target.exists() or target.is_symlink():
        raise Refused("output-exists")
    return target


def write_private(target, value):
    raw = canonical_bytes(value)
    if len(raw) > v3.MAX_CONFIG_BYTES:
        raise Refused("size-limit")
    # Pin the checked parent inode; never follow or replace an existing entry.
    v3._directory(target.parent)
    directory = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(directory)
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise Refused("unsafe-output")
        fd = os.open(target.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_NONBLOCK,
                     0o600, dir_fd=directory)
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.fsync(directory)
    finally:
        os.close(directory)


def execute(args, *, environ=None, clock=v3.clock, wait=None, transport_factory=hue.HueHTTPS):
    try:
        source = dict(os.environ if environ is None else environ)
        source.update({v3.SWITCH: "1", v3.CONFIG: args.config})
        if args.state_directory:
            source[v3.STATE] = args.state_directory
        config = v3.load_config(source)
        target = output_directory(args.output)
        row = next((r for r in config.lights if r.public.adapter.light == args.light), None)
        if row is None or row.public.adapter.adapter != "hue" or not row.options:
            raise Refused("hue-not-configured")
        if row.public.adapter.listed_only:
            raise Refused("listed-only")
        route = next((r for r in row.routes if r.route == "direct"), None)
        if route is None or route.endpoint is None:
            raise Refused("direct-bridge-required")
        with stopped_runtime(config):
            owner = v3._controller_owner("hue", route.endpoint)
            root = config.state_dir / "controllers"
            directory = root / owner
            v3._directory(root)
            v3._directory(directory)
            # Only the stored authority is allowed; never read a deployment
            # credential or fall back to another identity or unpaired request.
            custody = v3.CredentialCustody(None, directory / "authority", owner, clock, format="hue")
            material = custody.load()
            if material is None:
                raise Refused("not-paired")
            authority = v3._json(material)
            transport = transport_factory(f"https://{route.endpoint.address}:{route.endpoint.port}",
                bridge_id=row.options["bridge_id"], bridge_mac=row.options["bridge_mac"],
                load_credentials=lambda: authority)
            bridge = hue.HueBridge(transport, owner=owner, clock=clock, **({"wait": wait} if wait else {}))
            try:
                deadline = clock().mono + 12
                resources = {kind: bridge._read(kind, deadline) for kind in
                             ("entertainment_configuration", "entertainment", "light", "device")}
                try:
                    bindings = candidates(resources)
                except Exception:
                    raise Refused("unsupported-area") from None
                write_private(target, dict(bindings=bindings))
                return dict(areas=len(bindings), counts=[dict(elements=len(b["elements"]), channels=len(b["channels"]))
                                                        for b in bindings]), 0
            finally:
                bridge.close()
    except Exception as error:
        # Never stringify a transport/storage/config exception or private row.
        word = (error.args[0] if type(error) is Refused else error.word if isinstance(error, hue.AdapterError)
                else "operation-failed")
        allowed = {"output-exists", "unsafe-output", "size-limit", "hue-not-configured", "listed-only",
                   "direct-bridge-required", "not-paired", "unsupported-area", "unsafe-runtime-lock",
                   "v3-runtime-must-be-off", "device-unreachable", "deadline-exceeded"}
        return dict(error=word if type(word) is str and word in allowed else "operation-failed"), 2


def main(argv=None):
    parser = Parser(description=__doc__)
    parser.add_argument("--config", required=True, help="absolute v3 runtime config path")
    parser.add_argument("--light", required=True, help="configured public Hue light id")
    parser.add_argument("--state-directory", help="existing v3 state directory; otherwise STATE_DIRECTORY")
    parser.add_argument("--output", required=True, help="new absolute file in an existing owned 0700 directory")
    try:
        args = parser.parse_args(argv)
    except Refused:
        result, code = dict(error="invalid-arguments"), 2
    else:
        result, code = execute(args)
    print(json.dumps(result, separators=(",", ":"), allow_nan=False))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
