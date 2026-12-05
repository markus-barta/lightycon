"""Deterministic writer/deadline/rebase races; no devices or real I/O clients."""

from copy import deepcopy
import threading
import unittest
from unittest import mock

from service.adapters.base import AdapterError, Moment
from service import library_v3 as lib
import test_library_v3 as fixture


class Host:
    def __init__(self, directory):
        self.lock = threading.RLock()
        self.runtime, self.applied = {}, []
        self.library = lib.Library(lib.SnapshotStore(directory), fixture.factory,
            configs=fixture.configs(), lock=self.lock, capture=self.capture,
            apply=self.apply, clock=lambda: fixture.WALL)
        for lid, value in self.library.runtime().items():
            self.runtime[lid] = dict(settings=value["settings"], last_end=value["last_end"], running=False, sent=None)

    def capture(self):
        return deepcopy(self.runtime)

    def apply(self, effects):
        self.applied.append(deepcopy(effects))
        for lid, effect in effects.items():
            self.runtime[lid].update(settings=deepcopy(effect["settings"]), last_end=deepcopy(effect["last_end"]))
            if effect["stop"]:
                self.runtime[lid]["running"] = False
            if effect["clear_sent"]:
                self.runtime[lid]["sent"] = None


class ConcurrencyTests(fixture.Base):
    def setUp(self):
        super().setUp()
        self.host = Host(self.directory)
        self.library, self.store = self.host.library, self.host.library.store

    def start(self, callback):
        result, done = [], threading.Event()
        def run():
            try:
                result.append(callback())
            except AdapterError as error:
                result.append((error.status, error.body()))
            except BaseException as error:
                result.append(error)
            finally:
                done.set()
        thread = threading.Thread(target=run)
        thread.start()
        self.addCleanup(lambda: thread.join(3))
        return result, done, thread

    def hold(self, selected):
        entered, release = threading.Event(), threading.Event()
        used = []
        def hook(stage):
            if stage == selected and not used:
                used.append(True)
                entered.set()
                if not release.wait(3):
                    raise RuntimeError("test barrier expired")
        self.store.checkpoint = hook
        self.addCleanup(release.set)
        return entered, release

    def hide(self, sid="rainbow"):
        candidate = self.library.view()
        entry = next(p for p in candidate["programs"] if p["id"] == sid)
        candidate["programs"].remove(entry)
        candidate["hidden_programs"].append(entry)
        candidate["hidden_programs"].sort(key=lambda p: self.library.factory_ids.index(p["id"]))
        return candidate

    def test_pending_reads_old_committed_data_and_ack_waits_for_directory_fsync(self):
        entered, release = self.hold("before-directory-fsync")
        candidate = self.library.view()
        candidate["light_states"]["pendant"]["chosen"] = "5"
        result, done, thread = self.start(lambda: fixture.commit(self.library, candidate))
        self.assertTrue(entered.wait(3))
        self.assertFalse(done.is_set())
        visible = self.library.view()
        self.assertTrue(visible["library_pending"])
        self.assertEqual(visible["library_revision"], 0)
        self.assertEqual(visible["light_states"]["pendant"]["chosen"], "4")
        self.assertEqual(self.host.applied, [])
        self.assertEqual(self.library.save_background(blocking=False), (False, None))
        self.assertFalse(self.library.repair(blocking=False))
        release.set()
        thread.join(3)
        self.assertEqual(result, [None])
        self.assertFalse(self.library.pending)
        self.assertEqual(self.disk()["chosen"], "5")
        self.assertEqual(self.library.view()["library_revision"], 1)

    def test_rebase_preserves_independent_settings_and_timer_end_without_reviving(self):
        self.host.runtime["pendant"].update(running=True, sent={"program": "rainbow"})
        entered, release = self.hold("after-file-fsync")
        candidate = self.hide()
        result, done, thread = self.start(lambda: fixture.commit(self.library, candidate))
        self.assertTrue(entered.wait(3))
        with self.host.lock:
            self.host.runtime["pendant"]["settings"].update(brightness=27, round=96)
            self.host.runtime["pendant"].update(running=False,
                last_end=dict(at=fixture.WALL + 1, reason="timer", look="off"))
        release.set()
        thread.join(3)
        self.assertEqual(result, [None])
        self.assertFalse(self.host.runtime["pendant"]["running"])
        self.assertEqual(self.disk()["settings"]["brightness"], 27)
        self.assertEqual(self.disk()["settings"]["round"], 96)
        self.assertEqual(self.disk()["last_end"]["reason"], "timer")
        self.assertNotEqual(self.disk()["settings"]["program"], "rainbow")
        self.assertIsNone(self.host.runtime["pendant"]["sent"])

    def test_new_independent_selection_is_not_rewound_by_selection_repair(self):
        entered, release = self.hold("after-replace")
        result, done, thread = self.start(lambda: fixture.commit(self.library, self.hide()))
        self.assertTrue(entered.wait(3))
        other = next(p["id"] for p in self.library.view()["programs"] if p["id"] != "rainbow")
        with self.host.lock:
            self.host.runtime["pendant"]["settings"]["program"] = other
        release.set()
        thread.join(3)
        self.assertEqual(result, [None])
        self.assertEqual(self.disk()["settings"]["program"], other)
        self.assertFalse(self.host.applied[-1]["pendant"]["stop"])

    def test_runtime_only_change_recomputes_effects_without_extra_snapshot(self):
        self.host.runtime["pendant"].update(running=True, sent={"program": "rainbow"})
        entered, release = self.hold("after-directory-fsync")
        result, done, thread = self.start(lambda: fixture.commit(self.library, self.hide()))
        self.assertTrue(entered.wait(3))
        with self.host.lock:
            self.host.runtime["pendant"].update(running=False, sent=None)
        release.set()
        thread.join(3)
        self.assertEqual(result, [None])
        self.assertFalse(self.host.runtime["pendant"]["running"])
        self.assertIsNone(self.disk()["last_end"])

    def test_continuous_rebase_is_bounded_and_repair_never_retries_mutation(self):
        writes = []
        def mutate(stage):
            if stage == "after-directory-fsync":
                writes.append(True)
                with self.host.lock:
                    self.host.runtime["pendant"]["settings"]["brightness"] += 1
        self.store.checkpoint = mutate
        self.error("persistence-failed", lambda: fixture.commit(self.library, self.hide()))
        fixture.settle(self.library)
        self.assertEqual(len(writes), lib.MAX_REBASE_WRITES + 1)  # candidate cap + committed repair
        self.assertEqual(self.library.view()["library_revision"], 0)
        self.assertEqual(self.disk()["library_revision"], 0)
        self.assertIn("rainbow", {p["id"] for p in self.library.view()["programs"]})
        self.assertEqual(self.host.applied, [])
        self.store.checkpoint = lambda _: None
        success, saved = self.library.save_background()
        self.assertTrue(success)
        self.assertEqual(saved, self.host.capture())
        self.assertEqual(self.disk()["settings"]["brightness"], 84)

    def test_each_storage_exception_rolls_back_memory_and_all_coupled_effects(self):
        for point in ("before-file-fsync", "after-file-fsync", "before-replace", "after-replace",
                      "before-directory-fsync", "after-directory-fsync"):
            with self.subTest(point=point):
                failed = []
                def fail(stage):
                    if stage == point and not failed:
                        failed.append(True)
                        raise OSError()
                self.store.checkpoint = fail
                before, runtime = self.library.view(), self.host.capture()
                self.error("persistence-failed", lambda: fixture.commit(self.library, self.hide()))
                fixture.settle(self.library)
                self.assertEqual(self.library.view(), before)
                self.assertEqual(self.host.capture(), runtime)
                self.assertEqual(self.host.applied, [])
                if (self.directory / "settings.json").exists():
                    self.assertEqual(self.disk()["library_revision"], 0)

    def test_failed_repair_blocks_library_but_settings_and_end_can_progress(self):
        def fail(stage):
            if stage == "before-replace":
                return
            if stage == "after-replace":
                raise OSError()
        self.store.checkpoint = fail
        self.error("persistence-failed", lambda: fixture.commit(self.library, self.hide()))
        fixture.settle(self.library)
        self.assertTrue(self.library.repair_pending)
        self.assertFalse(self.library.pending)
        self.error("persistence-failed", lambda: fixture.commit(self.library))
        with self.host.lock:
            self.host.runtime["pendant"]["settings"]["brightness"] = 19
            self.host.runtime["pendant"]["last_end"] = dict(at=fixture.WALL, reason="foreign", look="none")
        self.store.checkpoint = lambda _: None
        self.assertTrue(self.library.repair(blocking=False))
        self.assertFalse(self.library.repair_pending)
        self.assertEqual(self.disk()["library_revision"], 0)
        self.assertEqual(self.disk()["settings"]["brightness"], 19)
        self.assertEqual(self.disk()["last_end"]["reason"], "foreign")

    def test_deadline_while_native_io_blocked_fences_late_writer_and_repair(self):
        for point in ("after-file-fsync", "after-replace", "after-directory-fsync"):
            with self.subTest(point=point):
                entered, release = self.hold(point)
                before = self.library.view()
                result, done, thread = self.start(lambda: fixture.commit(self.library, self.hide(), seconds=.1))
                self.assertTrue(entered.wait(3))
                self.assertTrue(done.wait(3))  # HTTP owner is free while the writer remains blocked
                self.assertEqual(result, [(500, {"error": "persistence-failed"})])
                self.assertFalse(self.library.pending)
                self.assertEqual(self.library.view(), before)
                self.assertEqual(self.host.applied, [])
                release.set()
                fixture.settle(self.library)
                thread.join(3)
                self.assertEqual(self.library.view(), before)
                if (self.directory / "settings.json").exists():
                    self.assertEqual(self.disk()["library_revision"], 0)

    def test_background_saver_captures_after_writer_and_preserves_new_library(self):
        entered, release = self.hold("after-file-fsync")
        result, done, thread = self.start(lambda: fixture.commit(self.library, self.hide()))
        self.assertTrue(entered.wait(3))
        # A queued background save cannot carry a pre-transaction library image.
        background, background_done, saver = self.start(lambda: self.library.save_background())
        with self.host.lock:
            self.host.runtime["pendant"]["settings"]["brightness"] = 42
        release.set()
        thread.join(3)
        saver.join(3)
        self.assertEqual(result, [None])
        self.assertTrue(background[0][0])
        self.assertEqual(self.disk()["library_revision"], 1)
        self.assertIn("rainbow", self.disk()["hidden_builtins"])
        self.assertEqual(self.disk()["settings"]["brightness"], 42)

    def test_background_capture_stays_dirty_if_new_settings_arrive(self):
        entered, release = self.hold("after-file-fsync")
        result, done, thread = self.start(lambda: self.library.save_background())
        self.assertTrue(entered.wait(3))
        with self.host.lock:
            self.host.runtime["pendant"]["settings"]["brightness"] = 15
        release.set()
        thread.join(3)
        success, captured = result[0]
        self.assertTrue(success)
        self.assertNotEqual(captured, self.host.capture())
        self.assertEqual(self.disk()["settings"]["brightness"], 80)
        self.assertEqual(self.host.runtime["pendant"]["settings"]["brightness"], 15)

    def test_concurrent_same_expect_commits_exactly_once(self):
        entered, release = self.hold("after-file-fsync")
        candidate = self.library.view()
        one, done_one, thread_one = self.start(lambda: fixture.commit(self.library, candidate, expect=0))
        self.assertTrue(entered.wait(3))
        two, done_two, thread_two = self.start(lambda: fixture.commit(self.library, candidate, expect=0))
        release.set()
        thread_one.join(3)
        thread_two.join(3)
        self.assertEqual(one, [None])
        self.assertEqual(two, [(409, {"error": "stale"})])
        self.assertEqual(self.disk()["library_revision"], 1)

    def test_projected_oversize_is_refused_before_any_staging(self):
        self.library.project = lambda *_: {"large": "x" * 131072}
        self.error("size-limit", lambda: fixture.commit(self.library))
        self.assertEqual(list(self.directory.iterdir()), [])
        self.assertFalse(self.library.pending)

    def test_callback_failure_after_publication_is_internal_unknown(self):
        def apply(_):
            raise RuntimeError()
        self.library.apply = apply
        self.error("internal", lambda: fixture.commit(self.library))
        fixture.settle(self.library)
        self.assertEqual(self.library.view()["library_revision"], 1)
        self.assertEqual(self.disk()["library_revision"], 1)

    def test_late_projection_failure_returns_persistence_failed_and_repairs(self):
        def grow(stage):
            if stage == "after-directory-fsync":
                self.library.project = lambda *_: {"large": "x" * 131072}
        self.store.checkpoint = grow
        self.error("persistence-failed", lambda: fixture.commit(self.library, self.hide()))
        fixture.settle(self.library)
        self.assertEqual(self.library.view()["library_revision"], 0)
        self.assertEqual(self.host.applied, [])
        self.assertTrue(self.library.repair_pending)
        self.library.project = None
        self.store.checkpoint = lambda _: None
        self.assertTrue(self.library.repair())
        self.assertEqual(self.disk()["library_revision"], 0)

    def test_deadline_after_write_before_publish_never_applies_a_refused_candidate(self):
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        write = self.store.write
        late_projects = []
        def project(view, _):
            if entered.is_set() and view["library_revision"] == 1:
                late_projects.append(True)
            return {}
        self.library.project = project
        def delayed(*args, **kwargs):
            write(*args, **kwargs)
            if not entered.is_set():
                entered.set()
                self.assertTrue(release.wait(3))
        self.store.write = delayed
        before = self.library.view()
        result, done, thread = self.start(lambda: fixture.commit(self.library, self.hide(), seconds=.1))
        self.assertTrue(entered.wait(2))
        self.assertTrue(done.wait(2))
        self.assertEqual(result, [(500, {"error": "persistence-failed"})])
        release.set()
        fixture.settle(self.library)
        thread.join(3)
        self.assertEqual(self.library.view(), before)
        self.assertEqual(self.host.applied, [])
        self.assertEqual(late_projects, [])
        self.assertEqual(self.disk()["library_revision"], 0)

    def test_deadline_during_final_projection_is_checked_before_publication(self):
        # Expire only after the durable write, inside final controller projection.
        now = [0.]
        def clock():
            return Moment(fixture.WALL, now[0])
        wrote = []
        write = self.store.write
        def durable(*args, **kwargs):
            write(*args, **kwargs)
            wrote.append(True)
        def project(*_):
            if wrote:
                now[0] = 2.
            return {}
        self.store.write, self.library.project = durable, project
        self.error("persistence-failed", lambda: self.library.commit(self.hide(), expect=0,
            deadline=1., clock=clock))
        fixture.settle(self.library)
        self.assertEqual(self.host.applied, [])
        self.assertEqual(self.library.view()["library_revision"], 0)
        self.assertEqual(self.disk()["library_revision"], 0)

    def late_worker(self):
        entered, release, finished = threading.Event(), threading.Event(), threading.Event()
        self.addCleanup(release.set)
        actual = self.store.writer
        class Writer:
            late = None
            def acquire(inner, *args, **kwargs):
                if inner.late is None:
                    inner.late = threading.current_thread()
                    entered.set()
                    if not release.wait(3):
                        raise RuntimeError("test barrier expired")
                    return False  # preempted immediately after acquisition timed out
                return actual.acquire(*args, **kwargs)
            def release(inner):
                actual.release()
        writer = Writer()
        self.store.writer = writer
        worker = self.library._commit_worker
        def tracked(*args, **kwargs):
            try:
                return worker(*args, **kwargs)
            finally:
                if threading.current_thread() is writer.late:
                    finished.set()
        self.library._commit_worker = tracked
        result, done, thread = self.start(lambda: fixture.commit(self.library, seconds=.1))
        self.assertTrue(entered.wait(2))
        self.assertTrue(done.wait(2))
        self.assertEqual(result, [(500, {"error": "persistence-failed"})])
        self.assertTrue(self.library.repair_pending)
        self.assertTrue(self.library.save_background()[0])
        self.assertFalse(self.library.repair_pending)
        return release, finished

    def test_late_timed_out_worker_cannot_clear_newer_pending(self):
        late_release, late_finished = self.late_worker()
        entered, release = self.hold("after-file-fsync")
        result, done, thread = self.start(lambda: fixture.commit(self.library))
        self.assertTrue(entered.wait(2))
        self.assertTrue(self.library.pending)
        late_release.set()
        self.assertTrue(late_finished.wait(2))
        self.assertTrue(self.library.pending)
        self.assertFalse(done.is_set())
        release.set()
        thread.join(3)
        self.assertEqual(result, [None])

    def test_late_timed_out_worker_cannot_clear_newer_repair_barrier(self):
        late_release, late_finished = self.late_worker()
        def fail(stage):
            if stage == "after-replace":
                raise OSError()
        self.store.checkpoint = fail
        self.error("persistence-failed", lambda: fixture.commit(self.library, self.hide()))
        fixture.settle(self.library)
        self.assertTrue(self.library.repair_pending)
        late_release.set()
        self.assertTrue(late_finished.wait(2))
        self.assertTrue(self.library.repair_pending)
        self.error("persistence-failed", lambda: fixture.commit(self.library))

    def test_worker_clock_exception_sets_done_without_waiting_out_deadline(self):
        owner = threading.current_thread()
        def clock():
            if threading.current_thread() is not owner:
                raise ValueError("synthetic clock failure")
            return fixture.WALL
        self.library.clock = clock
        # Assert signaling directly; do not rely on thread scheduling speed.
        fence = lib._Fence(fixture.clock().mono + 1, fixture.clock)
        staged = self.library._from_view(self.library.view())
        fence.done = mock.Mock()
        result, done, thread = self.start(lambda: self.library._commit_worker(staged, None, fence))
        self.assertTrue(done.wait(2))
        thread.join(3)
        self.assertEqual(result, [None])
        fence.done.set.assert_called_once_with()
        self.assertEqual(fence.error, "persistence-failed")
        self.assertFalse(self.library.repair_pending)


if __name__ == "__main__":
    unittest.main()
