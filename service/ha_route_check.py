"""One-shot private HA route check. Importing performs no I/O.

Use the runtime's parser, lock, binding ledger, recovery journal and HA factory.
Only fixed diagnostics and public inventory IDs leave this module. Snapshots,
service bodies, credentials and HA identity stay private and in memory.
"""

import argparse
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import replace
import fcntl
import json
import logging
import math
import os
from pathlib import Path
import re
import signal
import stat
import sys
import threading
import time
from types import SimpleNamespace

from . import v3_runtime as v3
from .adapters.base import AdapterError, DispatchContext, ERROR_STATUS
from .adapters.home_assistant import HAHTTPTransport, HomeAssistantAdapter, _mutation


BINDING_REFUSAL = "HA route requires a complete reviewed binding and a known profile"


class Refused(Exception):
    pass


def configuration_message(error, prefix):
    """Use log_startup's captured labels, never private inputs or error text.

    The runtime owns stage/field/check and validates the public light id when
    capturing the configuration context. Do not substitute the requested id.
    """
    return (f"{prefix} stage={error.stage} light={error.light} "
            f"field={error.field} check={error.check}")


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise Refused("invalid-arguments")


class OnceTransport(HAHTTPTransport):
    """The existing wire transport, with one credential read per check."""
    def _token(self):
        if not hasattr(self, "_authority"):
            self._authority = super()._token()
        return self._authority

    def forget(self):
        self.__dict__.pop("_authority", None)


@contextmanager
def stopped_runtime(config):
    """Hold the runtime's own lock through adapter cleanup; never start it."""
    fd = os.open(config.state_dir / "runtime.lock",
                 os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        if not (stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
                and stat.S_IMODE(info.st_mode) == 0o600 and info.st_nlink == 1):
            raise Refused("unsafe-runtime-lock")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refused("v3-runtime-must-be-off") from None
        yield
    finally:
        os.close(fd)


@contextmanager
def termination(stop):
    """Signals request cleanup, including repeated signals during restoration."""
    previous = {}
    def requested(number, frame):
        # A Python handler may interrupt Event.set() while its mutex is held.
        # Record only a flag; all waiting and cleanup happen outside the handler.
        if not getattr(stop, "signal", 0):
            stop.signal = number
    try:
        for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            previous[number] = signal.signal(number, requested)
        yield
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)


@contextmanager
def quiet_adapter():
    """The CLI emits one JSON result, including for retained-journal warnings."""
    logger = logging.getLogger(HAHTTPTransport.__module__)
    previous = logger.disabled
    logger.disabled = True
    try:
        yield
    finally:
        logger.disabled = previous


@_mutation()
def dispatch_look(adapter, commands):
    """Private operator use of the adapter's fenced, journalled batch path."""
    adapter._preflight_guard()
    adapter._allow()
    adapter._complete(None, adapter._dispatch(commands))


def control(raw):
    """Exact control projection, excluding timestamps, context and derived RGB.

    Off lights expose no active controls in HA. For on lights, compare the
    active native encoding and effect exactly, excluding derived encodings.
    """
    attrs = raw["attributes"]
    if raw["state"] not in ("on", "off") or attrs.get("assumed_state") is True:
        raise Refused("snapshot-not-restorable")
    if raw["state"] == "off":
        return dict(state="off", attributes={})
    mode = attrs.get("color_mode")
    effect = attrs.get("effect")
    keys = ["brightness", "effect", "color_mode"]
    if not effect:
        keys += {"hs": ["hs_color"], "rgb": ["rgb_color"],
                 "color_temp": ["color_temp_kelvin"], "xy": ["xy_color"],
                 "rgbw": ["rgbw_color"], "rgbww": ["rgbww_color"]}.get(mode, [])
    return dict(state=raw["state"], attributes={k: deepcopy(attrs[k]) for k in keys if k in attrs})


