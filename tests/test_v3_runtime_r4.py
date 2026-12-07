"""Gate regressions using synthetic private files and injected transports only."""

from copy import deepcopy
import http.client
import json
import os
from pathlib import Path
import threading
import types
import unittest
from unittest.mock import patch

from service import farbspiel, v3_runtime as v3
from service.adapters.base import Capabilities, DispatchContext, DispatchResult
from test_v3_runtime import Clock, Files, ObservedAdapter, light
from test_v3_runtime_http import MemorySocket, memory_request
from test_adapter_ha_shared import fixture, frame


class RuntimeCase(unittest.TestCase):
    def setUp(self):
        self.files, self.clock = Files(), Clock()
        self.addCleanup(self.files.close)

    def runtime(self, **kwargs):
        runtime = v3.Runtime(self.files.config(), producer=farbspiel, clock=self.clock, **kwargs)
        self.addCleanup(runtime.close)
        return runtime

    def observed(self):
        with patch.object(v3.AdapterFactory, "wled", lambda f, r: ObservedAdapter(r.public.adapter, self.clock)):
            runtime = self.runtime()
        adapter = runtime.registry.get("strip").adapter
        adapter.runtime = runtime
        return runtime, adapter


class StorageRegressions(RuntimeCase):
    def test_benign_edits_and_explicit_defaults_reuse_recovery(self):
        runtime = self.runtime()
        runtime.close()
        journal = self.files.state / "lights/strip/routes/direct/recovery.json"
        before = journal.read_bytes()
        row = self.files.value["lights"][1]
        row.update(name="Renamed strip", house_enabled=True, options=dict(segments=[0]))
        runtime = self.runtime()
        self.assertNotEqual(type(runtime.registry.get("strip").adapter), v3.InertAdapter)
        self.assertEqual(journal.read_bytes(), before)

    def test_nanoleaf_commissioning_flags_do_not_change_binding(self):
        self.files.value["lights"][1] = light("panels", "nanoleaf", index=2)
        runtime = self.runtime()
        runtime.close()
        self.files.value["lights"][1]["options"] = dict(verified_canvas=True, orientation_confirmed=True)
        runtime = self.runtime()
        self.assertNotEqual(type(runtime.registry.get("panels").adapter), v3.InertAdapter)

    def test_real_rebind_blocks_only_that_light_and_never_rewrites_evidence(self):
        self.files.value["lights"].append(light("other", "wled", index=3))
        runtime = self.runtime()
        runtime.close()
        directory = self.files.state / "lights/strip"
        before = {str(p.relative_to(directory)): p.read_bytes() for p in directory.rglob("*") if p.is_file()}
        self.files.value["lights"][1]["endpoint"]["port"] += 100
        runtime = self.runtime()
        self.assertEqual(runtime.registry.get("strip").adapter.truth().state, "unsupported")
        self.assertNotEqual(type(runtime.registry.get("other").adapter), v3.InertAdapter)
        self.assertEqual({str(p.relative_to(directory)): p.read_bytes()
                          for p in directory.rglob("*") if p.is_file()}, before)

    def test_fingerprint_covers_each_physical_binding_component(self):
        runtime = self.runtime()
        runtime.close()
        original = deepcopy(self.files.value)
        for field, value in (("devices", [{"mac": "02:00:00:00:00:09"}]),
                             ("physical_outputs", ["different-output"]),
                             ("options", dict(segments=[1]))):
            with self.subTest(field=field):
                self.files.value = deepcopy(original)
                self.files.value["lights"][1][field] = value
                changed = self.runtime()
                self.assertEqual(changed.registry.get("strip").adapter.truth().state, "unsupported")
                changed.close()

    def test_fenced_journals_and_pairing_remove_every_scratch(self):
        destination = self.files.root / "authority"
        for _ in range(5):
            with self.assertRaises(v3.AdapterError):
                v3._atomic(destination, dict(pending=[1]), current=lambda: False)
        custody = v3.CredentialCustody(None, destination, "panels", self.clock)
        self.assertFalse(custody("panels", b"synthetic-private-material", deadline=3, is_current=lambda: False))
        self.assertEqual(list(self.files.root.glob(".pending-*")), [])
        self.assertFalse(destination.exists())
        for failure in ("fsync", "replace"):
            with patch.object(v3.os, failure, side_effect=OSError()), self.assertRaises(OSError):
                v3._atomic(destination, b"synthetic-private-material")
            self.assertEqual(list(self.files.root.glob(".pending-*")), [])

    def test_journal_context_supports_explicit_deadline_and_generation_fence(self):
        path = self.files.root / "recovery.json"
        journal = v3.Journal(path, fresh=True, default_context=lambda: (3, lambda: self.clock().mono))
        self.addCleanup(journal.close)
        self.assertTrue(journal.save(dict(epoch=1), deadline=2, is_current=lambda: True))
        with self.assertRaises(v3.AdapterError):
            journal.save(dict(epoch=2), deadline=2, is_current=lambda: False)
        self.assertEqual(journal.load(), dict(epoch=1))
        self.assertEqual(list(self.files.root.glob(".pending-*")), [])

    def test_startup_sweeps_nested_scratch_only_after_runtime_lock(self):
        runtime = self.runtime()
        directory = self.files.state / "lights/strip"
        scratch = directory / ".pending-interrupted"
        scratch.write_bytes(b"synthetic-private-material")
        scratch.chmod(0o600)
        with self.assertRaises(v3.ConfigurationError):
            self.runtime()
        self.assertTrue(scratch.exists(), "a nonowner must not sweep live scratch")
        runtime.close()
        runtime = self.runtime()
        self.assertFalse(scratch.exists())
        self.assertTrue((directory / "binding.json").exists())

    def test_private_read_refuses_symlink_swap_after_lstat(self):
        target = self.files.root / "authority"
        target.write_bytes(b"synthetic-private-material")
        target.chmod(0o600)
        path = self.files.root / "readable"
        path.write_bytes(b"synthetic-placeholder")
        path.chmod(0o600)
        source = v3.PrivateFile(path)
        original = v3.PrivateFile.check
        def swap(file, **kwargs):
            original(file, **kwargs)
            path.unlink()
            path.symlink_to(target)
        with patch.object(v3.PrivateFile, "check", swap), self.assertRaises(OSError):
            source.read()

    def test_private_read_rechecks_open_inode_after_metadata_race(self):
        path = self.files.root / "authority"
        path.write_bytes(b"synthetic-private-material")
        path.chmod(0o600)
        original = os.open
        def changed(file, flags, *args, **kwargs):
            if file == path:
                path.chmod(0o644)
            return original(file, flags, *args, **kwargs)
        with patch.object(v3.os, "open", changed), self.assertRaises(v3.ConfigurationError):
            v3.PrivateFile(path).read()

    def test_path_itself_refuses_resolved_alias(self):
        alias = self.files.root / "alias"
        alias.symlink_to(self.files.state, target_is_directory=True)
        with self.assertRaises(v3.ConfigurationError):
            v3._path(str(alias / "authority"))


