"""Attended Hue commissioning one-shot. Importing performs no I/O.

Uses stored service authority and the stopped-runtime lock. Only public light
names, fixed words, counts, booleans, elapsed times and sanitized reply structure
leave this module.
Synthetic checks are never physical bridge/firmware commissioning evidence.
"""

from contextlib import contextmanager
from copy import deepcopy
from dataclasses import replace
from http.client import HTTPException
import json
import logging
import math
import os
from pathlib import Path
import re
import signal
import struct
import sys
import threading

from . import hue_binding_readout, v3_runtime as v3
from .adapters import hue, hue_dtls, hue_stream
from .adapters.base import AdapterError, ColourFrame, DispatchContext, PlaySettings, Sample
from .ha_route_check import Parser, Refused, configuration_message, stopped_runtime, termination


IDENTIFY_PHASES = ("identify", "identify-item", "identify-strip")

# Retain protocol vocabulary, never arbitrary strings supplied as an rtype.
_REPLY_RTYPES = frozenset((
    "auth_v1", "behavior_instance", "behavior_script", "bridge", "bridge_home",
    "button", "camera_motion", "contact", "device", "device_power", "entertainment",
    "entertainment_configuration", "geofence_client", "geolocation", "grouped_light",
    "homekit", "light", "light_level", "matter", "matter_fabric", "motion",
    "relative_rotary", "room", "scene", "smart_scene", "tamper", "temperature",
    "wifi_connectivity", "zgp_connectivity", "zigbee_connectivity",
    "zigbee_device_discovery", "zone",
))
_REPLY_ID = re.compile(r"[0-9a-f]{6,}|\d{4,}", re.IGNORECASE)
_REPLY_KEY_RUN = re.compile(r"[a-z0-9]{12,}", re.IGNORECASE)
_PRIVATE_REPLY_TOKEN = re.compile(r"[\w-]{12,}")
_REPLY_TOKENS = re.compile(r"\S+")
_QUOTED_REPLY_TEXT = re.compile(
    r'''"[^"]*(?:"|$)|'[^']*(?:'|$)|“[^”]*(?:”|$)|‘[^’]*(?:’|$)'''
    r'''|”[^”]*(?:”|$)|’[^’]*(?:’|$)|\([^)]*(?:\)|$)|\[[^\]]*(?:\]|$)|«[^»]*(?:»|$)|`[^`]*(?:`|$)''')
_POSSESSIVE_REPLY_TEXT = re.compile(r"(?<=\w)['’]s\b", re.IGNORECASE)
_NAMED_REPLY_TEXT = re.compile(r"(\b(?:of|for|named|by|von|from)\s+).*", re.IGNORECASE | re.DOTALL)
_REPLY_KEY = re.compile(r"[a-z_][a-z0-9_]{0,23}")


def start_reply(reply, area, private):
    """Project a decoded reply; no body values survive except masked errors.

    Keys must be short lowercase protocol words without identifier-like runs.
    Descriptions mask quoted/bracketed substrings and everything after 'of',
    'for', 'named', 'by', 'von' or 'from'. Possessives mask the whole description.
    Whitespace tokens containing addresses, hostnames, emails or identifiers
    are masked in linear passes, as are known authority values. A run of 12 or more
    letters counts as an identifier, so long plain words ("configuration") are
    masked too; shorter plain words remain.
    Depth, node, entry, text and serialized-size limits bound hostile replies.
    Non-JSON wire bodies arrive from HueHTTPS as None; never reread the wire.
    """
    secrets = sorted({s for s in private if isinstance(s, str) and s}, key=len, reverse=True)
    truncated, nodes = False, 0

    def mask(value):
        if _POSSESSIVE_REPLY_TEXT.search(value):
            return "<x>"
        value = _NAMED_REPLY_TEXT.sub(r"\1<x>", value)
        value = _QUOTED_REPLY_TEXT.sub("<x>", value)
        for secret in secrets:
            value = value.replace(secret, "<x>")

        def token(match):
            word = match.group()
            return "<x>" if (_REPLY_ID.search(word) or _PRIVATE_REPLY_TOKEN.search(word)
                or any(mark in word for mark in ("@", ":", "%"))
                or "." in word and any(char.isalnum() for char in word)) else word

        return _REPLY_TOKENS.sub(token, value)

    def tree(value, depth=0):
        nonlocal truncated, nodes
        nodes += 1
        if isinstance(value, dict):
            # A list preserves keys even when several redact to the same word.
            keys = []
            for key, child in value.items():
                if depth >= 6 or nodes >= 64:
                    truncated = True
                    break
                safe = (isinstance(key, str) and _REPLY_KEY.fullmatch(key)
                    and not _REPLY_ID.search(key) and not _REPLY_KEY_RUN.search(key)
                    and not any(secret in key for secret in secrets))
                keys.append(dict(key=key if safe else "<x>", value=tree(child, depth + 1)))
            return dict(type="object", keys=keys)
        if isinstance(value, list):
            return dict(type="array", length=len(value))
        return dict(type=("null" if value is None else "boolean" if type(value) is bool else
            "number" if type(value) in (int, float) else "string" if isinstance(value, str) else "unknown"))

    evidence = dict(body_key_tree=tree(reply.body))
    if type(reply.status) is int:
        evidence["http_status"] = reply.status
    body = reply.body if isinstance(reply.body, dict) else {}
    errors = body.get("errors", [])
    descriptions = evidence["error_descriptions"] = []
    if isinstance(errors, list):
        truncated |= len(errors) > 8
        for error in errors[:8]:
            if isinstance(error, dict) and isinstance(error.get("description"), str):
                # Bound masking work as well as output, without exposing a
                # partial address/key/name at an input clipping boundary.
                oversized = len(error["description"]) > 4096
                truncated |= oversized
                description = "<x>" if oversized else mask(error["description"])
                truncated |= len(description) > 160
                descriptions.append(description[:160])
    evidence["data"] = [dict(rtype=(d.get("rtype") if isinstance(d.get("rtype"), str)
        and d["rtype"] in _REPLY_RTYPES and not _REPLY_ID.search(d["rtype"]) else "<x>"),
        rid_matches_area=d.get("rid") == area) for d in body.get("data", [])[:8] if isinstance(d, dict)
        ] if isinstance(body.get("data"), list) else []
    truncated |= isinstance(body.get("data"), list) and len(body["data"]) > 8
    evidence["truncated"] = bool(truncated)
    # Reserve room for outcome, exception, elapsed time and the scope budget.
    # Default JSON escaping also bounds non-ASCII text in the emitted evidence.
    while len(json.dumps(evidence)) > 3500:
        evidence["truncated"] = True
        if descriptions:
            descriptions.pop()
        elif evidence["data"]:
            evidence["data"].pop()
        else:
            evidence["body_key_tree"]["keys"].pop()
    return evidence


