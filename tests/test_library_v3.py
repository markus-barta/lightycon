"""Storage-v3 schema, real migration, hostile files and process-crash evidence."""

from copy import deepcopy
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from service import library as v2
from service import library_v3 as lib
from service.adapters.base import AdapterConfig, AdapterError, Moment
import test_library as inherited


WALL = 1800000000.


def factory(at):
    result = inherited.factory(at)
    for entry in result:
        entry.pop("targets")
    return result


def clock():
    return Moment(WALL, time.monotonic())


def configs():
    return tuple(AdapterConfig(lid, adapter, mode, listed_only=listed, house_enabled=True)
        for lid, adapter, mode, listed in (("pendant", "pendant", "direct", False),
            ("area", "hue", "direct", False), ("sky", "lametric-sky", "home-assistant", False),
            ("panels-listed", "nanoleaf", "direct", True)))


def commit(library, candidate=None, *, expect=None, seconds=2):
    library.commit(candidate or library.view(), expect=expect,
                   deadline=clock().mono + seconds, clock=clock)


def settle(library):
    # A failed request may return before its independent committed repair ends.
    if not library.store.writer.acquire(timeout=3):
        raise AssertionError("writer did not finish")
    library.store.writer.release()


class Base(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name)
        self.logs = []
        self.store = lib.SnapshotStore(self.directory)
        self.library = self.open(self.store)

    def open(self, store=None, **options):
        return lib.Library(store or lib.SnapshotStore(self.directory), factory,
                           configs=configs(), clock=lambda: WALL, log=self.logs.append, **options)

    def disk(self):
        return json.loads((self.directory / "settings.json").read_bytes())

    def write(self, value):
        path = self.directory / "settings.json"
        path.write_bytes(value if isinstance(value, bytes) else json.dumps(value).encode())
        path.chmod(0o600)

    def error(self, word, callback):
        with self.assertRaises(AdapterError) as caught:
            callback()
        self.assertEqual((caught.exception.status, caught.exception.body()),
                         (AdapterError(word).status, {"error": word}))


