"""Read private Nanoleaf panel membership using stored direct authority.

Only health and layout GETs are sent. Identifiers remain in a new private
candidate file; stdout contains counts, rotation/support classes or fixed
refusal words. Importing performs no I/O.
"""

from dataclasses import replace
import json
import os
import time
from types import SimpleNamespace

from . import v3_runtime as v3
from .adapters import nanoleaf as nl
from .adapters.base import DispatchContext
from .ha_route_check import Parser, Refused, configuration_message, stopped_runtime
from .hue_binding_readout import output_directory, write_private
from .nanoleaf_orientation_check import quiet_adapter


def execute(args, *, environ=None, clock=v3.clock, wait=None, transport_factory=None):
    resources = []
    try:
        source = dict(os.environ if environ is None else environ)
        source.update({v3.SWITCH: "1", v3.CONFIG: args.config})
        if args.state_directory:
            source[v3.STATE] = args.state_directory
        config = v3.load_config(source)
        target = output_directory(args.output)
        row = next((r for r in config.lights if r.public.adapter.light == args.light), None)
        if row is None:
            raise Refused("light-not-configured")
        if row.public.adapter.adapter != "nanoleaf":
            raise Refused("not-nanoleaf")
        if row.public.adapter.mode != "direct":
            raise Refused("not-direct")
        if row.public.adapter.listed_only:
            raise Refused("listed-only")
        with stopped_runtime(config):
            runtime = SimpleNamespace(config=config, clock=clock, resources=resources,
                                      journal_context=None, foreign=lambda *a, **k: None)
            factory = v3.AdapterFactory(runtime, accept_first_panels=False)
            try:
                # Never use the deployment credential as a fallback or create
                # a binding for an unpaired light. Check existing custody first.
                directory = config.state_dir / "lights" / row.public.adapter.light
                if not directory.exists() or not (directory / "credentials").exists():
                    raise Refused("not-paired")
                v3._directory(directory.parent)
                v3._directory(directory)
                v3._directory(directory / "credentials")
                custody = v3.CredentialCustody(None, directory / "credentials/authority",
                                             row.public.adapter.light, clock)
                if custody.load() is None:
                    raise Refused("not-paired")
                factory.check_other_routes(row)
                adapter = factory.nanoleaf(replace(row, credential=None),
                    transport_factory=transport_factory, wait=wait or time.sleep)
                resources.append(adapter.close)
                if adapter.quarantine_status() is not None:
                    raise Refused("adapter-quarantined")
                for surface in ("health", "layout"):
                    result = adapter.refresh(surface, context=DispatchContext(clock().mono + 12, lambda: True))
                    if result.error or result.outcome != "accepted" or result.cancelled:
                        raise Refused(result.error or "operation-failed")
                # read_layout() deliberately hides unconfirmed rotated geometry.
                # Membership must be read from the validated cache before that
                # projection; this grants no display or spatial authority.
                geometry = adapter._layout.geometry
                panels = geometry["panels"]
                emitting = sorted(p["id"] for p in panels if p["renderable"])
                angle = geometry["global_orientation"]
                rotation = str(int(angle)) if angle in (0, 90, 180, 270) else "other"
                supported = bool(emitting) and all(p["shape"] in (
                    "square", "triangle", "mini-triangle", "hexagon", "accessory") for p in panels)
                summary = dict(emitting=len(emitting), accessory=sum(p["shape"] == "accessory" for p in panels),
                               unknown=sum(p["shape"] == "unknown" for p in panels),
                               rotation=rotation, shapes_supported=supported)
            finally:
                failed = False
                for close in reversed(resources):
                    try:
                        close()
                    except Exception:
                        failed = True
                if failed:
                    raise Refused("cleanup-failed")
            write_private(target, dict(panels=emitting, rotation=rotation))
            return summary, 0
    except v3.ConfigurationError as error:
        return dict(error=configuration_message(error, "operation-failed")), 2
    except Exception as error:
        # Never stringify a private exception, row, authority or geometry.
        word = (error.args[0] if type(error) is Refused else error.word if isinstance(error, nl.AdapterError)
                else "binding-mismatch" if isinstance(error, v3.BindingMismatch) else "operation-failed")
        allowed = {"output-exists", "unsafe-output", "size-limit", "light-not-configured", "not-nanoleaf",
                   "not-direct", "listed-only", "not-paired", "unsafe-runtime-lock", "v3-runtime-must-be-off",
                   "device-unreachable", "deadline-exceeded", "binding-mismatch", "adapter-quarantined",
                   "bad-request", "unsupported", "cleanup-failed"}
        return dict(error=word if type(word) is str and word in allowed else "operation-failed"), 2


def main(argv=None):
    parser = Parser(description=__doc__)
    parser.add_argument("--config", required=True, help="absolute private v3 runtime config path")
    parser.add_argument("--light", required=True, help="configured public Nanoleaf light id")
    parser.add_argument("--state-directory", help="existing state directory; otherwise STATE_DIRECTORY")
    parser.add_argument("--output", required=True, help="new absolute file in an existing owned 0700 directory")
    try:
        args = parser.parse_args(argv)
    except Refused:
        result, code = dict(error="invalid-arguments"), 2
    else:
        with quiet_adapter():
            result, code = execute(args)
    print(json.dumps(result, separators=(",", ":"), allow_nan=False))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
