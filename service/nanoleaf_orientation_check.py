"""One-shot private DIRECT Canvas orientation check; importing performs no I/O.

Only a person looking at the panels can confirm orientation. This tool never
sets orientation_confirmed. Authority, geometry, effect names and snapshots
remain private. The emitting control square participates like every square.
"""

from contextlib import contextmanager
import json
import logging
import math
import os
import signal
import sys
import threading
import time
from types import SimpleNamespace

from . import v3_runtime as v3
from .adapters import nanoleaf as nl
from .ha_route_check import (Check as RouteCheck, Parser, Refused, configuration_message,
                             stopped_runtime, termination)


RGB = {"red": (255, 0, 0), "green": (0, 255, 0), "white": (24, 24, 24)}
BRIGHTNESS = 70
DISPLAY_EFFECTS = ("*Static*", "*Dynamic*")


@contextmanager
def quiet_adapter():
    loggers = [logging.getLogger(nl.__name__), v3.LOGGER]
    previous = [logger.disabled for logger in loggers]
    try:
        for logger in loggers:
            logger.disabled = True
        yield
    finally:
        for logger, disabled in zip(loggers, previous):
            logger.disabled = disabled


def pattern(adapter):
    """Use spatial play's cached conversion, before its orientation projection.

    Normalized emitting-footprint bounds define the bands: y <= 1/3 is red;
    otherwise x <= 1/3 is green; all remaining centers are dim white. Red wins
    the overlap. Accessories do not emit; the Canvas control square does.
    """
    adapter._require_uniform()
    layout = adapter._layout.read(adapter.clock())
    counts = dict.fromkeys(RGB, 0)
    pixels = []
    for point in layout.path["points"]:
        colour = "red" if point["y"] <= 1 / 3 else "green" if point["x"] <= 1 / 3 else "white"
        counts[colour] += 1
        pixels.append((int(point["id"][6:]), *RGB[colour]))
    # A degenerate strip cannot answer both parts of the operator's question.
    if not counts["red"] or not counts["green"]:
        raise Refused("layout-has-no-distinct-bands")
    words = [len(pixels)]
    for pid, r, g, b in sorted(pixels):
        words.extend((pid, 1, r, g, b, 0, 0))
    body = dict(write=dict(command="display", animType="static", loop=False,
                           palette=[], colorType="HSB", animData=" ".join(map(str, words))))
    return layout, body, counts


@nl._control
def dispatch(adapter, commands, *, deadline, operation, layout_revision=None):
    """Reuse the verified temporary-display, fencing and durable journal path.

    This operator-only entry does not change read_layout or apply_colours and
    never changes the adapter's orientation confirmation flag.
    """
    adapter._allow()
    def validate():
        if layout_revision is not None:
            adapter._require_uniform()
            if adapter._layout.read(adapter.clock()).revision != layout_revision:
                raise nl.AdapterError("cache-stale")
    validate()
    return adapter._dispatch(commands, None, deadline=deadline, operation=operation,
                             current=adapter._fence(operation["context"]), validate=validate)