def _start_failure(error, evidence):
    if isinstance(error, hue_stream.StreamRefusal):
        return "rejected"
    if isinstance(error, AdapterError) and error.word == "ambiguous-command":
        if evidence.get("invalid_reply"):
            return "invalid-reply"
        return "unclassified-reply" if "http_status" in evidence else "no-reply"
    if isinstance(error, (TimeoutError, OSError, HTTPException)):
        return "no-reply"
    return "unconfirmed"


class _CheckScope(tuple):
    """The unchanged production scope with its original timeout for evidence."""


class _CheckTransport:
    """Observe returned Start replies before the stream's validation gate."""

    def __init__(self, transport, stream):
        self._transport, self._stream = transport, stream

    def __getattr__(self, name):
        return getattr(self._transport, name)

    def stream_request(self, method, path, body, **kwargs):
        reply = self._transport.stream_request(method, path, body, **kwargs)
        if body == dict(action="start"):
            self._stream.capture_start_reply(reply)
        return reply


class _CheckBridge(hue.HueBridge):
    """Note whether the latest area read parsed; production words are unchanged."""
    area_read_succeeded = False

    def _read(self, kind, *args, **kwargs):
        if kind == "entertainment_configuration":
            self.area_read_succeeded = False
        resources = super()._read(kind, *args, **kwargs)
        if kind == "entertainment_configuration":
            self.area_read_succeeded = True
        return resources


class _CheckStream(hue_stream.HueEntertainment):
    """Observe the ordinary production lane only in this tool's instance.

    Neither the classifier nor the transport changes. The runtime has no hook,
    allocation or extra work when this tool-only subclass is not in use.
    """
    def __init__(self, *args, check, authority, **kwargs):
        super().__init__(*args, **kwargs)
        self._check, self._authority, self._start_reply = check, authority, None
        self._transport = _CheckTransport(self._transport, self)

    def _scope(self, area, timeout):
        scope = _CheckScope(super()._scope(area, timeout))
        scope.budget_seconds = timeout
        return scope

    def capture_start_reply(self, reply):
        if self._start_reply is not None:
            # This flag survives a production validation failure. A returned
            # value is evidence of a reply, even if it is not a valid ClipReply.
            self._start_reply["invalid_reply"] = True
            try:
                if isinstance(reply, hue.ClipReply):
                    self._start_reply.update(start_reply(reply, self._check.adapter.binding.area,
                        (*self._authority.values(), self._identity, self._check.adapter.binding.area)))
            except Exception:
                # Observation must never replace a production result/exception.
                self._start_reply["capture_failed"] = True
                if type(reply.status) is int:
                    self._start_reply["http_status"] = reply.status

    def _request(self, method, path, body, scope, **kwargs):
        reply = super()._request(method, path, body, scope, **kwargs)
        if method == "PUT" and body == dict(action="start") and self._start_reply is not None:
            self._start_reply.pop("invalid_reply", None)  # production validation passed
        if method == "GET" and isinstance(reply.body, dict) and isinstance(reply.body.get("data"), list):
            for area in reply.body["data"]:
                if isinstance(area, dict) and area.get("id") == self._check.adapter.binding.area:
                    self._check.observe_own(area)
        return reply

    def _start(self, area, scope):
        started = self._check.clock().mono
        evidence = self._start_reply = dict(budget_seconds=scope.budget_seconds)
        self._check.output["evidence"].setdefault("start_reply", []).append(evidence)
        try:
            accepted = super()._start(area, scope)
            evidence["outcome"] = "accepted" if accepted else "rejected"
            return accepted
        except Exception as error:
            evidence["exception"] = type(error).__name__
            evidence["outcome"] = _start_failure(error, evidence)
            raise
        finally:
            evidence["elapsed_seconds"] = round(self._check.clock().mono - started, 6)
            self._start_reply = None


def state_matches(actual, expected):
    """Compare native controls, including partial identify expectations.

    Hue quantises brightness and colour and may correct xy to a lamp's gamut.
    Restore always uses the captured snapshot as its reference, never a later
    readback that could let drift accumulate. Power remains exact even off.
    """
    if not isinstance(expected, dict):
        return len(actual) == len(expected) and all(state_matches(a, e) for a, e in zip(actual, expected))
    if type(actual.get("on")) is not bool or actual["on"] is not expected["on"]:
        return False
    for key, tolerance, low, high in (("brightness", 1.0, .0001, 100), ("ct", 2, 153, 500)):
        if key in expected and (not hue._number(actual.get(key), low, high)
                or abs(actual[key] - expected[key]) > tolerance):
            return False
    if "xy" in expected:
        xy = actual.get("xy")
        if (not isinstance(xy, dict) or any(not hue._number(xy.get(k), 0, 1) for k in ("x", "y"))
                or math.hypot(*(xy[k] - expected["xy"][k] for k in ("x", "y"))) > .01):
            return False
    return True