def plans(adapter, states):
    restore, look, expected = [], [], {}
    for entity, raw in states.items():
        snapshot = control(raw)
        attrs = snapshot["attributes"]
        mode, effect = attrs.get("color_mode"), attrs.get("effect")
        fields = {}
        original_on = raw["state"] == "on"
        if original_on and mode not in ("onoff", "brightness", "hs", "rgb", "color_temp") and not effect:
            raise Refused("snapshot-not-restorable")
        if original_on and mode != "onoff":
            brightness = attrs.get("brightness")
            if type(brightness) is not int or not 1 <= brightness <= 255:
                raise Refused("snapshot-not-restorable")
            fields["brightness_pct"] = brightness * 100 / 255
        if effect:
            fields["effect"] = effect
        elif mode in ("hs", "rgb", "color_temp"):
            key = {"hs": "hs_color", "rgb": "rgb_color", "color_temp": "color_temp_kelvin"}[mode]
            if key not in attrs:
                raise Refused("snapshot-not-restorable")
            fields[key] = deepcopy(attrs[key])
        if "transition" in adapter.client._service_fields.get("turn_on", ()) and raw["attributes"].get("supported_features", 0) & 32:
            fields["transition"] = 0
        restore.append(("turn_on" if original_on else "turn_off",
                        dict(entity_id=[entity], **(fields if original_on else {}))))
        wanted = deepcopy(snapshot)
        visible = deepcopy(fields)
        if not original_on:
            wanted["state"] = "on"
            service = "turn_on"
        elif "brightness_pct" in fields:
            brightness = 255 if attrs["brightness"] <= 127 else 26
            visible["brightness_pct"] = brightness * 100 / 255
            wanted["attributes"]["brightness"] = brightness
            service = "turn_on"
        else:
            wanted["state"], service, visible = "off", "turn_off", {}
        look.append((service, dict(entity_id=[entity], **visible)))
        expected[entity] = wanted
    # Validate the entire round trip before the first write. Unrepresentable
    # colours/effects/brightness are refusals, never lossy approximations.
    for service, body in restore + look:
        adapter.client.validate_call("POST", "/api/services/light/" + service, body)
    return restore, look, expected


