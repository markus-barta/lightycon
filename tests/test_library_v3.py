"""Storage-v3 schema, real migration, hostile files and process-crash evidence."""

from copy import deepcopy
import hashlib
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
    def test_rebase_stop_uses_decimal_ties_for_explicit_and_clock_times(self):
        for wall, expected in ((1800704628.49265, 1800704628.4926),
                               (1800704628.49255, 1800704628.4926)):
            for explicit in (False, True):
                with self.subTest(wall=wall, explicit=explicit):
                    self.library.clock = lambda: wall
                    staged = deepcopy(self.library.state)
                    staged["hidden_builtins"].append("rainbow")
                    runtime = {lid: dict(settings=deepcopy(prefs["settings"]),
                                         last_end=None, running=True, sent=None)
                               for lid, prefs in self.library.runtime().items()
                               if lid in ("pendant", "area")}
                    state, effects = self.library._rebase(staged, runtime,
                                                         at=wall if explicit else None)
                    expected_end = dict(at=expected, reason="user", look="none")
                    self.assertEqual(state["last_end"], expected_end)
                    self.assertEqual(state["light_states"]["area"]["last_end"], expected_end)
                    for effect in effects.values():
                        self.assertTrue(effect["stop"])
                        self.assertEqual(effect["last_end"], expected_end)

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
        for bad in (True, 1., -1, "1", lib.MAX_REVISION + 1):
            self.error("bad-request", lambda: commit(self.library, expect=bad))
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

    def test_defaults_follow_configured_routes_false_fallback_listed_mask(self):
        runtime = self.library.runtime()
        self.assertEqual(runtime["sky"]["mode"], "home-assistant")
        self.assertEqual(self.library._default_light("unconfigured")["mode"], "direct")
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

    def test_valid_snapshot_at_read_bound_loads_but_one_extra_byte_is_refused(self):
        raw = lib._encoded(self.library.state)
        bounded = raw + b" " * (lib.MAX_BYTES - len(raw))
        self.write(bounded)
        self.assertFalse(self.open().invalid)
        self.write(bounded + b" ")
        self.assertTrue(self.open().invalid)
        self.assertEqual((self.directory / "settings.json").read_bytes(), bounded + b" ")

    def test_nonregular_fstat_refuses_otherwise_valid_snapshot_bytes(self):
        self.write(self.library.state)
        actual = os.fstat
        def nonregular(fd):
            values = list(actual(fd))
            values[0] = stat.S_IFIFO | 0o600
            return os.stat_result(values)
        with mock.patch.object(lib.os, "fstat", side_effect=nonregular):
            self.assertTrue(self.open().invalid)

    def test_directory_at_read_names_does_not_leak_descriptors(self):
        directory = self.store._directory()
        self.addCleanup(os.close, directory)
        actual_open, actual_close = os.open, os.close
        opened, closed = [], []
        def track_open(*args, **kwargs):
            fd = actual_open(*args, **kwargs)
            opened.append(fd)
            return fd
        def track_close(fd):
            closed.append(fd)
            return actual_close(fd)
        for name in ("settings.json", "settings-v2.json"):
            (self.directory / name).mkdir()
            with mock.patch.object(lib.os, "open", side_effect=track_open), mock.patch.object(lib.os, "close", side_effect=track_close):
                with self.assertRaises((ValueError, OSError)):
                    self.store._read_file(directory, name)
        self.assertEqual(closed, opened)

    def test_missing_state_directory_is_invalid_even_if_it_appears_later(self):
        missing = self.directory / "late-state"
        loaded = self.open(lib.SnapshotStore(missing))
        self.assertTrue(loaded.invalid)
        missing.mkdir()
        newer = deepcopy(self.library.state)
        newer["library_revision"] = 5
        lib.SnapshotStore(missing).write(newer)
        before = (missing / "settings.json").read_bytes()
        self.error("persistence-failed", lambda: commit(loaded))
        self.assertEqual(loaded.save_background(), (False, None))
        self.assertEqual((missing / "settings.json").read_bytes(), before)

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
        prefs = self.library._default_light("area")
        for favourite in prefs["favourites"]:
            favourite["name"] = "\U0010ffff" * 32
        for i in range(1700):
            lid = "archived-" + str(i)
            self.library.state["light_states"][lid] = dict(deepcopy(prefs), settings=dict(prefs["settings"], light=lid))
        candidate = self.library.view()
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

    def test_candidates_never_invent_unconfigured_state_targets_or_overlays(self):
        for configured in (configs(), ()):
            for kind in ("light_states", "scene_targets", "layout_overlays"):
                with self.subTest(configured=bool(configured), kind=kind):
                    library = lib.Library(lib.SnapshotStore(self.directory), factory,
                        configs=configured, clock=lambda: WALL)
                    candidate = library.view()
                    if kind == "light_states":
                        candidate[kind]["unknown"] = library._default_light("unknown")
                    elif kind == "scene_targets":
                        candidate[kind]["rainbow"]["unknown"] = {"source": "self"}
                        next(p for p in candidate["programs"] if p["id"] == "rainbow")["edited"] = True
                    else:
                        candidate[kind]["unknown"] = {"base_geometry": "a" * 64, "points": []}
                    self.error("bad-request", lambda: commit(library, candidate))
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_historical_state_and_overlays_can_be_retained_but_not_changed(self):
        self.library.state["light_states"]["archived"] = self.library._default_light("archived")
        self.library.state["layout_overlays"]["archived"] = {"base_geometry": "a" * 64, "points": []}
        commit(self.library)
        for kind in ("light_states", "layout_overlays"):
            candidate = self.library.view()
            if kind == "light_states":
                candidate[kind]["archived"]["chosen"] = "6"
            else:
                candidate[kind]["archived"]["base_geometry"] = "b" * 64
            self.error("bad-request", lambda: commit(self.library, candidate))

    def test_listed_only_house_preference_survives_commits_and_restarts(self):
        self.library.state["light_states"]["panels-listed"] = self.library._default_light("panels-listed")
        self.library.state["light_states"]["panels-listed"]["house_enabled"] = True
        for _ in range(2):
            self.assertFalse(self.library.runtime()["panels-listed"]["house_enabled"])
            commit(self.library)
            self.assertTrue(self.disk()["light_states"]["panels-listed"]["house_enabled"])
            self.library = self.open()