class SchedulerRegressions(RuntimeCase):
    def ha_scheduler(self, adapter, clock):
        entry = types.SimpleNamespace(adapter=adapter, config=types.SimpleNamespace(adapter=types.SimpleNamespace(light="strip")))
        rt = types.SimpleNamespace(clock=clock, inspect=lambda lid: None, paint=lambda lid: None,
                                   process_events=lambda: None, foreign=lambda lid: None)
        rt.registry = types.SimpleNamespace(get=lambda lid: entry)
        class Registry:
            def __iter__(self):
                return iter([entry])
            def get(self, lid):
                return entry
        rt.registry = Registry()
        scheduler = v3.Scheduler(rt, workers=1)
        self.addCleanup(scheduler.close)
        return scheduler

    def test_sustained_multi_entity_echoes_do_not_hide_person(self):
        for count in (2, 4):
            with self.subTest(entities=count):
                ended = []
                adapter, client, core, clock = fixture(count=count, ended=ended, real_budget=True)
                self.addCleanup(client.close)
                scheduler = self.ha_scheduler(adapter, clock)
                for surface in ("health", "current", "layout", "effect-list"):
                    scheduler.due[("strip", surface)] = float("inf")
                for second in range(60):
                    adapter.apply_colours(frame(adapter, dict(hue=(second * 7) % 360, sat=100)),
                                          context=DispatchContext(clock().mono + 3, lambda: True))
                    clock.advance(1)
                    scheduler.work("strip")
                    self.assertLessEqual(len(core._wire.messages), 1)
                state = deepcopy(core._states[client.binding.entities[0]])
                state.update(state="off", context=dict(id="person", user_id="other"))
                core.emit(entity=client.binding.entities[0], state=state)
                before = clock().mono
                clock.advance(1)
                scheduler.work("strip")
                self.assertTrue(ended)
                self.assertLessEqual(clock().mono - before, 1.1)
                self.assertEqual(scheduler.errors, 0)

    def test_event_drain_is_count_bounded_and_saturation_fails_closed(self):
        adapter, client, core, clock = fixture(count=2)
        self.addCleanup(client.close)
        client.subscribe()
        for _ in range(1000):
            core._wire.push(dict(type="pong"))
        scheduler = self.ha_scheduler(adapter, clock)
        for surface in ("health", "current", "layout", "effect-list"):
            scheduler.due[("strip", surface)] = float("inf")
        ended = []
        scheduler.runtime.foreign = ended.append
        wire = core._wire
        scheduler.work("strip")
        self.assertGreaterEqual(len(wire.messages), 872)
        self.assertFalse(client.stream_healthy)
        self.assertEqual(ended, ["strip"])

    def test_event_drain_keeps_the_original_absolute_deadline(self):
        adapter, client, core, clock = fixture(count=2)
        self.addCleanup(client.close)
        client.subscribe()
        for _ in range(20):
            core._wire.push(dict(type="pong"))
        scheduler = self.ha_scheduler(adapter, clock)
        for surface in ("health", "current", "layout", "effect-list"):
            scheduler.due[("strip", surface)] = float("inf")
        receive, visits = adapter.poll_events, []
        def delayed(*, timeout):
            visits.append(clock().mono)
            clock.advance(1)
            return receive(timeout=timeout)
        adapter.poll_events = delayed
        before = clock().mono
        scheduler.work("strip")
        self.assertEqual(len(visits), 3)
        self.assertEqual(clock().mono - before, 3)
        self.assertFalse(client.stream_healthy)

    def test_slow_ha_attempt_floor_and_fair_current_events(self):
        adapter, client, core, clock = fixture(count=2)
        self.addCleanup(client.close)
        scheduler = self.ha_scheduler(adapter, clock)
        original, health, visited = core.http, [], []
        refresh = adapter.refresh
        def slow(method, path, body, timeout):
            if path == "/api/":
                health.append(clock().mono)
            clock.advance(1.6)
            return original(method, path, body, timeout)
        def record(surface, **kwargs):
            visited.append(surface)
            return refresh(surface, **kwargs)
        core.http, adapter.refresh = slow, record
        start = clock().mono
        while clock().mono - start < 60:
            scheduler.work("strip")
            clock.advance(.1)
        self.assertGreaterEqual(len(health), 3)
        self.assertTrue(all(b - a >= 5 for a, b in zip(health, health[1:])), health)
        self.assertGreater(visited.count("current"), 2)
        self.assertIn(("strip", "events"), scheduler.last_attempt)
        self.assertEqual(scheduler.errors, 0)

    def test_local_skips_stay_due_but_do_not_spin(self):
        runtime, adapter = self.observed()
        adapter.skip = True
        for i in range(50):
            self.clock.now = i / 10
            runtime.scheduler.work("strip")
        self.assertEqual([s for s, _ in adapter.calls].count("health"), 1)
        self.assertNotIn(("strip", "health"), runtime.scheduler.due)
        self.assertEqual(adapter.observe().direct_health, 0)

    def test_guard_runs_with_original_context_without_snapshot_lock(self):
        runtime, adapter = self.observed()
        calls = []
        def guard(*, context):
            self.assertFalse(runtime.api.lock._is_owned())
            calls.append((self.clock().mono, context.deadline))
            return DispatchResult("not-sent", error="deadline-exceeded")
        adapter.refresh_guard = guard
        for i in range(30):
            self.clock.now = i / 10
            runtime.scheduler.work("strip")
        self.assertGreaterEqual(len(calls), 2)
        self.assertTrue(all(deadline == at + 3 for at, deadline in calls))
        self.assertTrue(all(b[0] - a[0] >= 1 for a, b in zip(calls, calls[1:])))

    def test_deferred_old_adapter_generation_cannot_end_new_playback(self):
        runtime, adapter = self.observed()
        playback = runtime.api.playbacks["strip"]
        playback.update(running=True, playing="scene", started_at=self.clock().wall)
        runtime.owned_generations["strip"] = (runtime.api.generations["strip"], 10)
        runtime.foreign("strip", adapter_generation=9)
        runtime.process_events()
        self.assertTrue(playback["running"])
        runtime.foreign("strip", adapter_generation=10)
        runtime.process_events()
        self.assertFalse(playback["running"])
        self.assertEqual(playback["last_end"]["look"], "none")

    def test_shutdown_waits_for_inflight_request_before_adapter_close(self):
        runtime, adapter = self.observed()
        entered, release, drained = threading.Event(), threading.Event(), threading.Event()
        def request(*args):
            entered.set()
            release.wait(2)
            self.assertFalse(adapter.closed)
            drained.set()
            return 200, {}
        with patch.object(v3.api_v3, "handle_request", request):
            worker = threading.Thread(target=lambda: runtime.handle({}))
            closer = threading.Thread(target=runtime.close)
            try:
                worker.start()
                self.assertTrue(entered.wait(1))
                closer.start()
                self.assertFalse(drained.wait(.05))
                self.assertFalse(adapter.closed)
            finally:
                release.set()
                worker.join(2)
                closer.join(2)
        self.assertFalse(worker.is_alive())
        self.assertFalse(closer.is_alive())
        self.assertTrue(drained.is_set())
        self.assertTrue(adapter.closed)


