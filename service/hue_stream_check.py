"""Attended Hue commissioning one-shot. Importing performs no I/O.

Uses stored service authority and the stopped-runtime lock. Only public light
names, fixed words, counts, booleans and elapsed times leave this module.
Synthetic checks are never physical bridge/firmware commissioning evidence.
"""

from contextlib import contextmanager
from copy import deepcopy
from dataclasses import replace
import json
import logging
import os
import sys
import threading

from . import v3_runtime as v3
from .adapters import hue, hue_dtls, hue_stream
from .adapters.base import AdapterError, ColourFrame, DispatchContext, PlaySettings, Sample
from .ha_route_check import Parser, Refused, configuration_message, stopped_runtime, termination


class _NoNotify:
    """Use the codec's ordinary disposal, omitting only the shutdown alert."""

    def __init__(self, library):
        self.library = library

    def __getattr__(self, name):
        return getattr(self.library, name)

    def SSL_shutdown(self, ssl):
        return 0


def lose_session(stream, area):
    """One-shot fault injection; no production codec or runtime policy changes.

    All frame sending has stopped. The codec still owns and frees its SSL/BIO,
    callback and socket, but sends no close_notify in this single session.
    """
    with stream._lock:
        session = stream._sessions.get(area)
        if session is None:
            raise Refused("session-missing")
        session._lib = _NoNotify(session._lib)
        stream.release_if_owned(area, timeout=1)


@hue._mutation()
def restore_members(adapter, commands, *, context=None):
    """Heterogeneous snapshot through the normal guarded/journalled look lane."""
    with adapter._operation(context.deadline, look=True):
        adapter._allow()
        if adapter.bridge._stream.releasing(adapter.binding):
            raise AdapterError("sync-unknown")
        adapter._expected_writes = len(commands)
        adapter._dispatch_lights(commands, context.deadline, hue._LookToken(adapter._look_epoch))


@contextmanager
def quiet_adapter():
    loggers = [logging.getLogger(module.__name__) for module in (hue, hue_stream, v3)]
    previous = [logger.disabled for logger in loggers]
    try:
        for logger in loggers:
            logger.disabled = True
        yield
    finally:
        for logger, disabled in zip(loggers, previous):
            logger.disabled = disabled