class MigrationTests(Base):
    def test_v1_1_synthetic_import_preserves_settings_and_high_precision_last_end(self):
        raw = (Path(__file__).parent / "fixtures/settings-v1_1.json").read_bytes()
        original = json.loads(raw)
        self.write(raw)
        loaded = self.open()
        self.assertFalse(loaded.invalid)
        self.assertEqual(self.logs, [])
        expected = dict(original["settings"], light="pendant", end="default",
                        transition=100, plays="pingpong", direction="forward")
        last_end = dict(original["last_end"], look="default")
        self.assertEqual(loaded.runtime()["pendant"]["settings"], expected)
        self.assertEqual(loaded.runtime()["pendant"]["last_end"], last_end)
        self.assertEqual(loaded.state["library_revision"], 0)
        self.assertEqual(list(self.directory.iterdir()), [self.directory / "settings.json"])
        self.assertEqual((self.directory / "settings.json").read_bytes(), raw)
        commit(loaded)
        self.assertEqual((self.directory / "settings-v1.json").read_bytes(), raw)
        self.assertEqual(self.disk()["last_end"], last_end)
        self.assertEqual(self.open().runtime()["pendant"]["last_end"], last_end)

    def test_invalid_import_has_a_fixed_value_free_diagnostic(self):
        self.write(b'{"synthetic-private-key":"synthetic-private-value"}')
        self.assertTrue(self.open().invalid)
        self.assertEqual(self.logs, ["lightycon: saved state invalid; using safe defaults "
                                   "stage=state field=settings.json check=import"])

    def test_inherited_timestamp_precision_does_not_relax_type_range_or_shape(self):
        raw = (Path(__file__).parent / "fixtures/settings-v1_1.json").read_bytes()
        original = json.loads(raw)
        invalid = [None, True, "1700000000", -1, lib.TIME_MAX + 1,
                   float("inf"), float("nan")]
        for at in invalid:
            with self.subTest(at=at):
                value = deepcopy(original)
                value["last_end"]["at"] = at
                self.write(value)
                loaded = self.open()
                self.assertTrue(loaded.invalid)
                self.assertEqual(loaded.store.legacy, {})
        value = deepcopy(original)
        value["last_end"]["extra"] = "synthetic"
        self.write(value)
        self.assertTrue(self.open().invalid)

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
        commit(loaded)
        settle(loaded)
        self.assertEqual(backup.read_bytes(), b"different evidence")
        self.assertEqual((self.directory / ("settings-v2." + hashlib.sha256(raw).hexdigest() + ".json")).read_bytes(), raw)
        self.write(raw)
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

    def test_migration_syscall_order_syncs_backup_before_candidate(self):
        self.legacy()
        events = []
        actual_sync, actual_link, actual_replace = os.fsync, os.link, os.replace
        def sync(fd):
            events.append("directory-fsync" if stat.S_ISDIR(os.fstat(fd).st_mode) else "file-fsync")
            return actual_sync(fd)
        def link(*args, **kwargs):
            events.append("backup-link")
            return actual_link(*args, **kwargs)
        def replace(*args, **kwargs):
            events.append("replace")
            return actual_replace(*args, **kwargs)
        with mock.patch.object(lib.os, "fsync", side_effect=sync), mock.patch.object(lib.os, "link", side_effect=link), mock.patch.object(lib.os, "replace", side_effect=replace):
            commit(self.open())
        self.assertEqual(events, ["file-fsync", "backup-link", "directory-fsync",
                                  "file-fsync", "replace", "directory-fsync"])

    def test_concurrent_backup_creator_is_never_overwritten(self):
        self.legacy()
        original = (self.directory / "settings.json").read_bytes()
        loaded = self.open()
        backup = self.directory / "settings-v2.json"
        def create(stage):
            if stage == "before-backup-link":
                with backup.open("xb") as stream:
                    stream.write(b"concurrent evidence")
                backup.chmod(0o600)
        loaded.store.checkpoint = create
        self.error("persistence-failed", lambda: commit(loaded))
        settle(loaded)
        self.assertEqual(backup.read_bytes(), b"concurrent evidence")
        self.assertEqual((self.directory / "settings.json").read_bytes(), original)

    def test_rollback_v2_changes_roll_forward_and_restarts_keep_every_backup(self):
        self.legacy()
        first_v2 = (self.directory / "settings.json").read_bytes()
        commit(self.open())
        protected = self.directory / "settings-v3.saved"
        (self.directory / "settings.json").rename(protected)
        protected_raw = protected.read_bytes()
        self.write(first_v2)  # restore the exact backup BEFORE starting v2
        v2_host = inherited.Host(self.directory)
        v2_host.runtime["settings"]["brightness"] = 47
        self.assertTrue(v2_host.library.save_background()[0])
        v2_host = inherited.Host(self.directory)  # a v2 restart during rollback
        self.assertEqual(v2_host.runtime["settings"]["brightness"], 47)
        second_v2 = (self.directory / "settings.json").read_bytes()
        name = "settings-v2." + hashlib.sha256(second_v2).hexdigest() + ".json"
        for background in (True, False):
            self.write(second_v2)
            rolled = self.open()
            self.assertFalse(rolled.invalid)
            self.assertEqual(rolled.state["settings"]["brightness"], 47)
            if background:
                self.assertTrue(rolled.save_background()[0])
            else:
                commit(rolled)
            backup = self.directory / name
            self.assertEqual(backup.read_bytes(), second_v2)
            self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o600)
            self.assertEqual(backup.stat().st_nlink, 1)
            restarted = self.open()
            commit(restarted)
            self.assertTrue(restarted.save_background()[0])
            self.assertEqual(self.disk()["settings"]["brightness"], 47)
            self.assertEqual((self.directory / "settings-v2.json").read_bytes(), first_v2)
            self.assertEqual(protected.read_bytes(), protected_raw)
        self.assertIn("lightycon: v2 roll-forward backup preserved", self.logs)

    def test_content_named_backup_remains_private_and_create_only(self):
        self.legacy()
        raw = (self.directory / "settings.json").read_bytes()
        original = self.directory / "settings-v2.json"
        original.write_bytes(b"first rollback state")
        original.chmod(0o600)
        backup = self.directory / ("settings-v2." + hashlib.sha256(raw).hexdigest() + ".json")
        for hostile in ("content", "directory", "symlink", "mode", "race"):
            with self.subTest(hostile=hostile):
                loaded = self.open()
                if hostile == "directory":
                    backup.mkdir()
                elif hostile == "symlink":
                    backup.symlink_to(original)
                elif hostile != "race":
                    backup.write_bytes(b"other evidence" if hostile == "content" else raw)
                    backup.chmod(0o644 if hostile == "mode" else 0o600)
                if hostile == "race":
                    def race(stage):
                        if stage == "before-backup-link":
                            with backup.open("xb") as stream:
                                stream.write(b"concurrent evidence")
                            backup.chmod(0o600)
                    loaded.store.checkpoint = race
                self.error("persistence-failed", lambda: commit(loaded))
                settle(loaded)
                self.assertEqual(original.read_bytes(), b"first rollback state")
                self.assertEqual((self.directory / "settings.json").read_bytes(), raw)
                if hostile == "directory":
                    backup.rmdir()
                else:
                    if hostile == "race":
                        self.assertEqual(backup.read_bytes(), b"concurrent evidence")
                    elif hostile == "content":
                        self.assertEqual(backup.read_bytes(), b"other evidence")
                    backup.unlink()

    def test_rollforward_logs_once_only_after_backup_is_durable(self):
        self.legacy()
        raw = (self.directory / "settings.json").read_bytes()
        original = self.directory / "settings-v2.json"
        original.write_bytes(b"first rollback state")
        original.chmod(0o600)
        backup = self.directory / ("settings-v2." + hashlib.sha256(raw).hexdigest() + ".json")
        loaded = self.open()
        messages, synced = [], []
        def log(message):
            if message == lib.V2_ROLLFORWARD:
                self.assertEqual(backup.read_bytes(), raw)
                self.assertTrue(synced, "diagnostic preceded backup directory fsync")
            messages.append(message)
        loaded.log = loaded.store.log = log
        def fail(stage):
            if stage == "before-backup-link":
                raise OSError()
        loaded.store.checkpoint = fail
        for _ in range(3):
            self.assertFalse(loaded.save_background()[0])
        self.assertNotIn(lib.V2_ROLLFORWARD, messages)
        self.assertFalse(backup.exists())
        def before_sync(stage):
            if stage == "before-backup-directory-fsync":
                raise OSError()
        loaded.store.checkpoint = before_sync
        self.assertFalse(loaded.save_background()[0])
        self.assertEqual(backup.read_bytes(), raw)
        self.assertNotIn(lib.V2_ROLLFORWARD, messages)
        def fail_candidate(stage):
            if stage == "after-backup-directory-fsync":
                synced.append(True)
            if stage == "before-file-fsync":
                raise OSError()  # a later candidate failure must not repeat the diagnostic
        loaded.store.checkpoint = fail_candidate
        self.assertFalse(loaded.save_background()[0])
        self.assertEqual(messages.count(lib.V2_ROLLFORWARD), 1)
        loaded.store.checkpoint = lambda _: None
        self.assertTrue(loaded.save_background()[0])
        self.assertEqual(messages.count(lib.V2_ROLLFORWARD), 1)
        self.assertEqual(original.read_bytes(), b"first rollback state")

    def test_v2_crash_backup_links_are_cleaned_before_v3_import(self):
        settings = {k: v2.DEFAULT_SETTINGS[k] for k in ("program", "round", "brightness", "offset", "duration", "end")}
        self.write(dict(settings=settings, last_end=None))
        raw = (self.directory / "settings.json").read_bytes()
        backup = self.directory / "settings-v1.json"
        backup.write_bytes(raw)
        backup.chmod(0o600)
        residue = self.directory / (".settings-backup-" + "a" * 32)
        os.link(backup, residue)
        candidate = self.directory / (".settings-" + "b" * 32)
        candidate.write_bytes(b"incomplete")
        candidate.chmod(0o600)
        self.assertEqual(backup.stat().st_nlink, 2)
        loaded = self.open()
        self.assertFalse(residue.exists())
        self.assertFalse(candidate.exists())
        self.assertEqual(backup.stat().st_nlink, 1)
        commit(loaded)
        self.assertEqual(backup.read_bytes(), raw)
        self.assertFalse(self.open().invalid)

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