class Check:
    configuration_prefix = "invalid v3 configuration"

    def __init__(self, *, stop, clock=v3.clock, wait=None):
        self.stop, self.clock = stop, clock
        self.wait = wait or time.sleep
        self.restored = False
        self.observed = {}
        self.output = dict(light=None, kind=None, route="ha", steps=[], timings={}, verdict="refused")

    def step(self, name, action, outcome="confirmed"):
        start = self.clock().mono
        row = dict(step=name, outcome="failed")
        self.output["steps"].append(row)
        try:
            value = action()
            if hasattr(value, "outcome"):
                row["outcome"] = value.outcome
                if value.error or value.outcome != "accepted" or value.cancelled:
                    row["error"] = value.error if value.error in ERROR_STATUS else "operation-failed"
                    raise Refused("adapter-refused")
            else:
                row["outcome"] = outcome
            return value
        except v3.ConfigurationError as error:
            row["message"] = configuration_message(error, self.configuration_prefix)
            raise
        except AdapterError as error:
            row["error"] = error.word
            raise
        finally:
            row["seconds"] = round(self.clock().mono - start, 6)

    def context(self):
        # Up to four bound entities, preserving the existing five-second poll
        # and controller limits. Signals never cancel a restore's context.
        return DispatchContext(self.clock().mono + 30, lambda: True)

    def stopped(self):
        return bool(getattr(self.stop, "signal", 0)) or self.stop.is_set()

    def hold(self, seconds):
        deadline = self.clock().mono + seconds
        while not self.stopped():
            remaining = deadline - self.clock().mono
            if remaining <= 0:
                break
            self.wait(min(.1, remaining))

    def retry(self, name, action):
        """One bounded retry of a read-only check, preserving its error word."""
        for attempt in (1, 2):
            try:
                return self.step(name, action)
            except Exception:
                self.output["steps"][-1]["retry"] = "scheduled" if attempt == 1 else "exhausted"
                if attempt == 2:
                    raise Refused(name + "-failed") from None
            finally:
                self.output["steps"][-1]["attempt"] = attempt
            self.wait(.5)

    def read(self, adapter, entities=None):
        deadline = self.context().deadline
        states = {}
        for entity in (adapter.client.binding.entities if entities is None else entities):
            raw = adapter.client.request("GET", "/api/states/" + entity, deadline=deadline)
            # Keep each observation even if a later entity fails this attempt.
            try:
                self.observed.setdefault(entity, []).append(control(raw))
            except Refused:
                # Record raw snapshots before validating their restoration.
                # controls() still refuses unusable post-write observations.
                pass
            states[entity] = raw
        return states

    def controls(self, adapter, entities=None):
        return {entity: control(raw) for entity, raw in self.read(adapter, entities).items()}

    def compare(self, adapter, expected):
        actual = self.controls(adapter, expected)
        return actual == expected

    @staticmethod
    def look_applied(before, after, expected):
        if expected["state"] != before["state"]:
            return after["state"] == expected["state"]
        brightness = after["attributes"].get("brightness")
        target = expected["attributes"].get("brightness")
        return (after["state"] == "on" and type(brightness) is int and 1 <= brightness <= 255
                and brightness != before["attributes"].get("brightness")
                and type(target) is int and abs(brightness - target) <= 3)

    def run(self, adapter, hold):
        self.step("health", lambda: adapter.refresh("health", context=self.context()))
        if adapter.config.adapter == "hue":
            obs = adapter.observe()
            if not obs.guard_known or obs.external_sync:
                raise Refused("hue-streaming-or-unknown")
        states = self.step("snapshot", lambda: self.read(adapter), "recorded")
        snapshot = {entity: control(raw) for entity, raw in states.items()}
        restore, look, expected = plans(adapter, states)
        if self.stopped():
            raise Refused("interrupted-before-write")
        applied = False
        baseline = None
        accepted = set()
        try:
            apply_error = None
            apply_result = None
            def apply():
                nonlocal apply_result
                apply_result = dispatch_look(adapter, look, context=self.context())
                return apply_result
            try:
                self.step("apply", apply)
            except Exception as error:
                apply_error = error
            if apply_result is not None:
                accepted = {entity for (_, body), outcome in zip(look, apply_result.components)
                            if outcome == "accepted" for entity in body["entity_id"]}
            # Capture actual per-entity controls even after a known-partial
            # batch. Rounded values are our baseline, not a foreign change.
            baseline = self.retry("readback", lambda: self.controls(adapter))
            unchanged = [entity for entity in snapshot if entity in accepted and baseline[entity] == snapshot[entity]]
            if unchanged and not adapter.observe().ambiguous:
                # HA may acknowledge before its state catches up. One more
                # budgeted observation avoids mistaking that delayed echo for
                # a foreign change during cleanup. Never retry the write.
                self.output["steps"][-1]["outcome"] = "unchanged"
                baseline.update(self.retry("readback", lambda: self.controls(adapter, unchanged)))
            if apply_error is not None:
                raise apply_error
            applied = all(entity in accepted and self.look_applied(snapshot[entity], baseline[entity], expected[entity])
                          for entity in snapshot)
            if not applied:
                self.output["steps"][-1]["outcome"] = "mismatch"
                raise Refused("look-not-confirmed")
            self.step("hold", lambda: self.hold(hold), "completed")
            if self.stopped():
                self.output["steps"][-1]["outcome"] = "interrupted"
        finally:
            if baseline is None:
                raise Refused("look-baseline-unavailable")
            def our_late_look(entity, value):
                before, after, wanted = snapshot[entity], baseline[entity], expected[entity]
                return (entity in accepted and after == before and value != before
                        and value["state"] == wanted["state"]
                        and (wanted["state"] != before["state"] or value == wanted))

            # Quarantine leaves unaccepted outcomes unknown, not rejected.
            # Preserve accepted-write evidence there without claiming ownership
            # of an uncertain look; known outcomes include every entity.
            early_entities = accepted if adapter.observe().ambiguous else snapshot
            if any(baseline[entity] != snapshot[entity]
                   and (entity not in accepted or baseline[entity]["state"] != expected[entity]["state"])
                   for entity in early_entities) or any(
                       value not in (snapshot[entity], baseline[entity])
                       and not our_late_look(entity, value)
                       for entity in early_entities for value in self.observed[entity]):
                # Keep contradictory evidence even if a later cleanup check
                # fails. Cleanup failures must not erase a person's change.
                self.output["verdict"] = "changed-by-someone-else"
            # With a baseline, even a failed/uncertain apply gets a fresh read.
            # Never overwrite an unexpected state or bypass quarantine.
            if not adapter.observe().ambiguous:
                self.retry("restore-health", lambda: adapter.refresh("health", context=self.context()))
            # Health admission can wait on budgets. The comparison follows it,
            # immediately before admitting the restore batch.
            fresh = self.retry("before-restore", lambda: self.controls(adapter))
            if adapter.observe().ambiguous:
                raise Refused("adapter-quarantined")
            eligible, unconfirmed = {}, False
            # A matching cleanup observation cannot clear earlier foreign evidence.
            foreign = self.output["verdict"] == "changed-by-someone-else"
            for entity, actual in fresh.items():
                before, after = snapshot[entity], baseline[entity]
                # Earlier late looks must still match the final fresh read.
                # Other observations from failed attempts remain evidence.
                if any(value not in (before, after)
                       and not (value == actual and our_late_look(entity, value))
                       for value in self.observed[entity][:-1]):
                    foreign = True
                    continue
                landed = entity in accepted and self.look_applied(before, after, expected[entity])
                if entity in accepted and not landed:
                    if our_late_look(entity, actual):
                        # The accepted look can arrive after both observations.
                        # A power-only look needs the wanted on/off state;
                        # other looks must match every control exactly.
                        eligible[entity] = before
                        continue
                    # A different colour alone is not evidence that our
                    # brightness look landed. Never claim that change as ours.
                    if ((after != before and after["state"] != expected[entity]["state"])
                            or (actual != before and actual["state"] != expected[entity]["state"])):
                        foreign = True
                    elif after != before and actual != before and actual != after:
                        foreign = True
                    elif after != before or actual != before:
                        unconfirmed = True
                    continue
                if actual == snapshot[entity]:
                    continue  # Already as found; no write is needed.
                if landed and actual == after:
                    eligible[entity] = snapshot[entity]
                else:
                    foreign = True
            if foreign:
                self.output["steps"][-1]["outcome"] = "changed-by-someone-else"
                self.output["verdict"] = "changed-by-someone-else"
            elif unconfirmed:
                self.output["steps"][-1]["outcome"] = "unconfirmed-change"
            if eligible:
                commands = [(service, body) for service, body in restore if body["entity_id"][0] in eligible]
                self.step("restore", lambda: dispatch_look(adapter, commands, context=self.context()))
                restored = self.retry("restore-readback", lambda: self.compare(adapter, eligible))
                if not restored:
                    self.output["steps"][-1]["outcome"] = "mismatch"
                    restored = self.retry("restore-readback", lambda: self.compare(adapter, eligible))
                if not restored:
                    self.output["steps"][-1]["outcome"] = "mismatch"
                    raise Refused("restore-not-confirmed")
            self.restored = not (foreign or unconfirmed)
            self.output["verdict"] = ("changed-by-someone-else" if foreign else "failed" if unconfirmed else
                                      "failed-restored" if not applied else
                                      "interrupted-restored" if self.stopped() else "passed")