class Check:
    def __init__(self, clock, wait, stop):
        self.clock, self.wait, self.stop = clock, wait, stop
        self.output = dict(light=None, steps=[], timings={}, evidence={}, verdict="refused")
        self.changed = False

    def step(self, step, outcome, started=None, **extra):
        self.output["steps"].append(dict(step=step, outcome=outcome,
            seconds=round(0 if started is None else self.clock().mono - started, 6), **extra))

    def interrupted(self):
        return self.stop.is_set() or bool(getattr(self.stop, "signal", 0))

    def context(self, *, cleanup=False):
        return DispatchContext(self.clock().mono + 3, lambda: cleanup or not self.interrupted())

    @staticmethod
    def result(result):
        if result.error or result.cancelled or result.outcome != "accepted":
            raise Refused("operation-failed")
        return result

    def areas(self, deadline=None):
        bridge, binding = self.adapter.bridge, self.adapter.binding
        areas = bridge._read_areas(deadline if deadline is not None else self.clock().mono + 1)
        area = areas.get(binding.area)
        if area is None:
            raise Refused("binding-mismatch")
        if len(area["channels"]) > 20:
            raise Refused("too-many-channels")
        if hue._services(area) != {e.service for e in binding.elements}:
            raise Refused("binding-mismatch")
        if {c["channel_id"] for c in area["channels"]} != set(dict(binding.channels)):
            raise Refused("binding-mismatch")
        for value in areas.values():
            status, owner = value.get("status"), value.get("active_streamer")
            if (status not in ("active", "inactive") or status == "inactive" and owner is not None
                    or status == "active" and (not isinstance(owner, dict)
                        or owner.keys() != {"rid", "rtype"} or owner["rtype"] != "auth_v1"
                        or not hue._rid(owner["rid"]))):
                raise Refused("ownership-unknown")
        return area

    def foreign(self):
        bridge, stream, area_id = self.adapter.bridge, self.stream, self.adapter.binding.area
        area = self.areas()
        active = area["status"] == "active"
        foreign = active and not stream.own_identity(area.get("active_streamer"))
        self.output["evidence"].update(active=active, foreign_owner=foreign)
        if not foreign:
            raise Refused("not-foreign-active")
        original = deepcopy(area["active_streamer"])
        if self.interrupted():
            raise Refused("interrupted")
        # This is the one deliberate active-area Start probe. Never call the
        # idle-claim helper (which rightly refuses this commissioning experiment).
        # Reuse the production Start classifier, budgets and fenced CLIP lane.
        bridge._leases[area_id] = self.adapter
        started = self.clock().mono
        self.changed = True
        try:
            accepted = stream._start(area_id, stream._scope(area_id, 1))
            http = "accepted" if accepted else "rejected"
        except hue_stream.StreamRefusal as error:
            http = "rejected" if error.outcome == "definitely-rejected" else "not-sent"
        except Exception:
            http = "unknown"
        finally:
            bridge._leases.pop(area_id, None)
        self.step("foreign-start", http, started)
        end = self.clock().mono + 3
        preserved, readable = True, False
        while self.clock().mono < end:
            at = self.clock().mono
            try:
                observed = self.areas(min(end, at + .5))
            except Exception:
                preserved = False
            else:
                readable = True
                if observed["status"] == "active" and stream.own_identity(observed.get("active_streamer")):
                    # Before a wait, any DTLS handshake, frame or light command.
                    stream.release_if_owned(area_id, timeout=1)
                    self.step("foreign-owner", "stolen", started)
                    self.step("release", "local-only")
                    self.output["evidence"]["owner_preserved"] = False
                    self.output["timings"]["foreign_observation_seconds"] = round(self.clock().mono - started, 6)
                    raise Refused("stolen")
                preserved &= observed["status"] == "active" and observed.get("active_streamer") == original
            self.wait(max(0, min(.5 - (self.clock().mono - at), end - self.clock().mono)))
        self.output["timings"]["foreign_observation_seconds"] = round(self.clock().mono - started, 6)
        self.output["evidence"]["owner_preserved"] = bool(readable and preserved)
        if not readable or not preserved or http not in ("accepted", "rejected"):
            raise Refused("owner-not-preserved" if readable and not preserved else "start-unconfirmed")
        self.step("foreign-owner", "refused" if http == "rejected" else "owner-preserved", started)

    def read_members(self):
        self.result(self.adapter.refresh("current", context=self.context(cleanup=True)))
        states = self.adapter.observed_state
        if states is None or any(type(s.get("on")) is not bool for s in states):
            raise Refused("snapshot-not-restorable")
        return tuple(self.control(s) for s in states)

    @staticmethod
    def control(state):
        if not hue._number(state.get("brightness"), .0001, 100):
            raise Refused("snapshot-not-restorable")
        result = dict(on=state["on"], brightness=state["brightness"])
        mode = state.get("colour_mode")
        if mode == "ct" and hue._integer(state.get("ct"), 153, 500):
            result["ct"] = state["ct"]
        elif mode == "xy" and isinstance(state.get("xy"), dict):
            result["xy"] = deepcopy(state["xy"])
        elif "ct" in state and "xy" in state:
            raise Refused("snapshot-not-restorable")
        elif "xy" in state:
            result["xy"] = deepcopy(state["xy"])
        elif hue._integer(state.get("ct"), 153, 500):
            result["ct"] = state["ct"]
        return result

    def stream_for(self, seconds):
        layout = self.adapter.read_layout()
        if layout.status != "ready":
            raise Refused("binding-mismatch")
        frame = ColourFrame(.125, PlaySettings(brightness=5), tuple(
            Sample(point["id"], dict(hue=0, sat=0)) for point in layout.path["points"]), layout.revision)
        # Claim, turning on initially-off members and the handshake have their
        # own ordinary three-second receipt. Measure the brief stream from its
        # first completed frame, without squeezing setup into the one-second run.
        if self.interrupted():
            raise Refused("interrupted")
        setup = self.clock().mono
        self.changed = True
        self.result(self.adapter.apply_colours(frame, start=True, context=self.context()))
        started, frames = self.clock().mono, 1
        self.last_frame_at = started
        self.step("start", "accepted", setup)
        self.wait(.05)
        while self.clock().mono < started + seconds:
            if self.interrupted():
                raise Refused("interrupted")
            at = self.clock().mono
            if started + seconds - at < .8:
                break  # leave enough receipt budget for a fresh authoritative read
            self.changed = True
            # The final frame's receipt cannot outlive this streaming bound.
            context = DispatchContext(min(at + 3, started + seconds), lambda: not self.interrupted())
            self.result(self.adapter.apply_colours(frame, context=context))
            frames += 1
            self.last_frame_at = self.clock().mono
            self.wait(max(0, min(.05, started + seconds - self.clock().mono)))
        self.wait(max(0, started + seconds - self.clock().mono))
        self.step("stream", "sent", started, frames=frames)

    def inactive(self, name, started):
        deadline = started + 30
        while self.clock().mono < deadline:
            at = self.clock().mono
            try:
                area = self.areas(min(deadline, at + .5))
                if area["status"] == "inactive":
                    seconds = round(self.clock().mono - started, 6)
                    self.output["timings"][name] = seconds
                    self.output["evidence"][name] = seconds
                    self.step(name, "inactive", started)
                    return
                if not self.stream.own_identity(area.get("active_streamer")):
                    self.step(name, "foreign-active", started)
                    raise Refused("foreign-active")
            except Refused:
                raise
            except Exception:
                pass  # read failure is never inactive evidence
            self.wait(max(0, min(.5 - (self.clock().mono - at), deadline - self.clock().mono)))
        self.step(name, "timeout", started)
        raise Refused("release-timeout")

    def restore(self, snapshot):
        started = self.clock().mono
        try:
            if self.areas()["status"] != "inactive":
                raise Refused("area-active")
            self.result(self.adapter.refresh("health", context=self.context(cleanup=True)))
            commands, off = [], []
            for element, state in zip(self.adapter.binding.elements, snapshot):
                # The normal Hue look lane permits dimming/colour only with on.
                # Restore stored controls first, then return originally-off
                # members to off, with fresh guards for every command.
                body = dict(on=dict(on=True), dynamics=dict(duration=2000),
                            dimming=dict(brightness=state["brightness"]))
                if "ct" in state:
                    body["color_temperature"] = dict(mirek=state["ct"])
                if "xy" in state:
                    body["color"] = dict(xy=deepcopy(state["xy"]))
                commands.append((element, body))
                if not state["on"]:
                    off.append((element, dict(on=dict(on=False), dynamics=dict(duration=2000))))
            self.result(restore_members(self.adapter, commands, context=self.context(cleanup=True)))
            if off:
                self.wait(2)
                self.areas()  # the fade may exhaust the ordinary two-second guard
                self.result(restore_members(self.adapter, off, context=self.context(cleanup=True)))
            self.wait(2)
            # Acknowledgement is insufficient. Verify the native active controls.
            confirmed = self.read_members() == snapshot and self.areas()["status"] == "inactive"
            if not confirmed:
                raise Refused("restore-failed")
        except Exception:
            self.step("restore", "failed", started)
            self.output["evidence"]["restore"] = "failed"
            self.output["verdict"] = "failed"
        else:
            self.step("restore", "confirmed", started)
            self.output["evidence"]["restore"] = "confirmed"

    def own(self):
        if self.areas()["status"] != "inactive":
            raise Refused("area-active")
        self.result(self.adapter.refresh("layout", context=self.context()))
        snapshot = self.read_members()
        self.step("snapshot", "captured", count=len(snapshot), on_count=sum(s["on"] for s in snapshot))
        polled = False
        try:
            for attempt, seconds in enumerate((3, 1), 1):
                polled = False
                self.stream_for(seconds)
                started = self.clock().mono if attempt == 1 else self.last_frame_at
                if attempt == 1:
                    self.stream.release_if_owned(self.adapter.binding.area, timeout=1)
                else:
                    lose_session(self.stream, self.adapter.binding.area)
                self.step("close-notify" if attempt == 1 else "lost-session", "local-only", started, attempt=attempt)
                try:
                    self.inactive("close_to_inactive_seconds" if attempt == 1 else "lost_session_to_inactive_seconds", started)
                finally:
                    polled = True
                after = self.read_members()
                changed = [a != b for a, b in zip(snapshot, after)]
                state = "restored" if not any(changed) else "off" if all(not s["on"] for s in after) else "changed"
                self.step("end-state", state, count=len(after), on_count=sum(s["on"] for s in after),
                          changed=changed, attempt=attempt)
                self.output["evidence"]["end_state"] = state
        finally:
            live = self.adapter.binding.area in self.stream._sessions
            ended = self.clock().mono
            self.stream.release_if_owned(self.adapter.binding.area, timeout=1)
            if not polled and (live or self.stream.releasing(self.adapter.binding)):
                try:
                    self.inactive("cleanup_to_inactive_seconds", ended)
                except Exception:
                    pass
            if self.changed:
                self.restore(snapshot)