class WireRegressions(RuntimeCase):
    def assert_wire_error(self, raw, code, *, method="GET"):
        response = http.client.HTTPResponse(MemorySocket(raw), method=method)
        response.begin()
        self.assertEqual(response.status, code)
        self.assertEqual(response.getheader("Content-Type"), "application/json")
        body = b'{"error":"bad-request"}'
        self.assertEqual(response.getheader("Content-Length"), str(len(body)))
        self.assertEqual(response.read(), b"" if method == "HEAD" else body)

    def test_unsupported_methods_keep_501_bad_request(self):
        runtime = self.runtime()
        server = types.SimpleNamespace(v3_runtime=runtime)
        for method in ("HEAD", "PUT", "PATCH", "DELETE", "TRACE", "UNKNOWN"):
            with self.subTest(method=method):
                raw = memory_request(farbspiel, server, method, "/api/status")
                self.assert_wire_error(raw, 501, method=method)
                if method == "HEAD":
                    self.assertEqual(raw.split(b"\r\n\r\n", 1)[1], b"")

    def test_pre_dispatch_parse_errors_use_closed_400_code(self):
        runtime = self.runtime()
        server = types.SimpleNamespace(v3_runtime=runtime)
        for raw in (b"GET / HTTP/2.0\r\n\r\n", b"GET / HTTP/not-a-version\r\n\r\n",
                    b"GET /" + b"x" * 65537 + b" HTTP/1.1\r\n\r\n",
                    b"GET / HTTP/1.1\r\nX: " + b"x" * 65537 + b"\r\n\r\n",
                    b"GET / HTTP/1.1\r\n" + b"X: x\r\n" * 101 + b"\r\n"):
            with self.subTest(request=raw[:40]):
                sock = MemorySocket(raw)
                farbspiel.Handler(sock, ("127.0.0.1", 12345), server)
                self.assert_wire_error(sock.output.getvalue(), 400)

    def test_early_parse_errors_have_status_line_with_http_09_default(self):
        runtime = self.runtime()
        server = types.SimpleNamespace(v3_runtime=runtime)
        # Older Python parsers can reject a version before replacing this
        # default; HTTP/0.9 suppresses all status/header writes in the base class.
        for code in (400, 505):
            def early_error(handler):
                handler.command = None
                handler.requestline = "GET / HTTP/2.0"
                handler.request_version = "HTTP/0.9"
                handler.send_error(code)
                return False
            with self.subTest(code=code), patch.object(farbspiel.Handler, "parse_request", early_error):
                sock = MemorySocket(b"GET / HTTP/2.0\r\n\r\n")
                farbspiel.Handler(sock, ("127.0.0.1", 12345), server)
                self.assert_wire_error(sock.output.getvalue(), 400)

    def test_accepted_reply_is_preserved_when_bookkeeping_crosses_deadline(self):
        runtime = self.runtime()
        server = types.SimpleNamespace(v3_runtime=runtime)
        def accepted(*args):
            self.clock.advance(4)
            return 200, {"accepted": True}
        with patch.object(v3.api_v3, "handle_request", accepted):
            raw = memory_request(farbspiel, server, "POST", "/api/start", {})
        self.assertIn(b" 200 ", raw.split(b"\r\n")[0])
        self.assertEqual(json.loads(raw.split(b"\r\n\r\n")[1]), dict(accepted=True))

    def test_durable_header_tracks_actual_library_factory(self):
        for durable in (False, True):
            factory = None if durable else (lambda directory: v3.api_v3.MemoryLibrary(
                v3.factory_catalogue(farbspiel, self.clock().wall)))
            runtime = self.runtime(library_factory=factory)
            raw = memory_request(farbspiel, types.SimpleNamespace(v3_runtime=runtime), "GET", "/api/status")
            self.assertIn(b"X-Lightycon-Library-Durable: " + str(durable).lower().encode() + b"\r\n", raw)
            runtime.close()

    def test_sixteen_handler_capacity_and_slot_release(self):
        class Base:
            def __init__(self):
                self.accepted, self.closed, self.finished = [], [], []
            def process_request(self, request, address):
                self.accepted.append(request)
            def shutdown_request(self, request):
                self.closed.append(request)
            def process_request_thread(self, request, address):
                self.finished.append(request)
        server = v3.bounded_server(Base)()
        peers = [MemorySocket(b"") for _ in range(17)]
        for peer in peers:
            server.process_request(peer, ("127.0.0.1", 1))
        self.assertEqual(len(server.accepted), 16)
        self.assertEqual(server.closed, [peers[16]])
        self.assertIn(b" 503 ", peers[16].output.getvalue().split(b"\r\n")[0])
        server.process_request_thread(peers[0], ("127.0.0.1", 1))
        replacement = MemorySocket(b"")
        server.process_request(replacement, ("127.0.0.1", 1))
        self.assertEqual(server.accepted[-1], replacement)