class StorageTests(Base):
    def test_exact_snapshot_runtime_only_pending_and_all_preferences(self):
        self.assertEqual(list(self.directory.iterdir()), [])
        candidate = self.library.view()
        candidate["light_states"]["pendant"]["chosen"] = "6"
        candidate["light_states"]["area"].update(chosen="2", mode="home-assistant", fallback=True)
        candidate["scene_targets"]["rainbow"]["area"] = {"source": "effect", "effect": "wled:1"}
        next(p for p in candidate["programs"] if p["id"] == "rainbow")["edited"] = True
        commit(self.library, candidate, expect=0)
        disk = self.disk()
        self.assertEqual(disk.keys(), lib.STORAGE_KEYS)
        self.assertEqual(disk["light_states"]["pendant"].keys(), lib.CONNECTION_KEYS)
        self.assertEqual(disk["light_states"]["area"].keys(), lib.LIGHT_KEYS)
        self.assertEqual(disk["chosen"], "6")
        self.assertEqual(disk["storage_version"], 3)
        self.assertNotIn("library_pending", disk)
        self.assertEqual(stat.S_IMODE((self.directory / "settings.json").stat().st_mode), 0o600)
        restarted = self.open()
        self.assertEqual(restarted.view(), self.library.view())
        self.assertEqual(restarted.runtime()["area"]["chosen"], "2")
        self.assertFalse(restarted.view()["library_pending"])

    def test_global_revision_noops_expect_and_exhaustion(self):
        for expected in range(3):
            commit(self.library, expect=expected)
            self.assertEqual(self.disk()["library_revision"], expected + 1)
        before = self.disk()
        self.error("stale", lambda: commit(self.library, expect=0))
        self.assertEqual(self.disk(), before)
        old = self.library.view()
        commit(self.library)
        self.error("stale", lambda: commit(self.library, old))
        self.library.state["library_revision"] = lib.MAX_REVISION
        self.error("bad-request", lambda: commit(self.library))
        self.assertEqual(self.disk()["library_revision"], 4)
        for bad in (True, 1., -1, "1", lib.MAX_REVISION + 1):
            self.error("bad-request", lambda: commit(self.library, expect=bad))

    def test_defaults_sky_direct_configured_modes_false_fallback_listed_mask(self):
        runtime = self.library.runtime()
        self.assertEqual(runtime["sky"]["mode"], "direct")
        self.assertTrue(all(not p["fallback"] for p in runtime.values()))
        self.assertFalse(runtime["panels-listed"]["house_enabled"])
        self.assertEqual(runtime["area"]["settings"], dict(v2.DEFAULT_SETTINGS, light="area"))
        self.assertNotIn("running", runtime["area"])
        commit(self.library)
        disk = self.disk()
        disk["light_states"]["archived"] = deepcopy(disk["light_states"]["area"])
        disk["light_states"]["archived"]["settings"]["light"] = "archived"
        self.write(disk)
        restarted = self.open()
        self.assertFalse(restarted.invalid)
        self.assertIn("archived", restarted.state["light_states"])
        self.assertNotIn("archived", restarted.runtime())

    def test_corrupt_complete_candidates_are_whole_refusals_and_preserve_evidence(self):
        commit(self.library)
        original = self.disk()
        changes = [lambda s: s.update(storage_version=True), lambda s: s.update(storage_version=4),
            lambda s: s.update(library_revision=True), lambda s: s.update(library_revision=-1),
            lambda s: s.update(library_revision=lib.MAX_REVISION + 1),
            lambda s: s.update(library_pending=False), lambda s: s.pop("chosen"),
            lambda s: s["light_states"]["area"].update(running=True),
            lambda s: s["light_states"]["pendant"].update(settings=s["settings"]),
            lambda s: s["settings"].update(program="missing"),
            lambda s: s["scene_targets"]["rainbow"].pop("pendant"),
            lambda s: s["scene_targets"]["rainbow"].update(area={"source": "effect", "effect": "wled:01"}),
            lambda s: s["layout_overlays"].update(area={"base_geometry": "a" * 64, "points": [{"point": "channel:0", "x": 1.1, "y": 0}]}),
            lambda s: s["layout_overlays"].update(sky={"base_geometry": "a" * 64, "points": []}),
            lambda s: s.update(hidden_builtins=["unknown"])]
        for change in changes:
            with self.subTest(change=changes.index(change)):
                value = deepcopy(original)
                change(value)
                self.write(value)
                raw = (self.directory / "settings.json").read_bytes()
                loaded = self.open()
                self.assertTrue(loaded.invalid)
                self.assertEqual(loaded.view()["library_revision"], 0)
                self.error("persistence-failed", lambda: commit(loaded))
                self.assertEqual(loaded.save_background(), (False, None))
                self.assertEqual((self.directory / "settings.json").read_bytes(), raw)
        self.assertEqual(set(self.logs), {lib.INVALID_STATE})

    def test_duplicate_keys_unicode_nonfinite_oversize_and_invalid_json(self):
        for raw in (b'{"storage_version":3,"storage_version":3}', b'[]', b'null', b'\xff',
                    b'{"storage_version":NaN}', b'{"settings":"\\ud800"}', b'{' + b' ' * lib.MAX_BYTES):
            with self.subTest(length=len(raw)):
                self.write(raw)
                loaded = self.open()
                self.assertTrue(loaded.invalid)
                self.error("persistence-failed", lambda: commit(loaded))
                self.assertEqual((self.directory / "settings.json").read_bytes(), raw)

    def test_read_and_write_two_mib_bound(self):
        data = {"padding": "x" * (lib.MAX_BYTES - len(b'{"padding":""}'))}
        self.store.write(data)
        self.assertEqual((self.directory / "settings.json").stat().st_size, lib.MAX_BYTES)
        self.assertEqual(self.store.read()[0], data)
        data["padding"] += "x"
        with self.assertRaises(lib.SnapshotFailure):
            self.store.write(data)
        self.assertEqual((self.directory / "settings.json").stat().st_size, lib.MAX_BYTES)

    def test_symlink_fifo_directory_public_file_and_foreign_owner_refuse(self):
        path = self.directory / "settings.json"
        outside = self.directory / "original"
        outside.write_bytes(b"evidence")
        outside.chmod(0o600)
        path.symlink_to(outside)
        self.assertTrue(self.open().invalid)
        self.error("persistence-failed", lambda: commit(self.library))
        settle(self.library)
        self.assertEqual(outside.read_bytes(), b"evidence")
        path.unlink()
        os.mkfifo(path, 0o600)
        self.assertTrue(self.open().invalid)
        path.unlink()
        path.mkdir()
        self.assertTrue(self.open().invalid)
        path.rmdir()
        self.write(self.library.state)
        path.chmod(0o644)
        self.assertTrue(self.open().invalid)
        path.chmod(0o600)
        actual = os.fstat
        def foreign(fd):
            info = actual(fd)
            values = list(info)
            values[4] = os.geteuid() + 1
            return os.stat_result(values)
        with mock.patch.object(lib.os, "fstat", side_effect=foreign):
            self.assertTrue(self.open().invalid)

    def test_background_failure_preserves_accepted_memory_and_no_revision(self):
        commit(self.library)
        before = self.library.view()
        def fail(_):
            raise OSError()
        self.store.checkpoint = fail
        self.assertEqual(self.library.save_background(), (False, None))
        self.assertEqual(self.library.view(), before)
        self.store.checkpoint = lambda _: None
        self.assertTrue(self.library.save_background()[0])
        self.assertEqual(self.disk()["library_revision"], 1)

    def test_actual_syscall_failures_and_file_replace_directory_order(self):
        events = []
        actual_sync, actual_replace = os.fsync, os.replace
        def sync(fd):
            events.append("directory-fsync" if stat.S_ISDIR(os.fstat(fd).st_mode) else "file-fsync")
            actual_sync(fd)
        def replace(*args, **kwargs):
            events.append("replace")
            actual_replace(*args, **kwargs)
        with mock.patch.object(lib.os, "fsync", side_effect=sync), mock.patch.object(lib.os, "replace", side_effect=replace):
            commit(self.library)
            settle(self.library)
        self.assertEqual(events, ["file-fsync", "replace", "directory-fsync"])
        for selected in ("file-fsync", "replace", "directory-fsync"):
            with self.subTest(selected=selected):
                failed = []
                def maybe_fail(name):
                    if name == selected and not failed:
                        failed.append(True)
                        raise OSError()
                def fault_sync(fd):
                    maybe_fail("directory-fsync" if stat.S_ISDIR(os.fstat(fd).st_mode) else "file-fsync")
                    actual_sync(fd)
                def fault_replace(*args, **kwargs):
                    maybe_fail("replace")
                    actual_replace(*args, **kwargs)
                before = self.library.view()
                with mock.patch.object(lib.os, "fsync", side_effect=fault_sync), mock.patch.object(lib.os, "replace", side_effect=fault_replace):
                    self.error("persistence-failed", lambda: commit(self.library))
                    settle(self.library)
                self.assertEqual(self.library.view(), before)
                self.assertEqual(self.disk()["library_revision"], 1)

    def test_hardlinked_snapshot_and_unsafe_existing_destination_are_preserved(self):
        commit(self.library)
        snapshot = self.directory / "settings.json"
        alias = self.directory / "another-name"
        raw = snapshot.read_bytes()
        os.link(snapshot, alias)
        self.assertTrue(self.open().invalid)
        self.error("persistence-failed", lambda: commit(self.library))
        settle(self.library)
        self.assertEqual(alias.read_bytes(), raw)
        alias.unlink()
        snapshot.chmod(0o644)
        self.error("persistence-failed", lambda: commit(self.library))
        settle(self.library)
        self.assertEqual(snapshot.read_bytes(), raw)

    def test_stage_refuses_unknown_fields_and_bad_recipe_without_writes(self):
        candidate = self.library.view()
        candidate["path"] = "/unused"
        self.error("bad-request", lambda: commit(self.library, candidate))
        candidate = self.library.view()
        candidate["programs"][0]["bri"] = 0
        self.error("bad-request", lambda: commit(self.library, candidate))
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_orphans_may_be_retained_or_removed_but_never_invented_or_changed(self):
        self.library.state["scene_targets"]["rainbow"]["archived"] = {"source": "self"}
        candidate = self.library.view()
        next(p for p in candidate["programs"] if p["id"] == "rainbow")["edited"] = True
        commit(self.library, candidate)
        self.assertIn("archived", self.disk()["scene_targets"]["rainbow"])
        candidate = self.library.view()
        candidate["scene_targets"]["rainbow"]["archived"] = {"source": "effect", "effect": "wled:1"}
        self.error("bad-request", lambda: commit(self.library, candidate))
        candidate = self.library.view()
        candidate["scene_targets"]["rainbow"]["unknown"] = {"source": "self"}
        self.error("bad-request", lambda: commit(self.library, candidate))
        candidate = self.library.view()
        candidate["scene_targets"]["rainbow"].pop("archived")
        next(p for p in candidate["programs"] if p["id"] == "rainbow")["edited"] = False
        commit(self.library, candidate)
        self.assertNotIn("archived", self.disk()["scene_targets"]["rainbow"])

    def test_large_valid_historical_state_refuses_before_staging_two_mib(self):
        candidate = self.library.view()
        prefs = deepcopy(candidate["light_states"]["area"])
        for favourite in prefs["favourites"]:
            favourite["name"] = "\U0010ffff" * 32
        for i in range(1700):
            lid = "archived-" + str(i)
            candidate["light_states"][lid] = dict(deepcopy(prefs), settings=dict(prefs["settings"], light=lid))
        self.error("size-limit", lambda: commit(self.library, candidate, seconds=10))
        self.assertFalse(self.library.pending)
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_thread_start_failure_does_not_leave_pending_or_any_saved_mutation(self):
        with mock.patch.object(lib.threading.Thread, "start", side_effect=RuntimeError()):
            self.error("persistence-failed", lambda: commit(self.library))
        self.assertFalse(self.library.pending)
        self.assertEqual(self.library.view()["library_revision"], 0)
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_own_creation_limit_and_exact_target_authority(self):
        candidate = self.library.view()
        for i in range(32):
            sid = "mine-" + format(i, "016x")
            recipe = inherited.still_scene()
            candidate["programs"].append(dict(id=sid, names=dict(en=recipe["name"], de=recipe["name"]),
                group="mine", season=None, edited=False, **{k: recipe[k] for k in v2.RECIPE_KEYS}))
            candidate["scene_targets"][sid] = deepcopy(v2.TARGETS)
        commit(self.library, candidate)
        self.assertEqual(len(self.disk()["scenes"]), 32)
        self.assertTrue(all("targets" not in p for p in self.disk()["scenes"]))
        extra = deepcopy(candidate["programs"][-1])
        extra["id"] = "mine-ffffffffffffffff"
        candidate = self.library.view()
        candidate["programs"].append(extra)
        candidate["scene_targets"][extra["id"]] = deepcopy(v2.TARGETS)
        self.error("bad-request", lambda: commit(self.library, candidate))

    def test_cleanup_keeps_unexpected_symlinks_directories_and_foreign_files(self):
        owned = self.directory / (".settings-v3-" + "a" * 32)
        owned.write_bytes(b"orphan")
        owned.chmod(0o600)
        linked = self.directory / (".settings-v3-" + "b" * 32)
        linked.symlink_to(owned)
        folder = self.directory / (".settings-v3-" + "c" * 32)
        folder.mkdir()
        unexpected = self.directory / "candidate-unknown"
        unexpected.write_bytes(b"retain")
        self.open()
        self.assertFalse(owned.exists())
        self.assertTrue(linked.is_symlink())
        self.assertTrue(folder.is_dir())
        self.assertEqual(unexpected.read_bytes(), b"retain")