class _NoNotify:
    """Use the codec's ordinary disposal, omitting only the shutdown alert."""

    def __init__(self, library):
        self.library = library

    def __getattr__(self, name):
        return getattr(self.library, name)

    def SSL_shutdown(self, ssl):
        return 0


class _IdentifyCodec:
    """One-shot RGB mask; retain the existing claim, codec and DTLS lifecycle.

    Normal scene samples have no black colour. Only this local experiment
    masks the other encoded channels before the ordinary DTLS client's write.
    No process-global patch or production transport change is involved.
    """

    def __init__(self, library):
        self.library, self.channel = library, None

    def connect(self, *args, **kwargs):
        client = self.library.connect(*args, **kwargs)
        mask = self

        class Session:
            def write(self, frame, **kw):
                channels = tuple((wire, (r, g, b) if wire == mask.channel else (0, 0, 0))
                    for wire, r, g, b in struct.iter_unpack("!BHHH", frame[52:]))
                client.write(hue_dtls.encode_frame(frame[16:52].decode("ascii"), frame[11], channels), **kw)

            def close(self):
                client.close()

        return Session()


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


@hue._mutation()
def identify_frame(adapter, channels, *, start, context=None):
    """Tool-only streaming without a reviewed TV path; retain fenced receipts."""
    with adapter._operation(context.deadline):
        adapter._allow()
        bridge, area, token = adapter.bridge, adapter.binding.area, adapter._generation
        stream = bridge._stream
        adapter._expected_writes = 1 + int(start)
        bridge.authoritative(adapter, context.deadline, token)
        if start:
            adapter._pace_claim(context.deadline)
            adapter._stream_write("claim", context.deadline, token,
                lambda timeout: stream.claim_if_idle(area, timeout=timeout))
        elif bridge._leases.get(area) is not adapter:
            raise AdapterError("sync-unknown")
        # A fresh authoritative read and the normal guard precede EVERY frame,
        # including the first after claim and a continuing item's first frame.
        bridge.authoritative(adapter, context.deadline, token)
        if bridge._guard(adapter, adapter.clock()) != (True, False) or not adapter._current(token):
            raise AdapterError("sync-unknown")
        adapter._stream_write("stream", context.deadline, token,
            lambda timeout: stream.send(area, channels, brightness=10, timeout=timeout))


def identify_recovery(state, rows):
    """Use only the tool's journal namespace, preserving failed-run evidence."""
    target = state / "tools" / "hue-identify"
    for row in rows:
        configured = (row.options or {}).get("recovery_directory")
        if configured:
            path = Path(configured)
            if target == path or target in path.parents or path in target.parents:
                raise Refused("identify-recovery-conflict")
    directory = state / "tools"
    directory.mkdir(mode=0o700, exist_ok=True)
    v3._directory(directory)
    directory = directory / "hue-identify"
    directory.mkdir(mode=0o700, exist_ok=True)
    v3._directory(directory)
    return directory