class SeamRegressions(RuntimeCase):
    def optional(self, module, builder):
        original = v3.importlib.import_module
        def load(name):
            if name == "service.adapters." + module:
                return types.SimpleNamespace(build_runtime_adapter=builder)
            return original(name)
        return patch.object(v3.importlib, "import_module", load)

    def test_optional_context_has_custody_journal_clock_foreign_and_shared_bridge(self):
        self.files.value["lights"] = [light(listed=True), light("area", "hue", index=2), light("area-two", "hue", index=3)]
        self.files.value["lights"][2]["endpoint"] = deepcopy(self.files.value["lights"][1]["endpoint"])
        contexts, connections, closes, callbacks = [], [], [], []
        def builder(context):
            contexts.append(context)
            self.assertIs(context.clock, self.clock)
            self.assertNotIn(str(self.files.root), repr(context))
            self.assertEqual(context.state_dir, self.files.state / "lights" / context.row.public.adapter.light)
            journal = context.journal()
            self.assertIsNone(journal.load())
            alternate = context.journal(name="ha-recovery", initial={"epoch": 0})
            self.assertEqual(alternate.load(), {"epoch": 0})
            for name in ("../escape", "binding"):
                with self.assertRaises(v3.ConfigurationError):
                    context.journal(name=name)
            custody = context.custody()
            self.assertIsNone(custody.load())
            self.assertNotIn(str(self.files.root), repr(custody))
            def create():
                context.register_close(lambda: closes.append(True))
                return object()
            connections.append(context.connections.get("hue", context.row.endpoint, create))
            adapter = ObservedAdapter(context.row.public.adapter, context.clock)
            adapter.set_on_foreign = callbacks.append
            adapter.tick = lambda *, context: DispatchResult("accepted")
            return adapter
        with self.optional("hue", builder):
            runtime = self.runtime()
        self.assertEqual(len(contexts), 2)
        self.assertIs(connections[0], connections[1])
        p = runtime.api.playbacks["area"]
        p.update(running=True, playing="scene", started_at=self.clock().wall)
        callbacks[0]()
        runtime.process_events()
        self.assertFalse(p["running"])
        self.assertEqual(p["last_end"]["reason"], "foreign")
        runtime.close()
        self.assertEqual(closes, [True])

    def test_ordered_routes_select_explicitly_without_implicit_fallback(self):
        row = light("sky", "lametric-sky", index=2)
        direct = dict(route="direct", endpoint=row.pop("endpoint"))
        ha = dict(route="ha", endpoint=dict(address="127.0.0.1", port=18123),
                  ha=dict(entities=["light.reference"], reviewed=True, profile="nanoleaf", user="reference_user"))
        row["routes"] = [direct, ha]
        self.files.value["lights"][1] = row
        seen = []
        def build(context):
            seen.append(context.row)
            adapter = v3.InertAdapter(context.row.public.adapter, clock=self.clock, word="needs-secret")
            adapter.set_on_foreign = lambda callback: None
            adapter.tick = lambda *, context: DispatchResult("accepted")
            return adapter
        with self.optional("lametric_sky", build), patch.object(v3.AdapterFactory, "ha", side_effect=AssertionError("silent fallback")):
            runtime = self.runtime()
        self.assertEqual(runtime.registry.get("sky").adapter.truth().state, "needs-secret")
        self.assertEqual([r.route for r in seen[0].routes], ["direct", "ha"])
        self.assertEqual(seen[0].endpoint.port, direct["endpoint"]["port"])
        runtime.close()
        row["route"] = "ha"
        selected = self.files.config().lights[1]
        self.assertEqual(selected.endpoint.port, 18123)
        self.assertEqual(selected.public.adapter.mode, "home-assistant")
        self.assertTrue(selected.ha_binding.bound)
        for routes in ([ha, direct], [direct, direct], [], [ha]):
            row.update(route="direct", routes=routes)
            with self.assertRaises(v3.ConfigurationError):
                self.files.config()

    def test_unreviewed_or_unknown_ha_only_blocks_that_route(self):
        row = light("remote", "wled", route="ha", index=2)
        row["ha"] = dict(entities=["light.reference"], reviewed=True, profile="wled", user="reference_user")
        self.files.value["lights"][1] = row
        for change in (dict(reviewed=False), dict(profile="unknown")):
            row["ha"].update(reviewed=True, profile="wled")
            row["ha"].update(change)
            runtime = self.runtime()
            truth = runtime.registry.get("remote").adapter.truth()
            self.assertEqual((truth.state, truth.connection["blocked"], truth.paired), ("offline", "ha-unbound", False))
            self.assertFalse((self.files.state / "lights").exists())
            runtime.close()

    def test_ha_entities_profile_and_user_are_recovery_identity(self):
        authority = self.files.root / "authority"
        authority.write_bytes(b"synthetic-private-material")
        authority.chmod(0o600)
        row = light("remote", "wled", route="ha", index=2)
        row.update(credential_file=str(authority), ha=dict(entities=["light.reference"], reviewed=True,
                                                        profile="wled", user="reference_user"))
        self.files.value["lights"][1] = row
        runtime = self.runtime()
        runtime.close()
        original = deepcopy(row["ha"])
        for change in (dict(entities=["light.other"]), dict(profile="nanoleaf"), dict(user="other_user")):
            row["ha"] = dict(original, **change)
            runtime = self.runtime()
            self.assertEqual(runtime.registry.get("remote").adapter.truth().state, "unsupported")
            runtime.close()

    def test_activation_refuses_missing_direct_pendant_driver(self):
        self.files.value["lights"][0]["listed_only"] = False
        self.files.write()
        with self.assertRaises(v3.ConfigurationError):
            v3.from_environment(producer=farbspiel, environ=self.files.environ)
        self.assertFalse((self.files.state / "lights").exists())

    def test_pendant_private_options_validate_before_any_state_write(self):
        recovery = self.files.root / "pendant-recovery"
        recovery.write_bytes(b"null")
        recovery.chmod(0o600)
        profile = dict(version="z2m-direct-v1", broker_queue=0, admission_queue=0, attempts=1,
                       attempt_timeout=1, retry_backoff=0, deferred=0, device_allowance=5,
                       get_device_reads=True, colour_preserves_power=True, report_delay=1,
                       hue_tolerance=1, saturation_tolerance=1, brightness_tolerance=1, mired_tolerance=1)
        options = dict(pendant_topics=["example/upper", "example/lower"],
                       pendant_recovery_file=str(recovery), pendant_recovery_profile=profile)
        self.files.value["lights"][0]["options"] = options
        self.files.config()
        changes = [dict(pendant_topics=["example/upper", "example/upper/set"]),
                   dict(pendant_topics=["example/+", "example/lower"]),
                   dict(pendant_recovery_file="relative"), dict(pendant_recovery_profile=dict(profile, attempts=True)),
                   dict(pendant_recovery_profile=dict(profile, cache_state=True)),
                   dict(pendant_recovery_profile=dict(profile, token="inline"))]
        for change in changes:
            self.files.value["lights"][0]["options"] = dict(options, **change)
            with self.assertRaises(v3.ConfigurationError):
                self.files.config()
            self.assertEqual(list(self.files.state.iterdir()), [])
        self.files.value["lights"][0]["options"] = {}
        self.files.value["lights"][1]["options"] = options
        with self.assertRaises(v3.ConfigurationError):
            self.files.config()

    def test_pendant_native_step_snapshot_still_and_actual_tick_result(self):
        self.files.value["lights"][0]["listed_only"] = False
        calls, ticks = [], []
        class Pendant(ObservedAdapter):
            def set_on_foreign(self, callback):
                self.callback = callback
            def set_on_foreign_summary(self, callback):
                self.summary_callback = callback
            def acknowledge_foreign_detection(self, sequence):
                pass
            def capabilities(self, *, at=None):
                return Capabilities(True, True, False, False, "none", None)
            def tick(self, *, context):
                ticks.append(context)
                return DispatchResult("not-sent", error="deadline-exceeded")
            def apply_step(self, settings, phase, *, programs, context):
                calls.append((settings, phase, programs, context))
                self.sent = dict(up=dict(ct=370), down=dict(ct=370), **{k: v for k, v in vars(settings).items()})
                return DispatchResult("accepted")
            def pendant_snapshot(self):
                return dict(mqtt="connected", lamps=dict(up="on", down="on"), sent=getattr(self, "sent", None))
            def correct_bare_on(self, lamp, *, context):
                return DispatchResult("not-sent", error="unsupported")
        def builder(context):
            return Pendant(context.row.public.adapter, context.clock)
        with self.optional("pendant", builder):
            runtime = self.runtime()
        adapter = runtime.registry.get("pendant").adapter
        adapter.runtime = runtime
        runtime.api.begin("pendant", self.clock())
        intent = deepcopy(runtime.api.intents["pendant"])
        runtime.scheduler.work("pendant")
        self.assertEqual(runtime.scheduler.errors, 0)
        self.assertEqual(len(calls), 1)
        self.assertEqual(ticks[0].deadline, 3)
        self.assertNotIn(("pendant", "tick"), runtime.scheduler.due, "must retain the actual refused result")
        settings, phase, programs, context = calls[0]
        self.assertEqual(programs[settings.program], intent["recipe"])
        self.assertGreater(context.deadline, self.clock().mono)
        self.assertLessEqual(context.deadline, 3)
        self.assertEqual(runtime.next_frame["pendant"], max(1, farbspiel.step_delay(vars(settings), phase, programs)))
        status = runtime.api.status()["lights"][0]["playback"]
        self.assertEqual(status["lamps"], dict(up="on", down="on"))
        self.assertEqual(status["now"]["sent"], adapter.sent)
        still = next(p["id"] for p in runtime.api.library.view()["programs"] if p["kind"] == "still")
        runtime.api.begin("pendant", self.clock(), scene=still)
        runtime.paint("pendant")
        self.assertEqual(runtime.next_frame["pendant"], float("inf"))
        before = len(calls)
        runtime.paint("pendant")
        self.assertEqual(len(calls), before)
        for _ in range(8):
            self.clock.advance(1)
            runtime.scheduler.work("pendant")
        self.assertIn("health", [c[0] for c in adapter.calls])
        self.assertIn("current", [c[0] for c in adapter.calls])


if __name__ == "__main__":
    unittest.main()