def execute(args, *, environ=None, stop=None, clock=v3.clock, wait=None,
            transport_factory=hue.HueHTTPS, library_loader=hue_dtls.OpenSSL.load, port=2100):
    stop = stop or threading.Event()
    check = Check(clock, wait or stop.wait, stop)
    started = clock().mono
    try:
        if args.phase not in ("foreign-active", "own-release", "all"):
            raise Refused("invalid-arguments")
        if args.phase in ("foreign-active", "all") and not args.operator_confirmed_sync_on:
            raise Refused("operator-confirmation-required")
        source = dict(os.environ if environ is None else environ)
        source.update({v3.SWITCH: "1", v3.CONFIG: args.config})
        if args.state_directory:
            source[v3.STATE] = args.state_directory
        config = v3.load_config(source)
        check.step("configuration", "validated")
        row = next((r for r in config.lights if r.public.adapter.light == args.light), None)
        if row is None:
            raise Refused("light-not-configured")
        check.output["light"] = row.public.adapter.light
        if row.public.adapter.adapter != "hue" or not row.options:
            raise Refused("hue-not-configured")
        if row.public.adapter.listed_only:
            raise Refused("listed-only")
        if "binding" not in row.options:
            raise Refused("not-bound")
        binding = v3._hue_binding(row.options["binding"])
        if len(binding.channels) > 20:
            raise Refused("too-many-channels")
        route = next((r for r in row.routes if r.route == "direct"), None)
        if route is None or route.endpoint is None:
            raise Refused("direct-bridge-required")
        with stopped_runtime(config):
            check.step("runtime-lock", "held")
            owner = v3._controller_owner("hue", route.endpoint)
            root = config.state_dir / "controllers"
            directory = root / owner
            v3._directory(root)
            v3._directory(directory)
            # Hue button pairing owns this authority. Never import deployment
            # credentials, pair, or fall back to another systemd credential.
            custody = v3.CredentialCustody(None, directory / "authority", owner, clock, format="hue")
            material = custody.load()
            if material is None:
                raise Refused("not-paired")
            authority = v3._json(material)
            del material
            library = library_loader()
            if library is None:
                raise Refused("codec-unavailable")
            transport = transport_factory(f"https://{route.endpoint.address}:{route.endpoint.port}",
                bridge_id=row.options["bridge_id"], bridge_mac=row.options["bridge_mac"],
                load_credentials=lambda: authority)
            bridge = hue.HueBridge(transport, owner=owner, clock=clock,
                recovery=hue.HueRecoveryJournal(row.options["recovery_directory"]),
                **({"wait": wait} if wait else {}))
            try:
                # Local capability for this attended experiment only. Never set
                # the process environment or the production class attestation.
                stream = bridge._stream = hue_stream.HueEntertainment(bridge, transport, library, port=port)
                stream.commissioned = True
                adapter = hue.HueAdapter(replace(row.public.adapter, mode="direct", credential_owner=owner),
                    bridge=bridge, binding=binding)
                check.adapter, check.stream = adapter, stream
                stream.identify(clock().mono + 2)
                check.areas()
                if args.phase in ("foreign-active", "all"):
                    check.foreign()
                if args.phase in ("own-release", "all"):
                    check.own()
                if check.output["verdict"] != "failed":
                    check.output["verdict"] = "passed"
            finally:
                bridge.close()
                authority.clear()
    except Exception as error:
        verdict = "failed" if check.changed or check.output["verdict"] == "failed" else "refused"
        check.output["verdict"] = verdict
        allowed = {"invalid-arguments", "operator-confirmation-required", "light-not-configured", "hue-not-configured",
            "listed-only", "not-bound", "too-many-channels", "direct-bridge-required", "not-paired",
            "codec-unavailable", "unsafe-runtime-lock", "v3-runtime-must-be-off", "not-foreign-active",
            "binding-mismatch", "ownership-unknown", "stolen", "owner-not-preserved", "start-unconfirmed",
            "area-active", "snapshot-not-restorable", "interrupted", "release-timeout", "foreign-active"}
        word = error.args[0] if type(error) is Refused else error.word if isinstance(error, AdapterError) else None
        message = (configuration_message(error, "operation-failed") if isinstance(error, v3.ConfigurationError)
                   else word if type(word) is str and word in allowed else "operation-failed")
        check.step("result", verdict, message=message)
    check.output["timings"]["total_seconds"] = round(clock().mono - started, 6)
    code = (128 + stop.signal if getattr(stop, "signal", 0) else
            0 if check.output["verdict"] == "passed" else 2 if check.output["verdict"] == "refused" else 1)
    return check.output, code


def main(argv=None):
    parser = Parser(description=__doc__)
    parser.add_argument("--config", required=True, help="absolute v3 runtime config path")
    parser.add_argument("--light", required=True, help="configured public Hue light id")
    parser.add_argument("--state-directory", help="existing v3 state directory; otherwise STATE_DIRECTORY")
    parser.add_argument("--phase", required=True, choices=("foreign-active", "own-release", "all"))
    parser.add_argument("--operator-confirmed-sync-on", action="store_true", help="person has started TV sync")
    try:
        args = parser.parse_args(argv)
    except Refused:
        result = dict(light=None, steps=[dict(step="arguments", outcome="refused", seconds=0,
                      message="invalid-arguments")], timings={}, evidence={}, verdict="refused")
        code = 2
    else:
        stop = threading.Event()
        with termination(stop), quiet_adapter():
            result, code = execute(args, stop=stop)
    print(json.dumps(result, separators=(",", ":"), allow_nan=False))
    return code


if __name__ == "__main__":
    sys.exit(main())