class Check(RouteCheck):
    """Share HA check's bounded steps, read retries and signal-safe hold."""
    configuration_prefix = "operation-failed"

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.output = dict(light=None, rotation=None, panels=dict.fromkeys(RGB, 0),
                           steps=[], verdict="refused", restored=False)

    def read(self, adapter):
        context = self.context()
        kwargs = dict(credential=adapter._credential, deadline=context.deadline,
                      current=adapter._fence(context))
        state = adapter._request("GET", "/state", **kwargs)
        native = adapter._validate_state(state)
        effect = adapter._request("GET", "/effects/select", **kwargs)
        if not nl.valid_text(effect, byte_limit=96):
            raise Refused("invalid-current-effect")
        return dict(on=native[0], brightness=native[1], effect=effect)

    def confirm_restore(self, adapter, before):
        for attempt in (1, 2):
            same = self.retry("restore-readback", lambda: self.read(adapter)) == before
            if same:
                return
            self.output["steps"][-1]["outcome"] = "mismatch"
            if attempt == 1:
                self.wait(.5)
        raise Refused("restore-not-confirmed")

    def run(self, adapter, hold):
        for surface in ("health", "layout", "effect-list"):
            self.step(surface, lambda: adapter.refresh(surface, context=self.context()))
        self.step("admission", adapter._allow, "validated")
        layout, body, counts = self.step("pattern", lambda: pattern(adapter), "prepared")
        angle = layout.geometry["global_orientation"]
        self.output.update(rotation=str(int(angle)) if angle in (0, 90, 180, 270) else "other", panels=counts)
        before = self.step("snapshot", lambda: self.read(adapter), "recorded")
        # Reserved displays have no retrievable pixel snapshot; *Solid* cannot
        # be reselected through the closed native effect path either. Refuse
        # before any write instead of claiming a lossy restore is exact.
        if before["effect"] not in adapter._selectors.values() or not 1 <= before["brightness"] <= 100:
            raise Refused("snapshot-not-restorable")
        if self.stopped():
            raise Refused("interrupted-before-write")
        expected = [dict(on=True, brightness=BRIGHTNESS, effect=effect) for effect in DISPLAY_EFFECTS]
        commands = (("/effects", body, True),
                    ("/state", dict(on=dict(value=True), brightness=dict(value=BRIGHTNESS)), False))
        result, baseline, applied = None, None, False
        try:
            def apply():
                nonlocal result
                result = dispatch(adapter, commands, layout_revision=layout.revision, context=self.context())
                return result
            self.step("apply", apply)
            for attempt in (1, 2):
                baseline = self.retry("readback", lambda: self.read(adapter))
                if baseline in expected:
                    break
                self.output["steps"][-1]["outcome"] = "mismatch"
                if attempt == 2:
                    raise Refused("pattern-not-confirmed")
                self.wait(.5)
            applied = True
            self.step("hold", lambda: self.hold(hold), "completed")
            if self.stopped():
                self.output["steps"][-1]["outcome"] = "interrupted"
        finally:
            # Never clear or bypass quarantine, nor retry an uncertain write.
            if adapter.quarantine_status() is not None:
                raise Refused("adapter-quarantined")
            # A long hold can expire health. Refresh before the final comparison
            # so that admission waits cannot hide an intervening operator change.
            self.retry("restore-health", lambda: adapter.refresh("health", context=self.context()))
            fresh = self.retry("before-restore", lambda: self.read(adapter))
            accepted = result.components if result is not None else ()
            owned = [before]
            if accepted and accepted[0] == "accepted":
                for effect in DISPLAY_EFFECTS:
                    owned.extend([dict(before, effect=effect), dict(before, on=True, effect=effect)])
                if len(accepted) > 1 and accepted[1] == "accepted":
                    owned = expected
            # Firmware may switch between the two temporary-display selectors;
            # power and brightness must still match our acknowledged writes.
            if fresh not in owned or baseline is not None and baseline not in owned:
                self.output["verdict"] = "changed-by-someone-else"
                self.output["steps"][-1]["outcome"] = "changed-by-someone-else"
            else:
                if fresh != before:
                    state = dict(brightness=dict(value=before["brightness"]))
                    if before["on"]:
                        state["on"] = dict(value=True)
                    restore = (("/effects", dict(select=before["effect"]), False),
                               ("/state", state, False))
                    # Selecting an effect or setting brightness can turn panels
                    # on. Keep the final off write separate, as in set_power.
                    if not before["on"]:
                        restore += (("/state", dict(on=dict(value=False)), False),)
                    self.step("restore", lambda: dispatch(adapter, restore, context=self.context()))
                self.confirm_restore(adapter, before)
                self.restored = True
                self.output["verdict"] = ("failed" if not applied else
                                          "interrupted-restored" if self.stopped() else "passed")


def execute(args, *, environ=None, stop=None, clock=v3.clock, wait=None, transport_factory=None):
    source = dict(os.environ if environ is None else environ)
    stop = stop or threading.Event()
    check = Check(stop=stop, clock=clock, wait=wait)
    resources = []
    try:
        if not math.isfinite(args.hold) or not 0 < args.hold <= 60:
            raise Refused("invalid-hold")
        source.update({v3.SWITCH: "1", v3.CONFIG: args.config})
        if args.state_directory:
            source[v3.STATE] = args.state_directory
        config = check.step("configuration", lambda: v3.load_config(source), "validated")
        row = next((r for r in config.lights if r.public.adapter.light == args.light), None)
        if row is None:
            raise Refused("light-not-configured")
        check.output["light"] = row.public.adapter.light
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
                factory.check_other_routes(row)
                adapter = factory.nanoleaf(row, transport_factory=transport_factory, wait=wait or time.sleep)
                resources.append(adapter.close)
                check.run(adapter, args.hold)
            finally:
                failed = False
                for close in reversed(resources):
                    try:
                        close()
                    except Exception:
                        failed = True
                if failed:
                    raise Refused("cleanup-failed")
    except Exception as error:
        if check.output["verdict"] != "changed-by-someone-else" and (
                check.output["verdict"] != "refused" or any(s["step"] == "apply" for s in check.output["steps"])):
            check.output["verdict"] = "failed"
        message = (error.args[0] if type(error) is Refused else
                   configuration_message(error, check.configuration_prefix) if isinstance(error, v3.ConfigurationError)
                   else "operation-failed")
        check.output["steps"].append(dict(step="result", outcome=check.output["verdict"], message=message))
    check.output["restored"] = check.restored
    verdict = check.output["verdict"]
    code = (0 if verdict == "passed" else 3 if verdict == "changed-by-someone-else" else
            2 if verdict == "refused" else
            128 + (getattr(stop, "signal", 0) or signal.SIGINT) if verdict == "interrupted-restored" else 1)
    return check.output, code


def main(argv=None):
    parser = Parser(description=__doc__)
    parser.add_argument("--config", required=True, help="absolute private v3 runtime config path")
    parser.add_argument("--light", required=True, help="configured public light id")
    parser.add_argument("--state-directory", help="existing state directory; otherwise STATE_DIRECTORY")
    parser.add_argument("--hold", type=float, default=20, help="hold seconds, greater than 0 and at most 60")
    try:
        args = parser.parse_args(argv)
    except Refused:
        output = Check(stop=threading.Event()).output
        output["steps"].append(dict(step="arguments", outcome="refused", message="invalid-arguments"))
        print(json.dumps(output, separators=(",", ":")))
        return 2
    stop = threading.Event()
    with termination(stop), quiet_adapter():
        output, code = execute(args, stop=stop)
        print(json.dumps(output, separators=(",", ":"), allow_nan=False))
    return code


if __name__ == "__main__":
    sys.exit(main())