class MigrationTests(Base):
    def legacy(self):
        host = inherited.Host(self.directory)
        own = host.create()
        host.request("scenes/override", id="rainbow", scene=inherited.still_scene())
        host.request("scenes/hide", id="rainbow")
        host.request("chosen", chosen="6")
        host.runtime["settings"].update(program=own, brightness=33)
        host.runtime["last_end"] = dict(at=WALL, reason="timer", look="off")
        self.assertTrue(host.library.save_background()[0])
        return host

    def test_real_v2_snapshot_import_no_startup_write_revision_retained_exact_backup(self):
        host = self.legacy()
        raw = (self.directory / "settings.json").read_bytes()
        v1 = self.directory / "settings-v1.json"
        v1.write_bytes(b"retained prior backup")
        v1.chmod(0o600)
        loaded = self.open()
        self.assertFalse(loaded.invalid)
        self.assertEqual(loaded.state["library_revision"], 4)
        self.assertEqual(loaded.runtime()["pendant"]["settings"], host.runtime["settings"])
        self.assertEqual(loaded.runtime()["pendant"]["last_end"], host.runtime["last_end"])
        self.assertEqual(loaded.state["chosen"], "6")
        self.assertTrue(all("targets" not in p for p in loaded.state["scenes"]))
        self.assertEqual(loaded.state["scene_targets"].keys(), set(loaded.factory_ids) | {host.runtime["settings"]["program"]})
        self.assertEqual((self.directory / "settings.json").read_bytes(), raw)
        self.assertFalse((self.directory / "settings-v2.json").exists())
        commit(loaded, expect=4)
        self.assertEqual((self.directory / "settings-v2.json").read_bytes(), raw)
        self.assertEqual(stat.S_IMODE((self.directory / "settings-v2.json").stat().st_mode), 0o600)
        self.assertEqual(v1.read_bytes(), b"retained prior backup")
        self.assertEqual(self.disk()["storage_version"], 3)
        self.assertEqual(self.open().view(), loaded.view())

    def test_backup_no_overwrite_symlink_mismatch_and_backup_failures(self):
        self.legacy()
        raw = (self.directory / "settings.json").read_bytes()
        backup = self.directory / "settings-v2.json"
        backup.write_bytes(b"different evidence")
        backup.chmod(0o600)
        loaded = self.open()
        self.error("persistence-failed", lambda: commit(loaded))
        settle(loaded)
        self.assertEqual(backup.read_bytes(), b"different evidence")
        self.assertEqual((self.directory / "settings.json").read_bytes(), raw)
        backup.unlink()
        backup.symlink_to(self.directory / "settings.json")
        linked = self.open()
        self.error("persistence-failed", lambda: commit(linked))
        settle(linked)
        backup.unlink()
        for point in ("before-backup-link", "after-backup-link", "before-backup-directory-fsync", "after-backup-directory-fsync"):
            with self.subTest(point=point):
                if backup.exists():
                    backup.unlink()
                loaded = self.open()
                def fail(stage, selected=point):
                    if stage == selected:
                        raise OSError()
                loaded.store.checkpoint = fail
                self.error("persistence-failed", lambda: commit(loaded))
                settle(loaded)
                self.assertEqual((self.directory / "settings.json").read_bytes(), raw)
                if backup.exists():
                    self.assertEqual(backup.read_bytes(), raw)

    def test_existing_identical_backup_is_synced_and_never_replaced(self):
        self.legacy()
        raw = (self.directory / "settings.json").read_bytes()
        backup = self.directory / "settings-v2.json"
        backup.write_bytes(raw)
        backup.chmod(0o600)
        identity = backup.stat().st_ino
        commit(self.open())
        self.assertEqual(backup.stat().st_ino, identity)
        self.assertEqual(backup.read_bytes(), raw)

    def test_v2_import_retains_original_reader_size_limit(self):
        self.legacy()
        raw = (self.directory / "settings.json").read_bytes()
        oversized = raw + b" " * (v2.MAX_BYTES + 1 - len(raw))
        self.write(oversized)
        loaded = self.open()
        self.assertTrue(loaded.invalid)
        self.error("persistence-failed", lambda: commit(loaded))
        self.assertEqual((self.directory / "settings.json").read_bytes(), oversized)

    def test_v1_real_converter_preserves_v1_bytes_and_starts_revision_zero(self):
        settings = {k: v2.DEFAULT_SETTINGS[k] for k in ("program", "round", "brightness", "offset", "duration", "end")}
        settings["end"] = "warm"
        self.write(dict(settings=settings, last_end=dict(at=WALL, reason="user", look="warm")))
        raw = (self.directory / "settings.json").read_bytes()
        loaded = self.open()
        self.assertFalse(loaded.invalid)
        self.assertEqual(loaded.state["library_revision"], 0)
        self.assertEqual(loaded.state["settings"]["end"], "default")
        self.assertEqual(loaded.state["last_end"]["look"], "default")
        self.assertEqual((self.directory / "settings.json").read_bytes(), raw)
        commit(loaded)
        self.assertEqual((self.directory / "settings-v1.json").read_bytes(), raw)
        self.assertEqual(self.disk()["storage_version"], 3)