def execute(args, *, environ=None, stop=None, clock=v3.clock, wait=None, transport_factory=OnceTransport):
    source = dict(os.environ if environ is None else environ)
    stop = stop or threading.Event()
    check = Check(stop=stop, clock=clock, wait=wait)
    started = clock().mono
    resources = []
    try:
        if not math.isfinite(args.hold) or not 0 < args.hold <= 10:
            raise Refused("hold must be greater than 0 and at most 10 seconds")
        check.output["timings"]["hold_requested_seconds"] = args.hold
        source.update({v3.SWITCH: "1", v3.CONFIG: args.config})
        if args.state_directory:
            source[v3.STATE] = args.state_directory
        config = check.step("configuration", lambda: v3.load_config(source), "validated")
        row = next((r for r in config.lights if r.public.adapter.light == args.light), None)
        if row is None:
            raise Refused("light-not-configured")
        check.output.update(light=row.public.adapter.light, kind=row.public.adapter.adapter)
        if row.public.adapter.adapter == "lametric-sky":
            raise Refused("lametric-sky-has-no-ha-route")
        route = next((r for r in row.routes if r.route == "ha"), None)
        if route is None or route.ha_binding is None or not route.ha_binding.bound:
            raise Refused(BINDING_REFUSAL)
        if row.public.adapter.listed_only:
            raise Refused("listed-only")
        credential = route.credential
        if credential is None:
            directory = source.get("CREDENTIALS_DIRECTORY")
            if not directory or not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,127}", args.credential_name):
                raise Refused("configured HA credential required")
            with v3._configuration("credential", light=row.public.adapter.light, field="credential_file"):
                credential = v3.PrivateFile(v3._path(str(Path(directory) / args.credential_name)))
                credential.check(readonly=True)
        projected = replace(row, public=replace(row.public, adapter=replace(row.public.adapter, mode="home-assistant")),
                            endpoint=route.endpoint, credential=credential,
                            ha_binding=route.ha_binding, ha_user=route.ha_user)
        with stopped_runtime(config):
            runtime = SimpleNamespace(config=config, clock=clock, resources=resources, ha_budget=None,
                                      journal_context=None, foreign=lambda *a, **k: None)
            factory = v3.AdapterFactory(runtime, accept_first_panels=False)
            try:
                factory.check_other_routes(projected)
                def transport(**kwargs):
                    value = transport_factory(**kwargs)
                    if hasattr(value, "forget"):
                        resources.append(value.forget)
                    return value
                adapter = factory.ha(projected, transport_factory=transport)
                resources.append(adapter.close)
                if not isinstance(adapter, HomeAssistantAdapter):
                    raise Refused(BINDING_REFUSAL)
                check.run(adapter, args.hold)
            finally:
                cleanup_failed = False
                for close in reversed(resources):
                    try:
                        close()
                    except Exception:
                        cleanup_failed = True
                if cleanup_failed:
                    raise Refused("cleanup-failed")
    except Exception as error:
        if check.output["verdict"] in ("passed", "interrupted-restored") or (
                check.output["verdict"] == "refused" and any(s["step"] == "apply" for s in check.output["steps"])):
            check.output["verdict"] = "failed"
        # Never format an underlying exception or a private adapter object.
        message = (error.args[0] if type(error) is Refused else
                   configuration_message(error, check.configuration_prefix) if isinstance(error, v3.ConfigurationError) else
                   "hue-streaming-or-unknown" if isinstance(error, AdapterError) and error.word in ("syncing", "sync-unknown", "ha-unbound")
                   and check.output["kind"] == "hue" else "operation-failed")
        check.output["steps"].append(dict(step="result", outcome="refused" if check.output["verdict"] == "refused" else "failed", message=message))
    finally:
        if not check.restored and any(s["step"] == "apply" for s in check.output["steps"]):
            check.output["message"] = "The lamp may still show the look; restoration was not confirmed."
        check.output["timings"]["total_seconds"] = round(clock().mono - started, 6)
    verdict = check.output["verdict"]
    code = (0 if verdict == "passed" else 3 if verdict == "changed-by-someone-else" else
            128 + getattr(stop, "signal", signal.SIGINT) if verdict == "interrupted-restored" else
            2 if verdict == "refused" else 1)
    return check.output, code


def main(argv=None):
    parser = Parser(description=__doc__)
    parser.add_argument("--config", required=True, help="absolute v3 runtime config path")
    parser.add_argument("--light", required=True, help="configured public light id")
    parser.add_argument("--state-directory", help="existing v3 state directory; otherwise STATE_DIRECTORY")
    parser.add_argument("--credential-name", default="ha-authority", help="systemd credential name when config omits credential_file")
    parser.add_argument("--hold", type=float, default=3)
    try:
        args = parser.parse_args(argv)
    except Refused:
        output = dict(light=None, kind=None, route="ha", steps=[dict(step="arguments", outcome="refused", message="invalid-arguments")],
                      timings={}, verdict="refused")
        print(json.dumps(output, separators=(",", ":")))
        return 2
    stop = threading.Event()
    with termination(stop), quiet_adapter():
        output, code = execute(args, stop=stop)
        print(json.dumps(output, separators=(",", ":"), allow_nan=False))
    return code


if __name__ == "__main__":
    sys.exit(main())