def require_row_recovered(row):
    """Inspect current and regrouped recovery without locks or saves."""
    binding = v3._hue_binding(row.options["binding"])
    key = hue.revision(sorted(e.light for e in binding.elements))
    outputs = {hue.revision(e.light) for e in binding.elements}
    journal = hue.HueRecoveryJournal(row.options["recovery_directory"])
    try:
        with journal._directory() as directory:
            names = [name for name in os.listdir(directory)
                if re.fullmatch(r"[a-f0-9]{64}\.(?:json|pending)", name)]
            if len(names) > 1024:
                raise ValueError()
            for name in names:
                # A torn replacement cannot safely establish its output set.
                if name.endswith(".pending"):
                    raise ValueError()
                if name == key + ".json":
                    continue
                old = journal._read_record(directory, name)
                if not isinstance(old, dict) or not isinstance(old.get("outputs"), list):
                    raise ValueError()
                # Match HueRecoveryJournal.load: regrouping cannot erase work
                # on shared physical outputs, including monitors and backoff.
                if (outputs.intersection(old["outputs"])
                        and (old.get("pending") or old.get("quarantined") or old.get("monitors")
                             or old.get("backoff", {}).get("k"))):
                    raise ValueError()
            try:
                os.stat(key + ".pending", dir_fd=directory, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                raise ValueError()
            try:
                record = journal._read_record(directory, key + ".json")
            except FileNotFoundError:
                return
            if (not isinstance(record, dict) or record.get("version") != 1
                    or not isinstance(record.get("pending"), dict)
                    or type(record.get("quarantined", False)) is not bool
                    or record["pending"] or record.get("quarantined")):
                raise ValueError()
    except Exception:
        raise Refused("row-recovery-pending") from None


def clear_identify_recovery(directory, adapter):
    # Called only after a passed run and successful bridge close (locks freed).
    # Other areas may have retained evidence here. Only this run's physical
    # output record and its exact lock names belong to this cleanup.
    v3._directory(directory)
    names = {adapter._recovery_key + suffix for suffix in (".json", ".lock")}
    names.update("output-" + key + ".lock" for key in adapter._output_keys)
    entries = []
    for name in sorted(names):
        path = directory / name
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        v3._custody(info)
        entries.append(path)
    for path in entries:
        path.unlink()
    if not any(directory.iterdir()):
        directory.rmdir()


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
        self.hold_completed = False

    @contextmanager
    def diagnostic(self, step, outcome="failed"):
        """Record fixed diagnostics before propagating even private exceptions."""
        try:
            yield
        except Exception:
            self.step(step, outcome)
            raise

    def hold_signal(self):
        return getattr(self.stop, "signal", 0) in (signal.SIGINT, signal.SIGTERM)

    def step(self, step, outcome, started=None, **extra):
        self.output["steps"].append(dict(step=step, outcome=outcome,
            seconds=round(0 if started is None else self.clock().mono - started, 6), **extra))

    def interrupted(self):
        return self.stop.is_set() or bool(getattr(self.stop, "signal", 0))

    def context(self, *, cleanup=False):
        return DispatchContext(self.clock().mono + 3, lambda: cleanup or not self.interrupted())

    def result(self, result, *, cleanup=False):
        if not cleanup and self.interrupted():
            raise Refused("interrupted")
        if result.error or result.cancelled or result.outcome != "accepted":
            raise Refused("operation-failed")
        return result

    def areas(self, deadline=None):
        bridge, binding = self.adapter.bridge, self.adapter.binding
        try:
            areas = bridge._read_areas(deadline if deadline is not None else self.clock().mono + 1)
        except AdapterError as error:
            # Only here: a parsed collection with a malformed area is a finding
            # of this check. Adapter calls keep the production refusal.
            if bridge.area_read_succeeded and error.word == "bad-request":
                raise Refused("binding-mismatch") from None
            raise
        area = areas.get(binding.area)
        if area is None:
            raise Refused("binding-mismatch")
        if len(area["channels"]) > 20:
            raise Refused("too-many-channels")
        if len(area["channels"]) != len(binding.channels):
            raise Refused("channel-count-mismatch")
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
        self.observe_own(area)
        return area

    def observe_own(self, area):
        if ("own_active_observed" in self.output["evidence"] and area.get("status") == "active"
                and self.stream.own_identity(area.get("active_streamer"))):
            self.output["evidence"]["own_active_observed"] = True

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
        exception = None
        try:
            accepted = stream._start(area_id, stream._scope(area_id, 1))
            http = "accepted" if accepted else "rejected"
        except hue_stream.StreamRefusal as error:
            http = "rejected" if error.outcome == "definitely-rejected" else "not-sent"
            exception = type(error).__name__
        except Exception as error:
            http = _start_failure(error, self.output["evidence"]["start_reply"][-1])
            exception = type(error).__name__
        finally:
            bridge._leases.pop(area_id, None)
        self.changed = http != "not-sent"
        self.step("foreign-start", http, started, **({"exception": exception} if exception else {}))
        if http == "not-sent":
            raise Refused("interrupted" if self.interrupted() else "start-not-sent")
        end = self.clock().mono + 3
        preserved, readable, read_errors = True, 0, 0
        while True:
            at = self.clock().mono
            after_window = at >= end
            try:
                observed = self.areas(at + .5 if after_window else min(end, at + .5))
            except Refused:
                # A successful read with an invalid owner/binding is positive
                # evidence. Later recovery cannot erase that observation.
                readable += 1
                preserved = False
            except (AdapterError, hue_stream.StreamRefusal, TimeoutError, OSError, HTTPException):
                read_errors += 1  # unreadable is uncertainty, never ownership loss
            else:
                readable += 1
                if observed["status"] == "active" and stream.own_identity(observed.get("active_streamer")):
                    # Before a wait, any DTLS handshake, frame or light command.
                    stream.release_if_owned(area_id, timeout=1)
                    self.step("foreign-owner", "stolen", started)
                    self.step("release", "local-only")
                    self.output["evidence"]["owner_preserved"] = False
                    self.output["timings"]["foreign_observation_seconds"] = round(self.clock().mono - started, 6)
                    try:
                        self.inactive("stolen_to_inactive_seconds", self.clock().mono)
                    except Exception:
                        pass  # stolen remains the verdict, including on timeout
                    raise Refused("stolen")
                preserved &= observed["status"] == "active" and observed.get("active_streamer") == original
            if self.interrupted():
                raise Refused("interrupted")
            if after_window:
                break
            self.wait(max(0, min(.5 - (self.clock().mono - at), end - self.clock().mono)))
        self.output["timings"]["foreign_observation_seconds"] = round(self.clock().mono - started, 6)
        self.output["evidence"].update(owner_preserved=preserved if readable else None,
            readable_samples=readable, observation_read_errors=read_errors)
        if not preserved:
            raise Refused("owner-not-preserved")
        if not readable:
            raise Refused("start-unconfirmed")
        if http == "unclassified-reply":
            raise Refused("foreign-preserved-start-unclassified")
        if http == "invalid-reply":
            raise Refused("foreign-preserved-start-invalid-reply")
        if http == "no-reply":
            raise Refused("foreign-preserved-start-no-reply")
        if http not in ("accepted", "rejected"):
            raise Refused("start-unconfirmed")
        self.step("foreign-owner", "refused" if http == "rejected" else "owner-preserved", started)

    def read_members(self, *, require_static=False):
        self.result(self.adapter.refresh("current", context=self.context(cleanup=True)), cleanup=True)
        # The public current projection deliberately omits gradients/effects.
        # Inspect authoritative native rows before allowing a restorable claim.
        lights = self.adapter.bridge._read("light", self.clock().mono + 3)
        self.nonstatic = set()
        for element in self.adapter.binding.elements:
            try:
                self.static(lights.get(element.light, {}))
            except Refused:
                if require_static:
                    raise
                self.nonstatic.add(element.light)
        self.adapter._record_support(lights)
        states = self.adapter.observed_state
        if states is None or any(type(s.get("on")) is not bool for s in states):
            raise Refused("snapshot-not-restorable")
        return tuple(self.control(s) for s in states)

    @staticmethod
    def static(light):
        for field in ("gradient", "effects", "effects_v2", "dynamics", "timed_effects", "signaling"):
            value = light.get(field, {})
            if not isinstance(value, dict):
                raise Refused("snapshot-not-restorable")
            if field == "gradient" and value.get("points") not in (None, []):
                raise Refused("snapshot-not-restorable")
            if field == "effects" and any(value.get(k, "no_effect") != "no_effect" for k in ("status", "effect")):
                raise Refused("snapshot-not-restorable")
            if field == "effects_v2":
                for part in ("status", "action"):
                    effect = value.get(part, {})
                    if not isinstance(effect, dict) or effect.get("effect", "no_effect") != "no_effect":
                        raise Refused("snapshot-not-restorable")
            if field == "dynamics" and (value.get("status", "none") != "none" or value.get("speed_valid") is True):
                raise Refused("snapshot-not-restorable")
            if field == "timed_effects" and any(value.get(k, "no_effect") != "no_effect" for k in ("status", "effect")):
                raise Refused("snapshot-not-restorable")
            if field == "signaling":
                status = value.get("status", "no_signal")
                if isinstance(status, dict):
                    status = status.get("signal", "no_signal")
                if status != "no_signal" or value.get("signal", "no_signal") != "no_signal":
                    raise Refused("snapshot-not-restorable")
        if light.get("scene") or light.get("active_scene"):
            raise Refused("snapshot-not-restorable")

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

    def require_idle(self):
        if self.interrupted():
            raise Refused("interrupted")
        if self.areas()["status"] != "inactive":
            raise Refused("area-active")

    def command(self, element, body, *, cleanup=False):
        with self.diagnostic("command", "rejected"):
            if not cleanup:
                self.require_idle()
            elif self.areas()["status"] != "inactive":
                raise Refused("area-active")
            self.result(self.adapter.refresh("health", context=self.context(cleanup=cleanup)), cleanup=cleanup)
            result = restore_members(self.adapter, [(element, body)], context=self.context(cleanup=cleanup))
            self.changed |= result.outcome != "not-sent"
            self.result(result, cleanup=cleanup)

    def prepare_start(self, brightness):
        self.require_idle()
        before = self.read_members()
        if any(not s["on"] for s in before):
            for element in self.adapter.binding.elements:
                self.command(element, dict(on=dict(on=True), dimming=dict(brightness=max(
                    brightness, self.adapter._brightness_min[element.light])), dynamics=dict(duration=0)))
        baseline = self.read_members()
        self.require_idle()
        self.step("pre-start-baseline", "captured", count=len(baseline), on_count=sum(s["on"] for s in baseline))
        return baseline

    def stream_for(self, seconds, *, brightness=5, start=True):
        layout = self.adapter.read_layout()
        if layout.status != "ready":
            raise Refused("binding-mismatch")
        frame = ColourFrame(.125, PlaySettings(brightness=brightness), tuple(
            Sample(point["id"], dict(hue=0, sat=0)) for point in layout.path["points"]), layout.revision)
        # Claim, turning on initially-off members and the handshake have their
        # own ordinary three-second receipt. Measure the brief stream from its
        # first completed frame, without squeezing setup into the one-second run.
        if self.interrupted():
            raise Refused("interrupted")
        setup = self.clock().mono
        starts = len(self.output["evidence"].get("start_reply", []))
        result = self.adapter.apply_colours(frame, start=start, context=self.context())
        self.changed |= result.outcome != "not-sent"
        if result.outcome == "not-sent" and not self.changed and not self.interrupted():
            raise Refused("start-not-sent")
        replies = self.output["evidence"].get("start_reply", [])
        if (not self.interrupted() and result.error == "ambiguous-command" and len(replies) > starts
                and replies[-1]["outcome"] in ("unclassified-reply", "invalid-reply", "no-reply")):
            outcome = replies[-1]["outcome"]
            self.step("start", outcome, setup, exception=replies[-1]["exception"])
            raise Refused({"unclassified-reply": "start-unclassified", "invalid-reply": "start-invalid-reply",
                "no-reply": "start-no-reply"}[outcome])
        self.result(result)
        started, frames = self.clock().mono, 1
        self.last_frame_at = started
        if start:
            self.step("start", "accepted", setup)
        self.wait(.05)
        while self.clock().mono < started + seconds:
            if self.interrupted():
                raise Refused("interrupted")
            at = self.clock().mono
            if started + seconds - at < .8:
                break  # leave enough receipt budget for a fresh authoritative read
            # The final frame's receipt cannot outlive this streaming bound.
            context = DispatchContext(min(at + 3, started + seconds), lambda: not self.interrupted())
            self.result(self.adapter.apply_colours(frame, context=context))
            frames += 1
            self.last_frame_at = self.clock().mono
            self.wait(max(0, min(.05, started + seconds - self.clock().mono)))
        self.wait(max(0, started + seconds - self.clock().mono))
        if self.interrupted():
            raise Refused("interrupted")
        self.step("stream", "sent", started, frames=frames)
        return started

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
            self.result(self.adapter.refresh("health", context=self.context(cleanup=True)), cleanup=True)
            current = self.read_members()
            if state_matches(current, snapshot) and not self.nonstatic:
                self.step("restore", "skipped", started)
                self.output["evidence"]["restore"] = "confirmed"
                return
            for index, (element, state) in enumerate(zip(self.adapter.binding.elements, snapshot)):
                actual = self.read_members()[index]
                if state_matches(actual, state) and element.light not in self.nonstatic:
                    continue
                # The normal Hue look lane permits dimming/colour only with on.
                # Restore stored controls first, then return originally-off
                # members to off, with fresh guards for every command.
                body = dict(on=dict(on=True), dynamics=dict(duration=2000),
                            dimming=dict(brightness=state["brightness"]))
                if "ct" in state:
                    body["color_temperature"] = dict(mirek=state["ct"])
                if "xy" in state:
                    body["color"] = dict(xy=deepcopy(state["xy"]))
                self.command(element, body, cleanup=True)
                self.wait(2)
                if not state["on"]:
                    self.command(element, dict(on=dict(on=False), dynamics=dict(duration=2000)), cleanup=True)
                    self.wait(2)
            # Acknowledgement is insufficient. Verify the native active controls.
            confirmed = state_matches(self.read_members(require_static=True), snapshot) and self.areas()["status"] == "inactive"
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
        self.require_idle()
        self.result(self.adapter.refresh("layout", context=self.context()))
        snapshot = self.read_members(require_static=True)
        self.step("snapshot", "captured", count=len(snapshot), on_count=sum(s["on"] for s in snapshot))
        self.output["evidence"]["own_active_observed"] = False
        polled, restored = False, False
        try:
            for attempt, seconds in enumerate((3, 1), 1):
                polled, restored = False, False
                baseline = self.prepare_start(5)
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
                changed = [not state_matches(b, a) or e.light in self.nonstatic
                    for e, a, b in zip(self.adapter.binding.elements, snapshot, after)]
                state = "restored" if not any(changed) else "off" if all(not s["on"] for s in after) else "changed"
                behavior = "reverts-to-pre-stream" if state_matches(after, baseline) else "changed"
                neutral = hue._xy(dict(hue=0, sat=0))
                if not state_matches(after, baseline) and all(state_matches(s, dict(on=True, brightness=5, xy=neutral)) for s in after):
                    behavior = "keeps-last-frame"
                self.step("end-state", state, count=len(after), on_count=sum(s["on"] for s in after),
                          changed=changed, baseline_changed=[not state_matches(b, a) for a, b in zip(baseline, after)],
                          behavior=behavior, attempt=attempt)
                self.output["evidence"]["end_state"] = state
                restored = not any(changed)
        finally:
            self.finish(snapshot, polled, restored=restored)

    def finish(self, snapshot, polled=False, *, restored=False):
        live = self.adapter.binding.area in self.stream._sessions
        ended = self.clock().mono
        try:
            self.stream.release_if_owned(self.adapter.binding.area, timeout=1)
        except Exception:
            self.step("cleanup", "failed", message="cleanup-failed")
            self.output["verdict"] = "failed"
        if not polled and (live or self.stream.releasing(self.adapter.binding)):
            try:
                self.inactive("cleanup_to_inactive_seconds", ended)
            except Exception:
                pass
        if restored:
            self.step("restore", "skipped")
            self.output["evidence"]["restore"] = "confirmed"
        elif self.changed:
            self.restore(snapshot)

    def identify(self, seconds, *, item=None, strip=False):
        normal_end = item is not None or strip
        with self.diagnostic("snapshot"):
            self.require_idle()
            self.result(self.adapter.refresh("health", context=self.context()))
            snapshot = self.read_members(require_static=True)
        self.step("snapshot", "captured", count=len(snapshot), on_count=sum(s["on"] for s in snapshot))
        polled = False
        try:
            # Extinguish other members BEFORE lighting the selected one; every
            # command gets its own receipt and fresh authoritative guard.
            by_service = {e.service: e for e in self.adapter.binding.elements}
            for ordinal, proposed in enumerate(self.candidate.elements, 1):
                if strip or item is not None and ordinal != item:
                    continue
                selected = by_service[proposed.service]
                self.require_idle()
                for element in self.adapter.binding.elements:
                    if element != selected:
                        self.command(element, dict(on=dict(on=False), dynamics=dict(duration=0)))
                self.command(selected, dict(on=dict(on=True), dimming=dict(brightness=10),
                    color=dict(xy=hue._xy(dict(hue=0, sat=0))), dynamics=dict(duration=0)))
                with self.diagnostic("readback", "mismatch"):
                    actual = self.read_members()
                    expected = tuple(dict(on=True, brightness=10, xy=hue._xy(dict(hue=0, sat=0)))
                        if element == selected else dict(on=False) for element in self.adapter.binding.elements)
                    if not state_matches(actual, expected):
                        raise Refused("operation-failed")
                started = self.clock().mono
                with self.diagnostic("hold"):
                    while self.clock().mono < started + seconds:
                        if normal_end and self.hold_signal():
                            break
                        try:
                            self.require_idle()
                        except Refused as error:
                            if normal_end and self.hold_signal() and error.args == ("interrupted",):
                                break
                            raise
                        self.wait(min(.5, max(0, started + seconds - self.clock().mono)))
                    if normal_end:
                        self.hold_completed = True
                self.step("element", "shown", started, ordinal=ordinal)
            if item is not None:
                return
            with self.diagnostic("prepare"):
                self.prepare_start(10)
            wire_for = {local: wire for wire, local in self.candidate.channels}
            order = self.candidate.strip_order[:1] if strip else self.candidate.strip_order
            for ordinal, channel in enumerate(order, 1):
                if self.interrupted():
                    raise Refused("interrupted")
                # First item requires inactive; subsequent items keep the one
                # verified local lease, with ordinary per-frame owner guards.
                if ordinal == 1:
                    self.require_idle()
                self.stream._library.channel = wire_for[channel]
                with self.diagnostic("stream"):
                    started = self.identify_stream_for(seconds, start=ordinal == 1, normal_end=normal_end)
                if strip:
                    self.hold_completed = True
                    self.step("first-channel", "shown", started)
                else:
                    self.step("channel", "shown", started, ordinal=ordinal)
            started = self.clock().mono
            with self.diagnostic("close-notify"):
                self.stream.release_if_owned(self.adapter.binding.area, timeout=1)
            self.step("close-notify", "local-only", started)
            try:
                self.inactive("close_to_inactive_seconds", started)
            finally:
                polled = True
        finally:
            self.finish(snapshot, polled)

    def identify_stream_for(self, seconds, *, start, normal_end=False):
        channels = tuple((wire, dict(hue=0, sat=0)) for wire, _ in self.candidate.channels)
        setup = self.clock().mono
        frames = 0
        def send(context, *, claim=False):
            nonlocal frames
            with self.diagnostic("stream", "rejected"):
                result = identify_frame(self.adapter, channels, start=claim, context=context)
                self.changed |= result.outcome != "not-sent"
                if result.outcome == "accepted":
                    frames += 1
                # The signal can fence an in-flight receipt too. Only a clean
                # accepted/not-sent receipt after an actual frame is a normal
                # hold end; rejection, ambiguity and quarantine still fail.
                if (normal_end and self.hold_signal() and frames
                        and result.outcome in ("accepted", "not-sent")
                        and result.error in (None, "deadline-exceeded") and result.quarantine_epoch is None):
                    return
                self.result(result)
        send(self.context(), claim=start)
        started = self.clock().mono
        if start:
            self.step("start", "accepted", setup)
        self.wait(.05)
        while self.clock().mono < started + seconds:
            at = self.clock().mono
            if normal_end and self.hold_signal():
                break
            if self.interrupted():
                raise Refused("interrupted")
            if started + seconds - at < .8:
                break
            send(DispatchContext(min(at + 3, started + seconds), lambda: not self.interrupted()))
            self.wait(max(0, min(.05, started + seconds - self.clock().mono)))
        # Bounded polls also notice Python's signal flag, which deliberately
        # does not call Event.set() from the handler.
        while self.clock().mono < started + seconds and not (normal_end and self.hold_signal()):
            if self.interrupted():
                raise Refused("interrupted")
            self.wait(min(.05, max(0, started + seconds - self.clock().mono)))
        if self.interrupted() and not (normal_end and self.hold_signal()):
            raise Refused("interrupted")
        self.step("stream", "sent", started, frames=frames)
        return started

    def verify_candidate(self):
        area = self.areas()
        bridge = self.adapter.bridge
        resources = {kind: bridge._read(kind, self.clock().mono + 3)
            for kind in ("entertainment", "light", "device")}
        try:
            live = v3._hue_binding(hue_binding_readout.candidate(resources, self.candidate.area, area))
        except Exception:
            raise Refused("binding-mismatch") from None
        if ({(e.service, e.light, e.device) for e in live.elements}
                != {(e.service, e.light, e.device) for e in self.candidate.elements}):
            raise Refused("binding-mismatch")


def candidate_binding(path, area=None):
    try:
        with v3._configuration("candidate-file", light="-", field="candidate"):
            raw = v3.PrivateFile(v3._path(path)).read(limit=v3.MAX_CONFIG_BYTES)
        value = v3._json(raw)
        if not isinstance(value, dict) or value.keys() != {"bindings"} or not isinstance(value["bindings"], list):
            raise Refused("candidate-invalid")
        matches = [b for b in value["bindings"] if isinstance(b, dict) and (area is None or b.get("area") == area)]
        if len(matches) != 1:
            raise Refused("candidate-area-mismatch")
        binding = v3._hue_binding(matches[0])
    except Refused:
        raise
    except Exception:
        raise Refused("candidate-invalid") from None
    if len(binding.channels) > 20:
        raise Refused("too-many-channels")
    return binding


def execute(args, *, environ=None, stop=None, clock=v3.clock, wait=None,
            transport_factory=hue.HueHTTPS, library_loader=hue_dtls.OpenSSL.load, port=2100):
    stop = stop or threading.Event()
    check = Check(clock, wait or stop.wait, stop)
    started = clock().mono
    authority = None
    try:
        identifying = args.phase in IDENTIFY_PHASES
        interactive = args.phase in ("identify-item", "identify-strip")
        if args.phase == "all":
            raise Refused("phase-all-needs-operator-transition")
        if args.phase not in ("foreign-active", "own-release", *IDENTIFY_PHASES):
            raise Refused("invalid-arguments")
        if args.phase == "foreign-active" and not args.operator_confirmed_sync_on:
            raise Refused("operator-confirmation-required")
        if check.interrupted():
            raise Refused("interrupted")
        if args.phase == "identify" and (not math.isfinite(args.seconds) or not 0 < args.seconds <= 10):
            raise Refused("invalid-arguments")
        hold = getattr(args, "hold", 120)
        item = getattr(args, "item", None)
        if (interactive and (not hue._number(hold, 1, 600))
                or args.phase == "identify-item" and (type(item) is not int or item < 1)
                or args.phase != "identify-item" and item is not None):
            raise Refused("invalid-arguments")
        source = dict(os.environ if environ is None else environ)
        source.update({v3.SWITCH: "1", v3.CONFIG: args.config})
        if args.state_directory:
            source[v3.STATE] = args.state_directory
        config = v3.load_config(source)
        check.step("configuration", "validated")
        row = next((r for r in config.lights if r.public.adapter.light == args.light), None)
        if row is None:
            raise Refused("light-not-configured")
        check.output["light"] = None if identifying else row.public.adapter.light
        if row.public.adapter.adapter != "hue" or not row.options:
            raise Refused("hue-not-configured")
        if row.public.adapter.listed_only:
            raise Refused("listed-only")
        if "binding" not in row.options and not identifying:
            raise Refused("not-bound")
        binding = v3._hue_binding(row.options["binding"]) if "binding" in row.options else None
        if identifying:
            check.candidate = candidate_binding(args.candidate, binding.area if binding else None)
            if args.phase == "identify-item" and item > len(check.candidate.elements):
                raise Refused("invalid-arguments")
            if binding and len(check.candidate.channels) != len(binding.channels):
                raise Refused("channel-count-mismatch")
            if binding and ({(e.service, e.light, e.device) for e in check.candidate.elements}
                    != {(e.service, e.light, e.device) for e in binding.elements}
                    or set(dict(check.candidate.channels)) != set(dict(binding.channels))):
                raise Refused("binding-mismatch")
            binding = check.candidate
            members = {e.light for e in binding.elements}
            for other in config.lights:
                if other is not row and other.public.adapter.adapter == "hue" and "binding" in (other.options or {}):
                    if members.intersection(e.light for e in v3._hue_binding(other.options["binding"]).elements):
                        raise Refused("binding-overlap")
        if len(binding.channels) > 20:
            raise Refused("too-many-channels")
        route = next((r for r in row.routes if r.route == "direct"), None)
        if route is None or route.endpoint is None:
            raise Refused("direct-bridge-required")
        with stopped_runtime(config):
            check.step("runtime-lock", "held")
            if identifying and "binding" in row.options:
                require_row_recovered(row)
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
            if identifying:
                library = _IdentifyCodec(library)
            transport = transport_factory(f"https://{route.endpoint.address}:{route.endpoint.port}",
                bridge_id=row.options["bridge_id"], bridge_mac=row.options["bridge_mac"],
                load_credentials=lambda: authority)
            recovery_directory = None if identifying else row.options["recovery_directory"]
            bridge = _CheckBridge(transport, owner=owner, clock=clock,
                recovery=hue.HueRecoveryJournal(recovery_directory) if recovery_directory is not None else None,
                **({"wait": wait} if wait else {}))
            try:
                # Local capability for this attended experiment only. Never set
                # the process environment or the production class attestation.
                stream = bridge._stream = _CheckStream(bridge, transport, library, port=port,
                    check=check, authority=authority)
                stream.commissioned = True
                adapter = hue.HueAdapter(replace(row.public.adapter, mode="direct", credential_owner=owner),
                    bridge=bridge, binding=binding)
                check.adapter, check.stream = adapter, stream
                stream.identify(clock().mono + 2)
                check.areas()
                if args.phase == "foreign-active":
                    check.foreign()
                elif args.phase == "own-release":
                    check.own()
                else:
                    with check.diagnostic("candidate", "rejected"):
                        check.verify_candidate()
                    # Do not let a refused, unverified candidate seed even the
                    # tool's recovery fingerprint. No adapter operation precedes
                    # this point; all later writes use the private tool journal.
                    with check.diagnostic("recovery", "rejected"):
                        recovery_directory = identify_recovery(config.state_dir, config.lights)
                        bridge._recovery = hue.HueRecoveryJournal(recovery_directory)
                        adapter._load_recovery()
                        if adapter._recovery_bad:
                            raise Refused("identify-evidence-pending")
                    with check.diagnostic("identify"):
                        check.identify(hold if interactive else args.seconds,
                            item=item, strip=args.phase == "identify-strip")
                if check.output["evidence"].get("restore") == "failed":
                    raise Refused("restore-failed")
                if check.output["verdict"] != "failed":
                    check.output["verdict"] = "passed"
            finally:
                try:
                    bridge.close()
                except Exception:
                    check.step("cleanup", "failed", message="cleanup-failed")
                    if check.output["verdict"] == "passed":
                        check.output["verdict"] = "failed"
                finally:
                    authority.clear()
            if identifying and check.output["verdict"] == "passed":
                clear_identify_recovery(recovery_directory, adapter)
    except Exception as error:
        verdict = "failed" if check.changed or check.output["verdict"] == "failed" else "refused"
        check.output["verdict"] = verdict
        allowed = {"invalid-arguments", "operator-confirmation-required", "light-not-configured", "hue-not-configured",
            "listed-only", "not-bound", "too-many-channels", "direct-bridge-required", "not-paired",
            "codec-unavailable", "unsafe-runtime-lock", "v3-runtime-must-be-off", "not-foreign-active",
            "binding-mismatch", "ownership-unknown", "stolen", "owner-not-preserved", "start-unconfirmed",
            "foreign-preserved-start-unclassified", "foreign-preserved-start-no-reply",
            "foreign-preserved-start-invalid-reply", "start-invalid-reply", "start-unclassified", "start-no-reply",
            "area-active", "snapshot-not-restorable", "interrupted", "release-timeout", "foreign-active",
            "phase-all-needs-operator-transition", "start-not-sent", "channel-count-mismatch",
            "candidate-invalid", "candidate-area-mismatch", "binding-overlap", "restore-failed", "cleanup-failed",
            "identify-recovery-conflict", "identify-evidence-pending", "row-recovery-pending"}
        word = error.args[0] if type(error) is Refused else error.word if isinstance(error, AdapterError) else None
        message = (configuration_message(error, "operation-failed") if isinstance(error, v3.ConfigurationError)
                   else word if type(word) is str and word in allowed else "operation-failed")
        check.step("result", verdict, message=message)
    finally:
        if authority is not None:
            authority.clear()
    check.output["timings"]["total_seconds"] = round(clock().mono - started, 6)
    code = (128 + stop.signal if getattr(stop, "signal", 0) and not (check.hold_completed and check.hold_signal()) else
            0 if check.output["verdict"] == "passed" else 2 if check.output["verdict"] == "refused" else 1)
    return check.output, code


def main(argv=None):
    parser = Parser(description=__doc__)
    parser.add_argument("--config", required=True, help="absolute v3 runtime config path")
    parser.add_argument("--light", required=True, help="configured public Hue light id")
    parser.add_argument("--state-directory", help="existing v3 state directory; otherwise STATE_DIRECTORY")
    parser.add_argument("--phase", required=True, choices=("foreign-active", "own-release", *IDENTIFY_PHASES, "all"),
                        help="separate attended phase; all refuses before any I/O")
    parser.add_argument("--operator-confirmed-sync-on", action="store_true", help="person has started TV sync")
    parser.add_argument("--candidate", help="private service-owned 0600 binding-candidates.json for identify")
    parser.add_argument("--seconds", type=float, default=4, help="identify hold per item, greater than 0 and at most 10")
    parser.add_argument("--item", type=int, help="identify-item candidate element ordinal, starting at 1")
    parser.add_argument("--hold", type=float, default=120, help="interactive hold seconds, 1 to 600; SIGINT/SIGTERM ends normally")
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
