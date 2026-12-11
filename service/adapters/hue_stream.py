"""Private Hue Start/DTLS lifecycle. Production never sends CLIP Stop.

Close the local session once; keep ownership/release evidence until an ordered
inactive observation. Commissioning is an operator gate, never inferred here.
"""

import logging
import os
import threading
import time

from .base import AdapterError, MAX_RAW_BYTES, canonical_bytes
from .hue_dtls import OpenSSL, encode_frame, rgb16

_ROOT = "/clip/v2/resource/entertainment_configuration"


class StreamRefusal(AdapterError):
    """Proven pre-send failure or explicit CLIP rejection, never uncertainty."""

    def __init__(self, word, outcome="not-sent"):
        super().__init__(word)
        self.outcome = outcome


class HueEntertainment:
    # Class attestation stays closed. An operator may separately commission the
    # no-Stop policy after recording physical bridge evidence.
    reviewed_nonstealing = False
    reviewed_codec = True
    manages_rest_budget = True

    RELEASE_SECONDS = 15
    # Cancellation may hold bridge._lock while waiting for the stream lock.
    # A stalled frame must release that lock promptly, within the receipt too.
    WRITE_SECONDS = .25

    def provision(self):
        """Pure capability check; construction probes the memoized loader."""
        return self._library is not None

    @property
    def codec_available(self):
        return self._library is not None

    def __init__(self, bridge, transport, library=None, *, port=2100):
        self._bridge, self._transport, self._library = bridge, transport, library
        self._port = port
        self._identity = None
        self._claimed = set()
        self._sessions, self._sequences = {}, {}
        self._provisioning = set()
        # Global order: bridge._lock before this lock. Never call bridge guards,
        # adapter truth/current or dispatch fences while holding this lock.
        # It orders frames, close_notify, release state and look changes only.
        self._lock = threading.RLock()
        self._releasing, self._looks = {}, {}
        self._flushing = threading.local()
        self.commissioned = os.environ.get("LIGHTYCON_HUE_STREAM_COMMISSIONED") == "1"
        if self.admitted and self._library is None:
            self._library = OpenSSL.load()

    @property
    def admitted(self):
        return self.reviewed_nonstealing is True or self.commissioned

    def identify(self, deadline, *, fence=lambda: True, refresh=False):
        """Scheduler startup check; keeps private identity out of observations."""
        from .hue import _rid
        if self._identity is None or refresh:
            reply = self._bridge._request("GET", "/auth/v1", deadline=deadline, fence=fence,
                                          optional_identity=True)
            identity = reply.get("application_id") if isinstance(reply, dict) else None
            if not _rid(identity) or self._identity is not None and identity != self._identity:
                raise AdapterError("sync-unknown")
            with self._lock:
                self._identity = identity

    def own_identity(self, streamer):
        return self._identity is not None and streamer == dict(rid=self._identity, rtype="auth_v1")

    def reconciliation_ready(self, binding, *, dispatches):
        """Local settlement/window gate, checked before recovery observations."""
        with self._bridge._lock:
            adapter = next((a for a in self._bridge._adapters if a.binding == binding), None)
            if (adapter is None or adapter._recovery_bad or adapter._active_writes
                    or adapter._is_binding_current() is not True or not dispatches):
                return False
            now = self._bridge.clock().mono
            window = max(self.RELEASE_SECONDS, adapter.RELAXATION_WINDOW) + adapter._relaxation_window()
            if (any(d not in adapter._settled_at or now < adapter._settled_at[d] + window
                    for d in dispatches)
                    or adapter._backoff_started is not None
                    and now < adapter._backoff_started + adapter._relaxation_window()):
                return False
            with self._lock:
                return binding.area not in self._sessions and binding.area not in self._provisioning

    def reconciliation_fence(self, binding, *, dispatches):
        """Read-only claim/stream proof; caller fences fresh collection evidence.

        This proves the old stream cannot still be ours, never pixel delivery
        or ordering of light writes. No lease, playback or remote action starts.
        """
        from .hue import _rid
        with self._bridge._lock:
            if (not self.reconciliation_ready(binding, dispatches=dispatches)
                    or self._bridge._binding_guard(binding, self._bridge.clock())[0] is not True):
                return False
            with self._lock:
                if not _rid(self._identity):
                    return False
                area = self._bridge._areas.get(binding.area, {})
                streamer = area.get("active_streamer")
                return (area.get("status") == "inactive" and streamer is None
                        or area.get("status") == "active" and isinstance(streamer, dict)
                        and streamer.keys() == {"rid", "rtype"} and streamer["rtype"] == "auth_v1"
                        and _rid(streamer["rid"]) and not self.own_identity(streamer))

    def _release_states(self, binding):
        """Matching release states; caller holds the stream lock."""
        from .hue import _services
        expected = {e.service for e in binding.elements}
        return [state for area, state in self._releasing.items()
                if area in self._bridge._areas and (area == binding.area
                    or expected.intersection(_services(self._bridge._areas[area])))]

    def releasing(self, binding):
        with self._lock:
            return bool(self._release_states(binding))

    def drop_look(self, binding):
        with self._lock:
            self._drop_look(binding)

    def _drop_look(self, binding):
        """drop_look's body; the caller holds the stream lock."""
        from .hue import _services
        expected = {e.service for e in binding.elements}
        for area in list(self._looks):
            if area in self._bridge._areas and (area == binding.area
                    or expected.intersection(_services(self._bridge._areas[area]))):
                self._looks.pop(area, None)

    def drop_look_before(self, binding, *, deadline, clock):
        """drop_look for an accepted A13 Start, bounded by its deadline.

        The lock is awaited only for the time left before `deadline` (on
        `clock().mono`) and the deadline is checked again under it: past it,
        the look is kept and deadline-exceeded is raised.
        """
        if not self._lock.acquire(timeout=max(0, deadline - clock().mono)):
            raise AdapterError("deadline-exceeded")
        try:
            if clock().mono >= deadline:
                raise AdapterError("deadline-exceeded")
            self._drop_look(binding)
        finally:
            self._lock.release()

    def cancel_look(self, binding):
        if getattr(self._flushing, "area", None) != binding.area:
            self.drop_look(binding)

    def ending_members(self, area):
        with self._lock:
            return area in self._releasing

    def observe(self, areas, *, complete=False):
        """Only called on authoritative collections or ordered area events."""
        with self._lock:
            if complete:
                missing = (self._releasing.keys() | self._claimed
                           | self._sessions.keys() | self._looks.keys()) - areas.keys()
                for area in missing:
                    self.cancel(area)
                    self._releasing.pop(area, None)
                    self._claimed.discard(area)
                    self._looks.pop(area, None)
            self.expire()  # a late inactive observation cannot resurrect a look
            for area, observed in areas.items():
                if observed.get("status") == "active" and self.own_identity(observed.get("active_streamer")):
                    if area not in self._sessions and area not in self._claimed:
                        self._releasing.setdefault(area, [self._bridge.clock().mono, False])
                elif observed.get("status") == "inactive" and observed.get("active_streamer") is None:
                    self.cancel(area)
                    self._releasing.pop(area, None)
                    self._claimed.discard(area)
                elif observed.get("active_streamer") is not None:
                    # A foreign streamer takes precedence even during release.
                    from .hue import _services
                    members = _services(observed)
                    for pending in list(self._looks):
                        if members.intersection(_services(self._bridge._areas.get(pending, {}))):
                            self._looks.pop(pending, None)
            self.expire()

    def expire(self):
        with self._lock:
            for area, state in self._releasing.items():
                if self._bridge.clock().mono - state[0] >= self.RELEASE_SECONDS and not state[1]:
                    state[1] = True
                    logging.getLogger(__name__).warning("hue-release-timeout")
            for area, (adapter, _) in list(self._looks.items()):
                states = self._release_states(adapter.binding)
                if states and all(state[1] for state in states):
                    self._looks.pop(area, None)

    def defer_look(self, adapter, intent):
        with self._lock:
            self.expire()
            states = self._release_states(adapter.binding)
            if not states:
                return False
            if any(not state[1] for state in states):
                self._looks[adapter.binding.area] = (adapter, intent)
            return True

    def flush_looks(self, deadline):
        """Scheduler only; ordinary adapter guards recheck before each write."""
        from .base import DispatchContext
        with self._lock:
            self.expire()
            ready = [(area, value) for area, value in self._looks.items()
                     if not self.releasing(value[0].binding)]
        for area, (adapter, intent) in ready:
            # Keep the look if the scheduler cannot acquire a fresh ordinary
            # command window. Never block a reader or dispatch from an SSE.
            if self._bridge.clock().mono >= deadline:
                return
            with self._lock:
                current = self._looks.get(area)
                if current is None or current[1] is not intent:
                    continue
            if self._bridge._guard(adapter, self._bridge.clock()) != (True, False):
                continue
            pending = current
            def current_look():
                return (self._looks.get(area) is pending
                        and self._bridge._guard(adapter, self._bridge.clock()) == (True, False))
            self._flushing.area = area
            try:
                adapter.set_power(**intent, transition=2,
                    context=DispatchContext(min(deadline, self._bridge.clock().mono + 3), current_look))
            finally:
                self._flushing.area = None
                with self._lock:
                    if self._looks.get(area) is pending:
                        self._looks.pop(area, None)
            # A dispatched look is never replayed, including uncertain writes.

    def _scope(self, area, timeout):
        from .hue import _number
        if not _number(timeout, .000001, 3):
            raise AdapterError("deadline-exceeded")
        adapter = self._bridge._leases.get(area)
        if adapter is None or adapter.binding.area != area:
            raise AdapterError("sync-unknown")
        token = adapter._generation
        deadline = self._bridge.clock().mono + timeout
        wall = time.monotonic() + timeout
        operation = getattr(adapter._calls, "active", None)
        context = operation["context"] if operation else None
        def current():
            try:
                # The HTTPS send worker has a different thread-local call lane.
                # Retain this receipt's actual fence across that boundary.
                return (adapter._current(token) and self._bridge.clock().mono < deadline
                        and time.monotonic() < wall and not self._bridge._closed
                        and (context is None or context.is_current() is True
                             and self._bridge.clock().mono < context.deadline))
            except Exception:
                return False
        return adapter, deadline, wall, current, [False]

    def _request(self, method, path, body, scope, *, kind="read", guard=False):
        from .hue import ClipReply, _number
        adapter, deadline, wall, current, sent = scope
        if guard and adapter._guard_deadline is not None:
            deadline = min(deadline, adapter._guard_deadline)
        if not current():
            raise (AdapterError if sent[0] else StreamRefusal)("deadline-exceeded")
        try:
            self._bridge._slot(kind, deadline)
        except AdapterError as error:
            raise (AdapterError if sent[0] else StreamRefusal)(error.word) from None
        remaining = min(deadline - self._bridge.clock().mono, wall - time.monotonic())
        if not current() or remaining <= 0:
            raise (AdapterError if sent[0] else StreamRefusal)("deadline-exceeded")
        extra = dict(drain_deadline=time.monotonic() + remaining + 30,
                     closed_clock=self._bridge.clock, send_fence=current) if method == "PUT" else {}
        request = self._transport.stream_request if method == "PUT" else self._transport.request
        previous = sent[0]
        sent[0] |= method == "PUT"
        try:
            reply = request(method, path, body, timeout=remaining, **extra)
        except AdapterError as error:
            if not previous and error.word != "ambiguous-command":
                raise StreamRefusal(error.word) from None
            raise
        if (not isinstance(reply, ClipReply) or type(reply.status) is not int
                or not 100 <= reply.status <= 599
                or len(canonical_bytes(reply.body)) > MAX_RAW_BYTES):
            raise AdapterError("ambiguous-command" if method == "PUT" else "device-unreachable")
        if reply.status == 429:
            retry = reply.retry_after
            self._bridge._backoff_until = self._bridge.clock().mono + (
                retry if _number(retry, 0, 60) else min(30, 2 ** min(self._bridge._failures, 5)))
            self._bridge._failures += 1
        if reply.status == 401:
            self._bridge._revoke_authority()
            if method == "GET" and not sent[0]:
                raise StreamRefusal("not-paired")
        return reply

    def _areas(self, scope):
        from .hue import _resources, _services
        adapter = scope[0]
        start = self._bridge.clock().mono
        try:
            reply = self._request("GET", _ROOT, None, scope, guard=True)
            if reply.status != 200:
                raise AdapterError("sync-unknown")
            areas = _resources(reply.body, "entertainment_configuration")
            for area in areas.values():
                _services(area)
                if (area.get("status") not in ("active", "inactive")
                        or area["status"] == "inactive" and area.get("active_streamer") is not None):
                    raise AdapterError("sync-unknown")
            if self._bridge.clock().mono - start > 2:
                raise AdapterError("sync-unknown")
            return areas
        finally:
            if adapter._guard_remaining is not None:
                adapter._guard_remaining = max(0, adapter._guard_remaining - (self._bridge.clock().mono - start))

    def _idle(self, area, areas, adapter):
        from .hue import _services
        selected = areas.get(area)
        expected = {e.service for e in adapter.binding.elements}
        return (selected is not None and _services(selected) == expected
                and {c["channel_id"] for c in selected["channels"]} == set(dict(adapter.binding.channels))
                and all(a.get("status") == "inactive" and a.get("active_streamer") is None
                        for a in areas.values() if expected.intersection(_services(a))))

    def _start(self, area, scope):
        if not self.admitted:
            raise StreamRefusal("unsupported")
        reply = self._request("PUT", _ROOT + "/" + area, dict(action="start"), scope, kind="claim")
        body = reply.body
        if (isinstance(body, dict) and isinstance(body.get("errors"), list)
                and isinstance(body.get("data"), list)
                and all(isinstance(e, dict) and isinstance(e.get("description"), str) for e in body["errors"])):
            if (200 <= reply.status < 300 and body["errors"] == []
                    and body["data"] == [dict(rid=area, rtype="entertainment_configuration")]):
                return True
            if reply.status in (400, 401, 403, 404, 429) and body["errors"] and body["data"] == []:
                if reply.status == 401:
                    raise StreamRefusal("not-paired", "definitely-rejected")
                return False
        raise AdapterError("ambiguous-command")

    def claim_if_idle(self, area, *, timeout):
        from .hue import _rid
        if not self.admitted:
            raise StreamRefusal("unsupported")
        if not self.provision():
            raise StreamRefusal("unsupported")
        scope = self._scope(area, timeout)
        adapter, _, _, current, _ = scope
        if len(adapter.binding.channels) > 20:
            raise StreamRefusal("unsupported")
        if self.releasing(adapter.binding):
            raise StreamRefusal("sync-unknown")
        # Identity belongs to the validated key, never a guessed username/UUID.
        reply = self._request("GET", "/auth/v1", None, scope)
        identity = reply.body.get("application_id") if isinstance(reply.body, dict) else None
        if reply.status != 200 or not _rid(identity):
            return False
        if self._identity is not None and identity != self._identity:
            return False  # credential rotation requires retiring the old bridge
        self._identity = identity
        if not self._idle(area, self._areas(scope), adapter) or not current():
            self.cancel(area)
            return False
        # Provisional only: permits a matching ownership SSE during the PUT;
        # the caller still needs the complete authoritative readback afterward.
        with self._lock:
            self._claimed.add(area)
        try:
            if not self._start(area, scope):
                with self._lock:
                    self._claimed.discard(area)
                self.cancel(area)
                return False
            observed = self._areas(scope).get(area)
            streamer = observed.get("active_streamer") if observed else None
            if (observed is not None and observed.get("status") == "active"
                    and isinstance(streamer, dict) and streamer.keys() == {"rid", "rtype"}
                    and streamer["rtype"] == "auth_v1" and _rid(streamer["rid"])
                    and not self.owns(area, observed.get("active_streamer"))):
                with self._lock:
                    self._claimed.discard(area)
                self.cancel(area)
                return False  # active-area Start is a documented ownership no-op
            if (observed is None or observed.get("status") != "active"
                    or not self.owns(area, observed.get("active_streamer"))):
                self.cancel(area)  # local release ONLY; never stop a foreign owner
                raise AdapterError("ambiguous-command")
            if not current():
                self.cancel(area)
                raise AdapterError("ambiguous-command")
            return True
        except Exception:
            self.cancel(area)
            # Keep any possible local lease for later guarded cleanup. A timed
            # out Start is quarantined by the adapter, never retried here.
            raise

    def owns(self, area, streamer):
        with self._lock:
            return (area in self._claimed and self._identity is not None
                    and streamer == dict(rid=self._identity, rtype="auth_v1"))

    def send(self, area, channels, *, brightness, timeout):
        scope = self._scope(area, timeout)
        adapter, deadline, wall, current, _ = scope
        if (not self.owns(area, self._bridge._areas.get(area, {}).get("active_streamer"))
                or len(channels) > 20
                or len(channels) != len(adapter.binding.channels)
                or {wire for wire, _ in channels} != set(dict(adapter.binding.channels))):
            return False
        with self._lock:
            session = self._sessions.get(area)
            sequence = self._sequences.get(area, 0)
        frame = encode_frame(area, sequence, tuple((wire, rgb16(colour, brightness)) for wire, colour in channels))
        if session is None:
            material = self._transport._load()
            if self._transport._key() is None or not isinstance(material, dict):
                return False
            with self._lock:
                if area in self._provisioning:
                    return False
                self._provisioning.add(area)
            try:
                try:
                    session = self._library.connect(self._transport._host, self._port, self._identity,
                        material.get("client_key"), timeout=min(deadline - self._bridge.clock().mono, wall - time.monotonic()))
                except Exception:
                    session = None
                if session is None:
                    raise StreamRefusal("device-unreachable") from None
                # Cancellation during handshake cannot install a session.
                if not current():
                    session.close()
                    return False
                with self._lock:
                    if self._sessions.get(area) is not None or area not in self._claimed:
                        session.close()
                        return False
                    self._sessions[area] = session
            finally:
                del material
                with self._lock:
                    self._provisioning.discard(area)
        try:
            if not current():
                self.cancel(area)
                return False
            with self._lock:
                if self._sessions.get(area) is not session or area not in self._claimed:
                    self.cancel(area)
                    return False
                session.write(frame, timeout=min(self.WRITE_SECONDS,
                    deadline - self._bridge.clock().mono, wall - time.monotonic()))
                # Pace from completion; a handshake cannot cause a burst.
                self._bridge._next_stream = max(self._bridge._next_stream,
                    self._bridge.clock().mono + self._bridge.STREAM_INTERVAL)
                self._sequences[area] = (sequence + 1) & 255
            return True
        except Exception:
            self.cancel(area)
            raise AdapterError("device-unreachable") from None

    def release_if_owned(self, area, *, timeout):
        # Compatibility seam: release is entirely local, with no REST slot,
        # read, wait, retry, keep-alive or remote action.
        self.cancel(area)
        return True

    def cancel(self, area):
        with self._lock:
            self.expire()
            claimed = area in self._claimed
            session = self._sessions.pop(area, None)
            self._sequences.pop(area, None)
            self._claimed.discard(area)
            if claimed or session is not None:
                self._releasing.setdefault(area, [self._bridge.clock().mono, False])
            if session is not None:
                session.close()  # one nonblocking close_notify, then free