class CrashTests(Base):
    SCRIPT = '''
import os, sys
from pathlib import Path
sys.path.insert(0, str(Path.cwd() / "tests"))
import test_library_v3 as fixture
from service.library_v3 import Library, SnapshotStore
point, directory = sys.argv[1:]
def crash(stage):
    if stage == point:
        os._exit(79)
library = Library(SnapshotStore(directory, checkpoint=crash), fixture.factory,
                  configs=fixture.configs(), clock=lambda: fixture.WALL)
candidate = library.view()
candidate["light_states"]["pendant"]["chosen"] = "5"
fixture.commit(library, candidate)
os._exit(0)
'''

    def test_process_crash_at_every_durable_step_has_complete_old_or_new_image(self):
        for point in ("before-file-fsync", "after-file-fsync", "before-replace", "after-replace",
                      "before-directory-fsync", "after-directory-fsync"):
            with self.subTest(point=point):
                self.write(self.library.state)
                result = subprocess.run([sys.executable, "-B", "-c", self.SCRIPT, point, str(self.directory)],
                                        capture_output=True, timeout=10)
                self.assertEqual(result.returncode, 79, result.stderr.decode())
                loaded = self.open()
                self.assertFalse(loaded.invalid)
                new = point in ("after-replace", "before-directory-fsync", "after-directory-fsync")
                self.assertEqual(loaded.state["library_revision"], int(new))
                self.assertEqual(loaded.state["chosen"], "5" if new else "4")
                self.assertFalse(loaded.pending)
                self.assertFalse(list(self.directory.glob(".settings-v3-*")))

    def test_backup_process_crash_never_publishes_partial_or_overwrites_v2(self):
        for point in ("before-backup-link", "after-backup-link", "before-backup-directory-fsync", "after-backup-directory-fsync"):
            with self.subTest(point=point):
                self.legacy_host = inherited.Host(self.directory)
                self.assertTrue(self.legacy_host.library.save_background()[0])
                raw = (self.directory / "settings.json").read_bytes()
                backup = self.directory / "settings-v2.json"
                if backup.exists():
                    backup.unlink()
                result = subprocess.run([sys.executable, "-B", "-c", self.SCRIPT, point, str(self.directory)],
                                        capture_output=True, timeout=10)
                self.assertEqual(result.returncode, 79, result.stderr.decode())
                self.assertEqual((self.directory / "settings.json").read_bytes(), raw)
                loaded = self.open()
                self.assertFalse(loaded.invalid)
                commit(loaded)
                self.assertEqual(backup.read_bytes(), raw)


if __name__ == "__main__":
    unittest.main()
