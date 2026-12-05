"""Device-free v2 library, transaction, durability and host-boundary checks."""

import importlib.util
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from copy import deepcopy
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]


def module(name, filename):
    spec = importlib.util.spec_from_file_location(name, ROOT / filename)
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


lib = module("library", "service/library.py")
service = module("library_factory_fixture", "service/farbspiel.py")


def factory(timestamp):
    """Use all shipped entries, adapting only the pre-v2 test base as data."""
    entries = service.catalogue(timestamp)
    for entry in entries:
        kind = entry["kind"]
        if kind in ("ring", "swing", "steps") or "transition" not in entry:
            entry.update(transition=100 if kind in ("ring", "swing") else 0,
                         plays="pingpong" if kind == "swing" else "loop",
                         direction="forward", edited=False, targets=deepcopy(lib.TARGETS))
            if kind != "still":
                if kind == "ring":
                    entry["colours"] = [dict(hue=h, sat=100) for h in (0, 90, 180, 270)]
                count = len(entry["colours"])
                entry["colours"] = [dict(c, position=round(i / (count - 1 if kind == "swing" else count), 4))
                                    for i, c in enumerate(entry["colours"])]
                entry["kind"] = "moving"
    return entries


def scene(**changes):
    value = dict(name="Garden party", kind="moving",
                colours=[dict(hue=95, sat=70, position=0), dict(ct=370, position=.5)],
                tempo=40, bri=85, transition=100, plays="loop", direction="forward")
    return dict(value, **changes)


def still_scene():
    return dict(name="Soft light", kind="still", colours=[dict(ct=370), dict(hue=30, sat=70)],
                tempo=None, bri=30, transition=0, plays="loop", direction="forward")


class Host:
    """Explicit adapter test double: no lamp, broker, network or worker thread."""

    def __init__(self, directory):
        self.lock = threading.RLock()
        self.runtime = dict(settings=deepcopy(lib.DEFAULT_SETTINGS), last_end=None, running=False, sent=None)
        self.phase, self.started_at, self.pending_look, self.generation = .37, None, None, 0
        self.events, self.logs = [], []
        self.ledger = lib.OperationLedger()
        self.store = lib.SnapshotStore(directory)
        self.library = lib.Library(self.store, factory, lock=self.lock, capture=self.capture,
                                   status=self.make_status, apply=self.apply,
                                   consume=self.ledger.consume, clock=lambda: 1800000000., log=self.logs.append)
        settings, last_end = self.library.load()
        self.runtime.update(settings=settings, last_end=last_end)

    def capture(self):
        return deepcopy(self.runtime)

    def make_status(self, view, effects):
        runtime = self.capture()
        if effects:
            runtime.update(settings=effects["settings"], last_end=effects["last_end"])
            if effects["stop"]:
                runtime["running"] = False
            if effects["clear_sent"]:
                runtime["sent"] = None
        running = runtime["running"]
        playback = dict(running=running, started_at=self.started_at if running else None,
                        ends_at=None, last_end=runtime["last_end"], settings=runtime["settings"],
                        now=dict(phase=self.phase, interval=1, sent=runtime["sent"]),
                        lamps=dict(up="unknown", down="unknown"), mqtt="disconnected",
                        favourites=view["favourites"], chosen=view["chosen"])
        return dict(contract_version=2, server_time=1800000000.,
                    **{k: deepcopy(v) for k, v in view.items() if k not in ("favourites", "chosen")},
                    **deepcopy(playback), lights=[dict(id="pendant", name="Pendant", kind="pendant",
                    state="offline", devices=[dict(z2m="example/pendant-up"), dict(z2m="example/pendant-down")],
                    playback=deepcopy(playback))])

    def apply(self, effects):
        self.runtime.update(settings=deepcopy(effects["settings"]), last_end=deepcopy(effects["last_end"]))
        if effects["stop"]:
            self.runtime["running"] = False
            self.pending_look, self.started_at = None, None
        if effects["clear_sent"]:
            self.runtime["sent"] = None
        if effects["stop"] or effects["repaint"]:
            self.generation += 1
        self.events.append(deepcopy(effects))

    def status(self):
        with self.lock:
            return self.make_status(self.library.view(), None)

    def request(self, route, operation=None, **value):
        return self.library.request("/api/" + route, dict(contract_version=2, **value), operation)

    def create(self, **extra):
        code, result = self.request("scenes/create", scene=scene(), **extra)
        if code != 201:
            raise AssertionError((code, result))
        return result["id"]

    def start(self, pid):
        self.runtime["settings"]["program"] = pid
        self.runtime["running"] = True
        self.started_at = 1800000000.
        self.runtime["sent"] = dict(program=pid, up=dict(ct=370), down=dict(ct=370),
            round=48, brightness=80, offset=0, transition=100, plays="loop", direction="forward")


class FixtureTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.host = Host(self.directory.name)

    @property
    def destination(self):
        return Path(self.directory.name) / "settings.json"

    def disk(self):
        return json.loads(self.destination.read_bytes())

    def assert_refusal(self, result, code=400, word="bad_request"):
        self.assertEqual(result, (code, dict(error=word)))


class LibraryTests(FixtureTests):
    def test_roundtrip_every_layer_and_idle_startup(self):
        h = self.host
        first, second = h.create(), h.create()
        self.assertRegex(first, r"^mine-[0-9a-f]{16}$")
        self.assertNotEqual(first, second)
        h.request("scenes/override", id="rainbow", scene=still_scene())
        h.request("scenes/hide", id="rainbow")
        favourites = lib.default_favourites()
        favourites[0].update(name="Reading", colour=dict(ct=250))
        h.request("favourites", favourites=favourites, light="pendant")
        h.request("chosen", chosen="1")
        before = h.status()
        loaded = Host(self.directory.name)
        for key in ("programs", "hidden_programs", "library_revision", "favourites", "chosen", "settings"):
            self.assertEqual(loaded.status()[key], before[key])
        self.assertFalse(loaded.status()["running"])
        self.assertFalse(loaded.status()["library_pending"])
        self.assertEqual(self.disk().keys(), lib.STORAGE_KEYS)
        self.assertEqual(self.disk()["hidden_builtins"], ["rainbow"])
        self.assertEqual(self.disk()["builtin_overrides"]["rainbow"], still_scene())
        self.assertEqual(stat.S_IMODE(self.destination.stat().st_mode), 0o600)

    def test_32_own_limit_union_order_update_and_no_capacity_loss(self):
        h = self.host
        ids = [h.create() for _ in range(32)]
        before = self.destination.read_bytes()
        self.assert_refusal(h.request("scenes/create", scene=scene()))
        self.assertEqual(self.destination.read_bytes(), before)
        self.assertEqual(len(h.status()["programs"]), 63)
        h.request("scenes/update", id=ids[0], scene=still_scene())
        self.assertEqual([p["id"] for p in h.status()["programs"] if p["group"] == "mine"], ids)
        h.request("scenes/delete", id=ids[15])
        new = h.create()
        self.assertEqual([p["id"] for p in h.status()["programs"] if p["group"] == "mine"], ids[:15] + ids[16:] + [new])

    def test_generated_id_collision_retry_and_duplicate_names(self):
        h = self.host
        with mock.patch.object(lib.secrets, "token_hex", side_effect=lambda n: "0" * (2*n)):
            first = h.create()
        original = lib.secrets.token_hex
        calls = iter(("0" * 16, "1" * 16))
        with mock.patch.object(lib.secrets, "token_hex", side_effect=lambda n: next(calls) if n == 8 else original(n)):
            second = h.create()
        self.assertEqual(first, "mine-" + "0" * 16)
        self.assertEqual(second, "mine-" + "1" * 16)
        self.assertEqual(h.status()["programs"][-1]["names"], h.status()["programs"][-2]["names"])

    def test_builtin_layers_reset_and_restore_are_independent_and_ordered(self):
        h = self.host
        ids = [p["id"] for p in h.status()["programs"]]
        h.request("scenes/hide", id="rainbow")
        h.request("scenes/override", id="rainbow", scene=scene())
        hidden = h.status()["hidden_programs"][0]
        self.assertTrue(hidden["edited"])
        self.assertEqual(hidden["group"], "colour")
        self.assertEqual(hidden["names"], dict(en="Garden party", de="Garden party"))
        h.request("scenes/restore", id="rainbow")
        self.assertEqual([p["id"] for p in h.status()["programs"]], ids)
        self.assertTrue(next(p for p in h.status()["programs"] if p["id"] == "rainbow")["edited"])
        h.request("scenes/hide", id="rainbow")
        h.request("scenes/reset", id="rainbow")
        self.assertFalse(h.status()["hidden_programs"][0]["edited"])
        self.assertEqual(h.status()["hidden_programs"][0]["names"], dict(en="Rainbow", de="Regenbogen"))
        self.assertEqual(len(h.status()["programs"]), 30)
        h.request("scenes/restore", id="rainbow")
        self.assertEqual(len(h.status()["programs"]), 31)

    def test_all_hidden_and_selected_deletion_fallback(self):
        h = self.host
        own = h.create()
        h.start(own)
        for pid in h.library.factory_ids:
            self.assertEqual(h.request("scenes/hide", id=pid)[0], 200)
        self.assertEqual(len(h.status()["hidden_programs"]), 31)
        h.pending_look = dict(look="default")
        h.request("scenes/delete", id=own)
        status = h.status()
        self.assertEqual(status["programs"], [])
        self.assertEqual(status["settings"]["program"], "rainbow")
        self.assertFalse(status["running"])
        self.assertIsNone(status["now"]["sent"])
        self.assertIsNone(h.pending_look)
        self.assertEqual(status["last_end"]["look"], "none")
        self.assertEqual(self.disk()["settings"]["program"], "rainbow")

    def test_hide_last_visible_preserves_known_hidden_selection(self):
        h = self.host
        for pid in h.library.factory_ids:
            if pid != "disco":
                h.request("scenes/hide", id=pid)
        h.start("disco")
        h.request("scenes/hide", id="disco")
        self.assertEqual(h.status()["settings"]["program"], "disco")
        self.assertFalse(h.status()["running"])
        self.assertEqual(h.status()["programs"], [])

    def test_selected_delete_preserves_settings_phase_and_stops_without_look(self):
        h = self.host
        pid = h.create()
        h.start(pid)
        h.runtime["settings"].update(round=123, brightness=33, offset=45, duration=3, end="off")
        h.runtime["settings"].update(transition=55, plays="pingpong", direction="reverse")
        preserved = {k: h.runtime["settings"][k] for k in ("round", "brightness", "offset", "duration", "end")}
        h.request("scenes/delete", id=pid)
        self.assertEqual({k: h.runtime["settings"][k] for k in preserved}, preserved)
        self.assertEqual(h.phase, .37)
        self.assertEqual(h.runtime["settings"]["program"], "rainbow")
        self.assertEqual({k: h.runtime["settings"][k] for k in ("transition", "plays", "direction")},
                         dict(transition=100, plays="loop", direction="forward"))
        self.assertEqual(h.runtime["last_end"], dict(at=1800000000., reason="user", look="none"))
        self.assertFalse(h.events[-1]["repaint"])
        self.assertTrue(h.events[-1]["stop"])

    def test_idle_deletion_preserves_last_end_and_uses_first_visible_fallback(self):
        h = self.host
        pid = h.create()
        h.request("scenes/hide", id="rainbow")
        h.runtime["settings"]["program"] = pid
        h.runtime["settings"].update(transition=55, plays="pingpong", direction="reverse")
        last = dict(at=100., reason="foreign", look="none")
        h.runtime["last_end"] = deepcopy(last)
        h.request("scenes/delete", id=pid)
        self.assertEqual(h.runtime["settings"]["program"], "krampus")
        self.assertEqual({k: h.runtime["settings"][k] for k in ("transition", "plays", "direction")},
                         dict(transition=0, plays="loop", direction="forward"))
        self.assertEqual(h.runtime["last_end"], last)

    def test_selected_hide_loads_replacement_defaults(self):
        h = self.host
        h.start("rainbow")
        h.runtime["settings"].update(transition=55, plays="pingpong", direction="reverse")
        self.assertEqual(h.request("scenes/hide", id="rainbow")[0], 200)
        self.assertEqual(h.runtime["settings"]["program"], "krampus")
        defaults = dict(transition=0, plays="loop", direction="forward")
        self.assertEqual({k: h.runtime["settings"][k] for k in defaults}, defaults)
        self.assertEqual(self.disk()["settings"], h.runtime["settings"])
        self.assertFalse(h.runtime["running"])

    def test_hide_or_delete_unselected_sent_program_clears_sent(self):
        h = self.host
        pid = h.create()
        for route, target in (("scenes/hide", "party"), ("scenes/delete", pid)):
            h.start(target)
            h.runtime["settings"]["program"] = "rainbow"
            h.request(route, id=target)
            self.assertIsNone(h.runtime["sent"])
            self.assertTrue(h.runtime["running"])
            self.assertFalse(h.events[-1]["stop"])

    def test_active_update_override_reset_repaint_only_changed_recipe(self):
        h = self.host
        pid = h.create()
        h.start(pid)
        settings = deepcopy(h.runtime["settings"])
        h.request("scenes/update", id=pid, scene=dict(scene(), name="New name", tempo=99, bri=5, transition=0))
        self.assertFalse(h.events[-1]["repaint"])
        self.assertEqual(h.runtime["settings"], settings)
        h.request("scenes/update", id=pid, scene=still_scene())
        self.assertTrue(h.events[-1]["repaint"])
        self.assertTrue(h.runtime["running"])
        self.assertEqual(h.runtime["settings"], settings)
        self.assertEqual(h.phase, .37)
        h.start("rainbow")
        h.request("scenes/override", id="rainbow", scene=still_scene())
        self.assertTrue(h.events[-1]["repaint"])
        h.request("scenes/reset", id="rainbow")
        self.assertTrue(h.events[-1]["repaint"])
        h.request("scenes/reset", id="rainbow")
        self.assertFalse(h.events[-1]["repaint"])

    def test_wrong_ownership_unknown_id_and_closed_envelopes(self):
        h = self.host
        own = h.create()
        calls = [dict(route="scenes/update", id="rainbow", scene=scene()),
                 dict(route="scenes/delete", id="rainbow")]
        calls += [dict(route="scenes/" + action, id=own, **({"scene": scene()} if action == "override" else {}))
                  for action in ("override", "reset", "hide", "restore")]
        calls += [dict(route="scenes/" + action, id="unknown", **({"scene": scene()} if action in ("update", "override") else {}))
                  for action in ("update", "delete", "override", "reset", "hide", "restore")]
        calls += [dict(route="scenes/create", scene=scene(), targets=lib.TARGETS),
                  dict(route="scenes/create", scene=scene(), light="pendant"),
                  dict(route="chosen", chosen=4), dict(route="chosen", chosen="7"),
                  dict(route="chosen", chosen="4", light="unknown")]
        before = h.status()
        disk = self.destination.read_bytes()
        for call in calls:
            with self.subTest(call=call):
                self.assert_refusal(h.request(**call))
        self.assertEqual(h.status(), before)
        self.assertEqual(self.destination.read_bytes(), disk)

    def test_version_discriminator_and_noop_revision_expect(self):
        h = self.host
        for version in (None, True, 2.0, "2", 1, 3):
            value = dict(chosen="4", contract_version=version)
            self.assert_refusal(h.library.request("/api/chosen", value))
        self.assert_refusal(h.library.request("/api/chosen", dict(chosen="4")))
        self.assertEqual(h.status()["library_revision"], 0)
        for index in range(3):
            code, status = h.request("scenes/reset", id="rainbow", expect=index)
            self.assertEqual(code, 200)
            self.assertEqual(status["library_revision"], index + 1)
            self.assertEqual(self.disk()["library_revision"], index + 1)
        self.assert_refusal(h.request("chosen", chosen="1", expect=2), 409, "stale")
        for expect in (True, 1.0, -1, "3", None):
            self.assert_refusal(h.request("chosen", chosen="1", expect=expect))
        self.assertEqual(h.status()["chosen"], "4")
        self.assertEqual(h.status()["library_revision"], 3)

    def test_full_favourites_validation_order_and_no_effects(self):
        h = self.host
        h.start("rainbow")
        before_runtime = h.capture()
        favourites = lib.default_favourites()
        favourites[3] = dict(id="4", name="Reading", colour=dict(ct=300))
        self.assertEqual(h.request("favourites", favourites=favourites)[0], 200)
        self.assertEqual(h.request("chosen", chosen="6")[0], 200)
        self.assertEqual(h.capture(), before_runtime)
        self.assertTrue(all(not e["stop"] and not e["repaint"] and not e["clear_sent"] for e in h.events))
        bad = [favourites[:-1], list(reversed(favourites)), favourites + [favourites[0]],
               [favourites[0]] * 6, [dict(f, unknown=True) for f in favourites],
               [dict(f, colour=dict(ct=200, position=0)) for f in favourites]]
        for value in bad:
            self.assert_refusal(h.request("favourites", favourites=value))

    def test_hidden_hide_noop_preserves_pending_look_and_custom_settings(self):
        h = self.host
        for pid in h.library.factory_ids:
            h.request("scenes/hide", id=pid)
        selected = h.runtime["settings"]["program"]
        h.runtime["settings"].update(transition=23, plays="pingpong", direction="reverse")
        settings = deepcopy(h.runtime["settings"])
        h.pending_look = dict(state="ON", color_temp=370)
        revision = h.library.state["library_revision"]
        self.assertEqual(h.request("scenes/hide", id=selected)[0], 200)
        self.assertEqual(h.library.state["library_revision"], revision + 1)
        self.assertFalse(h.events[-1]["stop"])
        self.assertFalse(h.events[-1]["repaint"])
        self.assertEqual(h.runtime["settings"], settings)
        self.assertIsNotNone(h.pending_look)

    def test_malformed_scene_is_semantic_400_on_every_scene_write(self):
        h = self.host
        pid = h.create()
        bad = dict(scene(), name="\ud800")
        before = h.status()
        for route, fields in (("scenes/create", {}), ("scenes/update", dict(id=pid)),
                              ("scenes/override", dict(id="rainbow"))):
            self.assert_refusal(h.request(route, scene=bad, **fields))
        self.assertEqual(h.status(), before)

    def test_create_preserves_name_and_escaped_serialization_limit_at_commit(self):
        h = self.host
        name = "  🙂 Garden  "
        code, result = h.request("scenes/create", scene=dict(scene(), name=name))
        self.assertEqual(code, 201)
        self.assertEqual(result["status"]["programs"][-1]["names"], dict(en=name, de=name))
        self.assertIn(b"\\ud83d\\ude42", self.destination.read_bytes())
        self.assertEqual(result["status"]["lights"][0]["playback"]["favourites"], result["status"]["favourites"])

    def test_successful_status_pending_false_is_included_in_size_preflight(self):
        h = self.host
        original = h.library.make_status
        def exact_pending_status(view, effects):
            status = original(view, effects)
            size = len(json.dumps(dict(status, library_pending=False)).encode())
            # A true-valued status would just fit; the final false exceeds by 1.
            status["padding"] = "x" * (lib.MAX_BYTES - size - len(', "padding": ""') + 1)
            return status
        with mock.patch.object(h.library, "make_status", side_effect=exact_pending_status):
            self.assert_refusal(h.request("chosen", chosen="1"))
        self.assertFalse(self.destination.exists())
        self.assertEqual(h.library.state["library_revision"], 0)

    def test_size_bound_counts_escaping_and_complete_status(self):
        h = self.host
        original = h.library.make_status
        with mock.patch.object(h.library, "make_status", side_effect=lambda v, e: dict(original(v, e), extra="\u00e9" * 25000)):
            self.assert_refusal(h.request("scenes/create", scene=scene()))
        self.assertEqual(h.status()["library_revision"], 0)
        self.assertFalse(self.destination.exists())
        self.assertEqual(h.events, [])
        # All six response aliases and escaping count, not just stored bytes.
        self.assertEqual(len(lib.encode_status("a" * (lib.MAX_BYTES - 2))), lib.MAX_BYTES)
        with self.assertRaises(lib.LibraryError):
            lib.encode_status("a" * (lib.MAX_BYTES - 1))

    def test_failed_semantics_expect_and_persistence_consume_shared_library_lane(self):
        h = self.host
        client = "0" * 16
        self.assert_refusal(h.request("chosen", operation=(client, 1), chosen="unknown"))
        self.assert_refusal(h.request("scenes/create", operation=(client, 1), scene=scene()), 409, "stale")
        self.assert_refusal(h.request("chosen", operation=(client, 2), chosen="4", expect=99), 409, "stale")
        self.assert_refusal(h.request("chosen", operation=(client, 2), chosen="4"), 409, "stale")
        with mock.patch.object(h.store, "write", side_effect=lib.SnapshotFailure()):
            self.assert_refusal(h.request("chosen", operation=(client, 3), chosen="1"), 500, "persistence_failed")
        self.assert_refusal(h.request("chosen", operation=(client, 3), chosen="1"), 409, "stale")
        self.assertEqual(h.status()["library_revision"], 0)
        self.assertEqual(h.status()["chosen"], "4")

    def test_host_stale_exception_is_adapted_without_masking_other_errors(self):
        h = self.host
        class StaleOperation(Exception):
            pass
        h.library.stale_exception = StaleOperation
        def consume(operation, lane):
            try:
                h.ledger.consume(operation, lane)
            except lib.LibraryError:
                raise StaleOperation() from None
        h.library.consume = consume
        self.assertEqual(h.request("chosen", chosen="1", operation=("0" * 16, 1))[0], 200)
        self.assert_refusal(h.request("chosen", chosen="2", operation=("0" * 16, 1)), 409, "stale")
        self.assertEqual(h.library.state["library_revision"], 1)
        with mock.patch.object(h.library, "consume", side_effect=RuntimeError()):
            self.assert_refusal(h.request("chosen", chosen="2"), 500, "internal")

    def test_commit_returns_validated_projection_without_post_apply_size_refusal(self):
        h = self.host
        original = h.library.make_status
        def project(view, effects):
            status = original(view, effects)
            # Simulate a phase/time serialization growing after host application.
            if h.events and effects is None:
                status["extra"] = "x" * lib.MAX_BYTES
            return status
        with mock.patch.object(h.library, "make_status", side_effect=project):
            code, status = h.request("chosen", chosen="2")
        self.assertEqual(code, 200)
        self.assertEqual(status, h.status())
        self.assertLessEqual(len(lib.encode_status(status)), lib.MAX_BYTES)
        self.assertEqual(self.disk()["chosen"], "2")
        self.assertEqual(status["library_revision"], 1)


class ValidationTests(unittest.TestCase):
    def test_names_unicode_scalar_and_control_rules(self):
        for value in ("", " " * 32, "\u00a0\u2003", "x" * 33, "\ud800", "\udfff",
                      *["x" + chr(c) for c in (*range(32), *range(127, 160), 0x61c, 0x200e, 0x200f,
                                               *range(0x2028, 0x202f), *range(0x2066, 0x206a))]):
            with self.subTest(value=ascii(value)):
                self.assertFalse(lib.valid_scene_input(dict(scene(), name=value)))
                self.assertFalse(lib.valid_name(value))
        for value in ("🙂" * 32, "  Garden  ", "Café", "同じ名前", "\u200b"):
            self.assertTrue(lib.valid_name(value))

    def test_scene_input_exact_keys_still_defaults_and_numeric_types(self):
        self.assertTrue(lib.valid_scene_input(scene()))
        self.assertTrue(lib.valid_scene_input(still_scene()))
        bad = [dict(still_scene(), tempo=40), dict(still_scene(), transition=1),
               dict(still_scene(), colours=[dict(ct=370)] * 3),
               dict(still_scene(), transition=False), dict(still_scene(), plays="pingpong"),
               dict(still_scene(), direction="reverse"), dict(still_scene(), colours=[dict(ct=370, position=0)] * 2),
               dict(scene(), tempo=True), dict(scene(), tempo=2.0), dict(scene(), bri=0),
               dict(scene(), tempo=1), dict(scene(), tempo=3601), dict(scene(), transition=101),
               dict(scene(), colours=[dict(hue=30, sat=101, position=0), dict(ct=370, position=.5)]),
               dict(scene(), targets=lib.TARGETS)]
        for value in bad:
            self.assertFalse(lib.valid_scene_input(value), value)
        for key in scene():
            value = scene()
            value.pop(key)
            self.assertFalse(lib.valid_scene_input(value))
        for value in (float("nan"), float("inf"), True, .00001, 10**400):
            self.assertFalse(lib.valid_scene_input(dict(scene(), colours=[dict(hue=value, sat=70, position=0), dict(ct=370, position=.5)])))
        self.assertTrue(lib.valid_colour(dict(hue=720, sat=0)))
        self.assertFalse(lib.valid_colour(dict(ct=153.0)))

    def test_stops_no_sort_duplicate_seam_mixed_and_precision(self):
        stops = [dict(hue=720, sat=0, position=0), dict(ct=153, position=1)]
        self.assertFalse(lib.valid_scene_input(dict(scene(), colours=stops)))
        self.assertTrue(lib.valid_scene_input(dict(scene(), colours=stops, plays="pingpong")))
        for value in (list(reversed(stops)), [stops[0], stops[0]], stops[:1], stops * 5,
                      [stops[0], dict(ct=370, position=.33333)]):
            self.assertFalse(lib.valid_scene_input(dict(scene(), colours=value, plays="pingpong")))
        self.assertTrue(lib.valid_scene_input(dict(scene(), colours=[stops[0], dict(ct=370, position=.3333)])))

    def test_catalogue_entry_ownership_order_and_union_bound(self):
        entries = factory(1800000000.)
        self.assertEqual(len(entries), 31)
        self.assertTrue(lib.valid_catalogue(entries))
        own = lib._entry(scene(), "mine-" + "0" * 16)
        self.assertTrue(lib.valid_entry(own))
        for change in (dict(group="mood"), dict(id="example"), dict(edited=True),
                       dict(season=dict(from_="2026-01-01", to="2026-01-02")),
                       dict(names=dict(en="One", de="Two")), dict(targets={})):
            self.assertFalse(lib.valid_entry(dict(own, **change)))
        self.assertFalse(lib.valid_catalogue(entries + [own], [entries[0]]))
        self.assertFalse(lib.valid_catalogue(entries, [own]))
        self.assertFalse(lib.valid_catalogue(list(reversed(entries))))
        own_entries = [dict(own, id="mine-" + format(i, "016x")) for i in range(33)]
        self.assertFalse(lib.valid_catalogue(entries + own_entries))
        self.assertTrue(lib.valid_catalogue(entries + own_entries[:32]))

    def test_default_favourites_chosen_look_capture_and_warm_alias(self):
        favourites = lib.default_favourites()
        self.assertEqual([f["id"] for f in favourites], list(lib.SLOTS))
        self.assertEqual([f["name"] for f in favourites], ["Daylight", "Cool", "Neutral", "Warm", "Candle", "Amber"])
        self.assertEqual([f["colour"] for f in favourites], [dict(ct=v) for v in (165, 220, 270, 370, 455)] + [dict(hue=30, sat=70)])
        warm = lib.capture_look("warm", favourites, "4")
        self.assertEqual(warm, lib.capture_look("default", favourites, "4"))
        self.assertEqual(warm, dict(state="ON", brightness=200, transition=2, color_temp=370))
        favourites[3]["colour"]["ct"] = 200
        self.assertEqual(warm["color_temp"], 370)  # repeat/reconnect retain captured bytes
        self.assertEqual(lib.capture_look("default", favourites, "6"),
                         dict(state="ON", brightness=200, transition=2, color=dict(hue=30, saturation=70)))
        self.assertEqual(lib.capture_look("off", favourites, "4"), dict(state="OFF", transition=2))
        self.assertEqual(lib.canonical_end("warm"), "default")
        with self.assertRaises(lib.LibraryError):
            lib.capture_look("unknown", favourites, "4")

    def test_body_and_operation_parsing_and_lru_lane_independence(self):
        self.assertEqual(lib.parse_body(b'{"contract_version":2,"chosen":"4"}')["chosen"], "4")
        for body in (b"", b"[]", b"null", b"{}" + b" " * 4095, b'{"a":NaN}', b'{"a":1,"a":2}', b'"\xff"'):
            with self.assertRaises(lib.LibraryError):
                lib.parse_body(body)
        client = "0" * 16
        self.assertEqual(lib.parse_operation([client + ".1"]), (client, 1))
        self.assertIsNone(lib.parse_operation([]))
        for values in ([client + ".01"], [client + ".0"], [client + ".1000000000"], [client + ".1"] * 2, ["A" * 16 + ".1"]):
            with self.assertRaises(lib.LibraryError):
                lib.parse_operation(values)
        ledger = lib.OperationLedger()
        for lane in ("settings", "play", "library"):
            ledger.consume((client, 10), lane)
        with self.assertRaises(lib.LibraryError):
            ledger.consume((client, 9), "library")
        for i in range(1, 33):
            ledger.consume((format(i, "016x"), 1), "library")
        self.assertEqual(len(ledger.clients), 32)
        self.assertNotIn(client, ledger.clients)
        ledger.consume((client, 1), "library")  # reset/eviction caveat


class PersistenceTests(FixtureTests):
    def test_legacy_bytes_released_only_after_backup_directory_fsync(self):
        h = self.host
        raw = json.dumps(dict(settings={k: v for k, v in lib.DEFAULT_SETTINGS.items()
            if k in ("program", "round", "brightness", "offset", "duration", "end")}, last_end=None)).encode()
        self.destination.write_bytes(raw)
        h = Host(self.directory.name)
        real_sync = lib.os.fsync
        def fail_backup_directory(fd):
            if stat.S_ISDIR(os.fstat(fd).st_mode):
                self.assertEqual(h.store.legacy_bytes, raw)
                raise OSError()
            return real_sync(fd)
        with mock.patch.object(lib.os, "fsync", side_effect=fail_backup_directory):
            self.assert_refusal(h.request("chosen", chosen="1"), 500, "persistence_failed")
        self.assertEqual(h.store.legacy_bytes, raw)
        self.assertEqual(self.destination.read_bytes(), raw)
        observed = []
        def sync(fd):
            if stat.S_ISDIR(os.fstat(fd).st_mode) and not observed:
                self.assertEqual(h.store.legacy_bytes, raw)
                observed.append(True)
            return real_sync(fd)
        with mock.patch.object(lib.os, "fsync", side_effect=sync):
            self.assertEqual(h.request("chosen", chosen="2")[0], 200)
        self.assertEqual(observed, [True])
        self.assertIsNone(h.store.legacy_bytes)
        self.assertEqual((self.destination.parent / "settings-v1.json").read_bytes(), raw)

    def test_failed_startup_temp_cleanup_logs_and_still_loads(self):
        self.host.request("chosen", chosen="2")
        orphan = self.destination.parent / (".settings-" + "a" * 32)
        orphan.write_bytes(b"orphan")
        unlink = lib.os.unlink
        def fail(name, *args, **kwargs):
            if name == orphan.name:
                raise OSError()
            return unlink(name, *args, **kwargs)
        with mock.patch.object(lib.os, "unlink", side_effect=fail):
            h = Host(self.directory.name)
        self.assertEqual(h.logs, ["farbspiel: temporary state cleanup failed"])
        self.assertEqual(h.status()["chosen"], "2")
        self.assertEqual(h.status()["library_revision"], 1)
        self.assertTrue(orphan.exists())

    def test_symlinked_state_directory_load_write_repair_and_v1_import(self):
        root = Path(self.directory.name)
        target = root / "private" / "state"
        target.mkdir(parents=True)
        link = root / "state"
        link.symlink_to("private/state", target_is_directory=True)
        settings = {k: v for k, v in lib.DEFAULT_SETTINGS.items()
                    if k in ("program", "round", "brightness", "offset", "duration", "end")}
        settings.update(program="sunset", brightness=35, end="warm")
        raw = json.dumps(dict(settings=settings, last_end=None)).encode()
        destination = target / "settings.json"
        destination.write_bytes(raw)
        h = Host(link)
        self.assertEqual(h.logs, [])
        self.assertEqual(h.runtime["settings"]["program"], "sunset")
        self.assertEqual(h.runtime["settings"]["plays"], "pingpong")
        self.assertEqual(destination.read_bytes(), raw)
        self.assertEqual(h.request("chosen", chosen="1")[0], 200)
        self.assertEqual((target / "settings-v1.json").read_bytes(), raw)
        loaded = Host(link)
        self.assertEqual(loaded.logs, [])
        self.assertEqual(loaded.status()["chosen"], "1")
        self.assertEqual(loaded.runtime["settings"]["brightness"], 35)
        real_fsync = lib.os.fsync
        def fail_directory(fd):
            if stat.S_ISDIR(os.fstat(fd).st_mode):
                raise OSError()
            return real_fsync(fd)
        with mock.patch.object(lib.os, "fsync", side_effect=fail_directory):
            self.assert_refusal(loaded.request("chosen", chosen="2"), 500, "persistence_failed")
        self.assertTrue(loaded.library.repair_pending)
        self.assertTrue(loaded.library.repair(blocking=False))
        self.assertFalse(loaded.library.repair_pending)
        self.assertEqual(Host(link).status()["chosen"], "1")
        # A later retarget of the configured link cannot redirect this store.
        other = root / "other"
        other.mkdir()
        link.unlink()
        link.symlink_to(other, target_is_directory=True)
        self.assertEqual(loaded.request("chosen", chosen="3")[0], 200)
        self.assertEqual(json.loads(destination.read_bytes())["chosen"], "3")
        self.assertFalse((other / "settings.json").exists())

    def test_startup_sweeps_only_owned_regular_temporary_files(self):
        root = Path(self.directory.name)
        self.host.create()
        before = self.destination.read_bytes()
        owned = [root / (prefix + "a" * 32) for prefix in (".settings-", ".settings-backup-")]
        for path in owned:
            path.write_bytes(b"orphaned candidate")
        untouched = root / ".settings-not-a-writer-file"
        untouched.write_bytes(b"keep")
        linked = root / (".settings-" + "b" * 32)
        linked.symlink_to(untouched)
        directory = root / (".settings-" + "c" * 32)
        directory.mkdir()
        foreign = root / (".settings-" + "d" * 32)
        foreign.write_bytes(b"different owner")
        original_stat = lib.os.stat
        def stat_file(path, *args, **kwargs):
            result = original_stat(path, *args, **kwargs)
            if path == foreign.name:
                fields = list(result)
                fields[4] = os.geteuid() + 1
                return os.stat_result(fields)
            return result
        with mock.patch.object(lib.os, "stat", side_effect=stat_file):
            loaded = Host(root)
        self.assertEqual(loaded.logs, [])
        self.assertTrue(all(not path.exists() for path in owned))
        self.assertTrue(linked.is_symlink())
        self.assertTrue(directory.is_dir())
        self.assertEqual(foreign.read_bytes(), b"different owner")
        self.assertEqual(untouched.read_bytes(), b"keep")
        self.assertEqual(self.destination.read_bytes(), before)

    def test_successful_background_save_repairs_and_clears_flag(self):
        h = self.host
        real_fsync = lib.os.fsync
        def fail_directory(fd):
            if stat.S_ISDIR(os.fstat(fd).st_mode):
                raise OSError()
            return real_fsync(fd)
        with mock.patch.object(lib.os, "fsync", side_effect=fail_directory):
            self.assertFalse(h.library.save_background(blocking=False)[0])
        self.assertTrue(h.library.repair_pending)
        h.runtime["settings"]["brightness"] = 23
        success, saved = h.library.save_background(blocking=False)
        self.assertTrue(success)
        self.assertEqual(saved, h.capture())
        self.assertEqual(self.disk()["settings"]["brightness"], 23)
        self.assertFalse(h.library.repair_pending)
        self.assertEqual(h.request("chosen", chosen="2")[0], 200)

    def test_process_exit_leaves_orphans_that_startup_cleans_without_rewriting(self):
        h = self.host
        h.create()
        before = self.destination.read_bytes()
        crash = '''
import importlib.util
import os
from pathlib import Path
import sys
spec = importlib.util.spec_from_file_location("library", Path(sys.argv[1]) / "service/library.py")
lib = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lib)
store = lib.SnapshotStore(sys.argv[2])
def terminate(*args, **kwargs):
    os._exit(27)  # bypass finally and all Python cleanup
if sys.argv[3] == "backup":
    store.legacy_bytes = b"original legacy bytes"
    lib.os.link = terminate
else:
    lib.os.replace = terminate
store.write({"candidate": True})
'''
        for mode, prefix in (("snapshot", ".settings-"), ("backup", ".settings-backup-")):
            with self.subTest(mode=mode):
                process = subprocess.run([sys.executable, "-B", "-c", crash, str(ROOT),
                                          self.directory.name, mode],
                                         capture_output=True, timeout=5)
                self.assertEqual(process.returncode, 27, process.stderr)
                orphans = list(Path(self.directory.name).glob(prefix + "*"))
                self.assertEqual(len(orphans), 1)
                self.assertEqual(stat.S_IMODE(orphans[0].stat().st_mode), 0o600)
                loaded = Host(self.directory.name)
                self.assertEqual(loaded.logs, [])
                self.assertEqual(loaded.library.state, h.library.state)
                self.assertEqual(list(Path(self.directory.name).glob(".settings-*")), [])
                self.assertEqual(self.destination.read_bytes(), before)

    def test_callback_failure_after_write_repairs_or_blocks_with_internal(self):
        h = self.host
        h.create()
        original_write = h.store.write
        calls = []
        def write(snapshot):
            calls.append(deepcopy(snapshot))
            if len(calls) == 2:
                raise lib.SnapshotFailure()
            return original_write(snapshot)
        for error in (RuntimeError(), lib.LibraryError(), lib.SnapshotFailure()):
            calls.clear()
            with mock.patch.object(h.store, "write", side_effect=write), \
                 mock.patch.object(h.library, "apply", side_effect=error):
                self.assert_refusal(h.request("chosen", chosen="1"), 500, "internal")
            self.assertEqual(len(calls), 2)
            self.assertTrue(h.library.repair_pending)
            self.assert_refusal(h.request("chosen", chosen="2"), 500, "persistence_failed")
            self.assertTrue(h.library.repair(blocking=False))
            self.assertFalse(h.library.repair_pending)
            self.assertEqual(self.disk()["library_revision"], h.library.state["library_revision"])

    def test_every_route_failure_rolls_back_coupled_state_and_consumes_operation(self):
        h = self.host
        pid = h.create()
        h.request("scenes/override", id="rainbow", scene=still_scene())
        calls = [("scenes/create", dict(scene=scene())), ("scenes/update", dict(id=pid, scene=still_scene())),
                 ("scenes/delete", dict(id=pid)), ("scenes/override", dict(id="rainbow", scene=scene())),
                 ("scenes/reset", dict(id="rainbow")), ("scenes/hide", dict(id="rainbow")),
                 ("scenes/restore", dict(id="rainbow")),
                 ("favourites", dict(favourites=[dict(f, name="Edited") for f in lib.default_favourites()])),
                 ("chosen", dict(chosen="1"))]
        for number, (route, value) in enumerate(calls, 1):
            with self.subTest(route=route):
                h.start(pid if route in ("scenes/update", "scenes/delete") else "rainbow")
                h.pending_look = dict(state="ON", color_temp=370)
                before, events, disk = h.status(), deepcopy(h.events), self.destination.read_bytes()
                with mock.patch.object(h.store, "write", side_effect=lib.SnapshotFailure()):
                    result = h.request(route, operation=("0" * 16, number), **value)
                self.assert_refusal(result, 500, "persistence_failed")
                self.assertEqual(h.status(), before)
                self.assertEqual(h.events, events)
                self.assertEqual(self.destination.read_bytes(), disk)
                self.assertIsNotNone(h.pending_look)
                self.assert_refusal(h.request(route, operation=("0" * 16, number), **value), 409, "stale")

    def test_each_storage_failure_rolls_back_without_id_or_effect(self):
        h = self.host
        h.create()
        committed = self.destination.read_bytes()
        before = h.status()
        real_fsync, real_replace = lib.os.fsync, lib.os.replace
        for failure in ("json", "open", "write", "flush", "file_fsync", "replace", "directory_fsync"):
            with self.subTest(failure=failure):
                def fsync(fd):
                    directory = stat.S_ISDIR(os.fstat(fd).st_mode)
                    if (failure == "file_fsync" and not directory) or (failure == "directory_fsync" and directory):
                        raise OSError()
                    return real_fsync(fd)

                real_fdopen = lib.os.fdopen

                def fdopen(fd, mode):
                    stream = real_fdopen(fd, mode)
                    if mode != "wb" or failure not in ("write", "flush"):
                        return stream
                    wrapper = mock.MagicMock(wraps=stream)
                    wrapper.__enter__.return_value = wrapper
                    wrapper.__exit__.side_effect = lambda *args: stream.close()
                    getattr(wrapper, failure).side_effect = OSError()
                    return wrapper

                def replace(*args, **kwargs):
                    if failure == "replace":
                        raise OSError()
                    return real_replace(*args, **kwargs)

                with mock.patch.object(lib.os, "fsync", side_effect=fsync), \
                     mock.patch.object(lib.os, "fdopen", side_effect=fdopen), \
                     mock.patch.object(lib.os, "replace", side_effect=replace):
                    if failure == "json":
                        # Inject serialization only in the persistence primitive,
                        # after successful validation/preflight.
                        original_write = h.store.write
                        def bad_json(snapshot):
                            with mock.patch.object(lib.json, "dumps", side_effect=ValueError()):
                                return original_write(snapshot)
                        context = mock.patch.object(h.store, "write", side_effect=bad_json)
                    elif failure == "open":
                        context = mock.patch.object(h.store, "_directory", side_effect=OSError())
                    else:
                        context = mock.patch.object(h.library, "clock", return_value=1800000000.)
                    with context:
                        result = h.request("scenes/create", scene=scene())
                self.assert_refusal(result, 500, "persistence_failed")
                self.assertEqual(h.status(), before)
                self.assertEqual(h.events[-1]["stop"], False)
                # Directory failure leaves a complete candidate or repair, never
                # partial JSON. Once repair succeeds disk is committed state.
                if failure == "directory_fsync":
                    self.assertTrue(h.library.repair_pending)
                    self.assertIn(self.disk()["library_revision"], (before["library_revision"], before["library_revision"] + 1))
                    self.assertTrue(h.library.repair())
                self.assertEqual(self.destination.read_bytes(), committed)
                self.assertEqual(list(Path(self.directory.name).glob(".settings-*")), [])

    def test_post_replace_failure_repairs_committed_image_before_refusal(self):
        h = self.host
        h.create()
        before = self.destination.read_bytes()
        real_fsync = lib.os.fsync
        failed = False
        seen_candidate = []

        def fsync(fd):
            nonlocal failed
            if stat.S_ISDIR(os.fstat(fd).st_mode) and not failed:
                failed = True
                seen_candidate.append(self.disk())
                raise OSError()
            return real_fsync(fd)

        with mock.patch.object(lib.os, "fsync", side_effect=fsync):
            self.assert_refusal(h.request("chosen", chosen="1"), 500, "persistence_failed")
        self.assertEqual(seen_candidate[0]["chosen"], "1")
        self.assertEqual(h.status()["chosen"], "4")
        self.assertEqual(self.destination.read_bytes(), before)
        self.assertFalse(h.library.repair_pending)

    def test_repair_failure_blocks_library_but_not_runtime_then_explicit_repair(self):
        h = self.host
        h.create()
        real_fsync = lib.os.fsync

        def fsync(fd):
            if stat.S_ISDIR(os.fstat(fd).st_mode):
                raise OSError()
            return real_fsync(fd)

        with mock.patch.object(lib.os, "fsync", side_effect=fsync):
            self.assert_refusal(h.request("scenes/create", scene=scene()), 500, "persistence_failed")
        self.assertTrue(h.library.repair_pending)
        before = h.status()
        self.assert_refusal(h.request("chosen", chosen="2"), 500, "persistence_failed")
        self.assertEqual(h.status(), before)
        h.runtime["settings"]["brightness"] = 23
        h.runtime.update(running=False, last_end=dict(at=1800000001., reason="foreign", look="none"))
        self.assertTrue(h.library.repair())
        self.assertEqual(self.disk()["settings"]["brightness"], 23)
        self.assertEqual(self.disk()["last_end"]["reason"], "foreign")
        self.assertEqual(len(self.disk()["scenes"]), 1)
        self.assertEqual(self.disk()["library_revision"], 1)
        self.assertEqual(h.request("chosen", chosen="2")[0], 200)

    def test_snapshot_at_file_fsync_replace_and_directory_fsync_is_complete(self):
        h = self.host
        h.create()
        old = self.disk()
        original_replace, original_fsync = lib.os.replace, lib.os.fsync
        phases = []

        def replace(*args, **kwargs):
            self.assertEqual(self.disk(), old)
            result = original_replace(*args, **kwargs)
            phases.append(("replace", self.disk()))
            return result

        def fsync(fd):
            phases.append(("directory" if stat.S_ISDIR(os.fstat(fd).st_mode) else "file", self.disk()))
            return original_fsync(fd)

        with mock.patch.object(lib.os, "replace", side_effect=replace), mock.patch.object(lib.os, "fsync", side_effect=fsync):
            self.assertEqual(h.request("chosen", chosen="1")[0], 200)
        self.assertEqual([phase for phase, _ in phases], ["file", "replace", "directory"])
        self.assertEqual(phases[0][1], old)
        self.assertEqual(phases[1][1]["chosen"], "1")
        self.assertEqual(phases[2][1], self.disk())
        self.assertEqual(Host(self.directory.name).status()["chosen"], "1")

    def test_invalid_load_is_whole_file_refusal_without_rewrite(self):
        h = self.host
        h.create()
        valid = self.disk()
        variants = [dict(valid, storage_version=3), dict(valid, storage_version=True),
                    dict(valid, storage_version=2.0), dict(valid, library_pending=True),
                    dict(valid, hidden_builtins=["unknown"]), dict(valid, hidden_builtins=["rainbow", "rainbow"]),
                    dict(valid, settings=dict(valid["settings"], program="unknown")),
                    dict(valid, settings=dict(valid["settings"], engine="legacy")),
                    dict(valid, chosen="7"), dict(valid, scenes=valid["scenes"] * 2),
                    dict(valid, builtin_overrides=dict(rainbow=dict(scene(), targets=lib.TARGETS)))]
        for candidate in variants:
            raw = json.dumps(candidate).encode()
            self.destination.write_bytes(raw)
            loaded = Host(self.directory.name)
            self.assertEqual(loaded.status()["library_revision"], 0)
            self.assertEqual(len(loaded.status()["programs"]), 31)
            self.assertFalse(loaded.status()["running"])
            self.assertEqual(self.destination.read_bytes(), raw)
            self.assertEqual(loaded.logs, ["farbspiel: saved state invalid; using defaults"])

    def test_bounded_utf8_regular_file_and_symlink_refusal(self):
        for raw in (b" " * (lib.MAX_BYTES + 1), b"\xff", b"[]", b'{"storage_version":NaN}', b"{}"):
            self.destination.write_bytes(raw)
            loaded = Host(self.directory.name)
            self.assertEqual(loaded.status()["library_revision"], 0)
            self.assertEqual(self.destination.read_bytes(), raw)
        other = Path(self.directory.name) / "untouched.json"
        other.write_bytes(b"sentinel")
        self.destination.unlink()  # only this test's known temporary fixture
        self.destination.symlink_to(other)
        loaded = Host(self.directory.name)
        self.assert_refusal(loaded.request("chosen", chosen="1"), 500, "persistence_failed")
        self.assertEqual(other.read_bytes(), b"sentinel")
        self.assertTrue(self.destination.is_symlink())

    def test_v1_import_backup_is_create_only_no_startup_write(self):
        settings = {k: v for k, v in lib.DEFAULT_SETTINGS.items() if k in ("program", "round", "brightness", "offset", "duration", "end")}
        settings.update(end="warm", program="sunset")
        last = dict(at=1234., reason="timer", look="warm")
        raw = json.dumps(dict(settings=settings, last_end=last)).encode()
        self.destination.write_bytes(raw)
        h = Host(self.directory.name)
        self.assertEqual(self.destination.read_bytes(), raw)
        backup = Path(self.directory.name) / "settings-v1.json"
        self.assertFalse(backup.exists())
        self.assertEqual(h.runtime["settings"]["end"], "default")
        self.assertEqual({k: h.runtime["settings"][k] for k in ("program", "transition", "plays", "direction")},
                         dict(program="sunset", transition=100, plays="pingpong", direction="forward"))
        self.assertEqual(h.runtime["last_end"]["look"], "default")
        self.assertFalse(h.runtime["running"])
        self.assertEqual(h.request("chosen", chosen="1")[0], 200)
        self.assertEqual(backup.read_bytes(), raw)
        self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o600)
        self.assertIsNone(h.store.legacy_bytes)
        self.assertEqual(h.request("chosen", chosen="3")[0], 200)
        Host(self.directory.name).request("chosen", chosen="2")
        self.assertEqual(backup.read_bytes(), raw)
        backup.unlink()  # this test's backup; simulate deliberate removal
        self.assertEqual(h.request("chosen", chosen="4")[0], 200)
        self.assertFalse(backup.exists())

    def test_backup_failure_prevents_format_replacement_and_preserves_old_bytes(self):
        settings = {k: v for k, v in lib.DEFAULT_SETTINGS.items() if k in ("program", "round", "brightness", "offset", "duration", "end")}
        settings["end"] = "warm"
        raw = json.dumps(dict(settings=settings, last_end=None)).encode()
        self.destination.write_bytes(raw)
        h = Host(self.directory.name)
        with mock.patch.object(lib.os, "link", side_effect=OSError()):
            self.assert_refusal(h.request("chosen", chosen="1"), 500, "persistence_failed")
        self.assertEqual(self.destination.read_bytes(), raw)
        self.assertEqual(list(Path(self.directory.name).glob(".settings-*")), [])
        self.assertEqual(h.library.state["library_revision"], 0)
        self.assertEqual(h.request("chosen", chosen="1")[0], 200)
        self.assertEqual((Path(self.directory.name) / "settings-v1.json").read_bytes(), raw)

    def test_temporary_collision_does_not_remove_an_unowned_file(self):
        h = self.host
        temporary = Path(self.directory.name) / (".settings-" + "0" * 32)
        temporary.write_bytes(b"not this writer's file")
        with mock.patch.object(lib.secrets, "token_hex", return_value="0" * 32):
            self.assert_refusal(h.request("chosen", chosen="1"), 500, "persistence_failed")
        self.assertEqual(temporary.read_bytes(), b"not this writer's file")
        self.assertFalse(self.destination.exists())

    def test_abrupt_exit_before_and_after_replace_leaves_complete_old_or_new_state(self):
        h = self.host
        pid = h.create()
        h.start(pid)
        self.assertTrue(h.library.save_background()[0])
        old = self.destination.read_bytes()
        real_fsync, real_replace = lib.os.fsync, lib.os.replace
        for point in ("file", "before_replace", "after_replace", "directory"):
            self.destination.write_bytes(old)
            h = Host(self.directory.name)
            h.start(pid)
            def fsync(fd):
                directory = stat.S_ISDIR(os.fstat(fd).st_mode)
                result = real_fsync(fd)
                if point == ("directory" if directory else "file"):
                    raise SystemExit()
                return result
            def replace(*args, **kwargs):
                if point == "before_replace":
                    raise SystemExit()
                result = real_replace(*args, **kwargs)
                if point == "after_replace":
                    raise SystemExit()
                return result
            with mock.patch.object(lib.os, "fsync", side_effect=fsync), mock.patch.object(lib.os, "replace", side_effect=replace):
                with self.assertRaises(SystemExit):
                    h.request("scenes/delete", id=pid)
            disk = self.disk()
            if point in ("file", "before_replace"):
                self.assertEqual(self.destination.read_bytes(), old)
            else:
                self.assertEqual(disk["scenes"], [])
                self.assertEqual(disk["settings"]["program"], "rainbow")
            loaded = Host(self.directory.name)
            known = {p["id"] for p in loaded.status()["programs"] + loaded.status()["hidden_programs"]}
            self.assertIn(loaded.status()["settings"]["program"], known)
            self.assertFalse(loaded.status()["running"])


class ConcurrencyTests(FixtureTests):
    def run_paused(self, call, mutate, fail=False):
        """Observable disk barrier, never sleep/host-speed as the test verdict."""
        h = self.host
        reached, release = threading.Event(), threading.Event()
        result, calls = [], []
        original = h.store.write

        def write(snapshot):
            calls.append(deepcopy(snapshot))
            if len(calls) == 1:
                reached.set()
                if not release.wait(5):
                    raise AssertionError("test release barrier stalled")
                if fail:
                    raise lib.SnapshotFailure()
            return original(snapshot)

        with mock.patch.object(h.store, "write", side_effect=write):
            thread = threading.Thread(target=lambda: result.append(call()))
            thread.start()
            try:
                self.assertTrue(reached.wait(5), "test disk barrier stalled")
                mutate()
            finally:
                release.set()
                thread.join(5)
            self.assertFalse(thread.is_alive(), "test transaction stalled")
        return result[0], calls

    def test_pending_candidate_is_private_and_never_acknowledged_before_directory_fsync(self):
        h = self.host
        initial = h.status()
        original_fsync = lib.os.fsync
        checks = []

        def fsync(fd):
            status = h.status()  # proves controller lock is not held during I/O
            self.assertTrue(status["library_pending"])
            self.assertEqual(status["programs"], initial["programs"])
            self.assertEqual(status["library_revision"], 0)
            self.assertEqual(h.events, [])
            checks.append(stat.S_ISDIR(os.fstat(fd).st_mode))
            return original_fsync(fd)

        with mock.patch.object(lib.os, "fsync", side_effect=fsync):
            self.assertEqual(h.request("scenes/create", scene=scene())[0], 201)
        self.assertEqual(checks, [False, True])
        self.assertFalse(h.status()["library_pending"])
        self.assertEqual(h.status()["library_revision"], 1)

    def test_every_route_including_noops_waits_for_durable_boundary(self):
        h = self.host
        pid = h.create()
        calls = [("scenes/create", dict(scene=scene())), ("scenes/update", dict(id=pid, scene=scene())),
                 ("scenes/override", dict(id="rainbow", scene=scene())),
                 ("scenes/reset", dict(id="rainbow")), ("scenes/reset", dict(id="rainbow")),
                 ("scenes/hide", dict(id="rainbow")), ("scenes/hide", dict(id="rainbow")),
                 ("scenes/restore", dict(id="rainbow")), ("scenes/restore", dict(id="rainbow")),
                 ("favourites", dict(favourites=lib.default_favourites())),
                 ("chosen", dict(chosen="4")), ("scenes/delete", dict(id=pid))]
        for route, value in calls:
            before = h.status()
            def mutate():
                status = h.status()
                self.assertTrue(status.pop("library_pending"))
                expected = deepcopy(before)
                expected.pop("library_pending")
                self.assertEqual(status, expected)
            result, _ = self.run_paused(lambda: h.request(route, **value), mutate)
            self.assertIn(result[0], (200, 201))
            self.assertEqual(self.disk()["library_revision"], before["library_revision"] + 1)
            self.assertEqual(Host(self.directory.name).library.state, h.library.state)

    def test_concurrent_settings_rebase_and_later_foreign_end_never_revives_play(self):
        h = self.host
        pid = h.create()
        h.start(pid)
        def mutate():
            with h.lock:
                h.runtime["settings"]["brightness"] = 13
                h.runtime.update(running=False, last_end=dict(at=1800000001., reason="foreign", look="none"), sent=None)
                h.pending_look = None
        result, calls = self.run_paused(lambda: h.request("scenes/delete", id=pid), mutate)
        self.assertEqual(result[0], 200)
        self.assertEqual(len(calls), 2)
        self.assertEqual(h.runtime["settings"]["brightness"], 13)
        self.assertFalse(h.runtime["running"])
        self.assertEqual(h.runtime["last_end"]["reason"], "foreign")
        self.assertEqual(self.disk()["settings"], h.runtime["settings"])
        self.assertEqual(self.disk()["last_end"]["reason"], "foreign")

    def test_new_selection_during_pending_delete_is_not_rewound(self):
        h = self.host
        pid = h.create()
        h.start(pid)
        def mutate():
            with h.lock:
                h.runtime["settings"]["program"] = "party"
        result, calls = self.run_paused(lambda: h.request("scenes/delete", id=pid), mutate)
        self.assertEqual(result[0], 200)
        self.assertEqual(len(calls), 2)
        self.assertEqual(h.runtime["settings"]["program"], "party")
        self.assertTrue(h.runtime["running"])
        self.assertFalse(h.events[-1]["stop"])
        self.assertTrue(h.events[-1]["clear_sent"])

    def test_sent_only_change_during_pending_removal_uses_latest_effects(self):
        h = self.host
        pid = h.create()
        for route, target in (("scenes/hide", "party"), ("scenes/delete", pid)):
            with self.subTest(route=route):
                h.start(target)
                h.runtime["settings"]["program"] = "rainbow"
                def mutate():
                    with h.lock:
                        h.runtime["sent"]["program"] = "sunset"
                result, calls = self.run_paused(lambda: h.request(route, id=target), mutate)
                self.assertEqual(result[0], 200)
                # sent is not stored, so no additional disk write is needed.
                self.assertEqual(len(calls), 1)
                self.assertIsNotNone(h.runtime["sent"])
                self.assertEqual(h.runtime["sent"]["program"], "sunset")
                self.assertEqual(result[1]["now"]["sent"]["program"], "sunset")
                self.assertFalse(h.events[-1]["clear_sent"])

    def test_running_only_change_during_pending_recipe_edit_uses_latest_effects(self):
        h = self.host
        pid = h.create()
        h.start(pid)
        sent = deepcopy(h.runtime["sent"])
        def mutate():
            with h.lock:
                h.runtime["running"] = False
        result, calls = self.run_paused(lambda: h.request("scenes/update", id=pid, scene=still_scene()), mutate)
        self.assertEqual(result[0], 200)
        self.assertEqual(len(calls), 1)
        self.assertFalse(h.runtime["running"])
        self.assertFalse(result[1]["running"])
        self.assertFalse(h.events[-1]["repaint"])
        self.assertEqual(h.runtime["sent"], sent)

    def test_background_try_lock_returns_before_pending_library_write_is_released(self):
        h = self.host
        responses = []
        def mutate():
            with h.lock:
                h.library.repair_pending = True
            finished = threading.Event()
            def background():
                responses.append(h.library.save_background(blocking=False))
                responses.append(h.library.repair(blocking=False))
                finished.set()
            thread = threading.Thread(target=background)
            thread.start()
            try:
                # Completion is observed while the library writer is still at
                # the disk barrier. A timeout only aborts a deadlocked mutant.
                self.assertTrue(finished.wait(5), "background waited for library I/O")
                self.assertEqual(responses, [(False, None), False])
                self.assertTrue(h.library.repair_pending)
                with h.lock:
                    h.runtime["settings"]["brightness"] = 17
            finally:
                # run_paused releases its writer after this callback returns.
                self.addCleanup(thread.join, 5)
        result, _ = self.run_paused(lambda: h.request("chosen", chosen="1"), mutate)
        self.assertEqual(result[0], 200)
        success, saved = h.library.save_background(blocking=False)
        self.assertTrue(success)
        self.assertEqual(saved, h.capture())
        self.assertFalse(h.library.repair_pending)
        self.assertEqual(self.disk()["chosen"], "1")
        self.assertEqual(self.disk()["settings"]["brightness"], 17)

    def test_continuous_settings_changes_bound_rebase_writes_and_repair(self):
        h = self.host
        h.create()
        original = h.store.write
        calls = []
        def write(snapshot):
            calls.append(deepcopy(snapshot))
            # Abort a regressed unbounded loop independently of wall time.
            if len(calls) > lib.MAX_REBASE_WRITES + 1:
                raise AssertionError("unbounded rebase writes")
            original(snapshot)
            with h.lock:
                h.runtime["settings"]["direction"] = "reverse" if h.runtime["settings"]["direction"] == "forward" else "forward"
        with mock.patch.object(h.store, "write", side_effect=write):
            self.assert_refusal(h.request("chosen", chosen="1"), 500, "persistence_failed")
        self.assertEqual(len(calls), lib.MAX_REBASE_WRITES + 1)
        self.assertEqual(h.library.state["library_revision"], 1)
        self.assertEqual(h.library.state["chosen"], "4")
        self.assertEqual(self.disk()["chosen"], "4")
        self.assertEqual(self.disk()["library_revision"], 1)
        self.assertFalse(h.library.pending)
        self.assertFalse(h.library.repair_pending)

    def test_failed_library_preserves_independent_settings_play_timer_and_pending_look(self):
        h = self.host
        pid = h.create()
        h.start(pid)
        def mutate():
            with h.lock:
                h.runtime["settings"]["round"] = 99
                h.runtime.update(running=False, sent=None, last_end=dict(at=1800000002., reason="timer", look="default"))
                h.pending_look = lib.capture_look("default", h.library.state["favourites"], "4")
        result, _ = self.run_paused(lambda: h.request("scenes/delete", id=pid), mutate, fail=True)
        self.assert_refusal(result, 500, "persistence_failed")
        self.assertIn(pid, [p["id"] for p in h.status()["programs"]])
        self.assertEqual(h.runtime["settings"]["round"], 99)
        self.assertEqual(h.runtime["last_end"]["reason"], "timer")
        self.assertIsNotNone(h.pending_look)
        self.assertFalse(h.runtime["running"])
        self.assertFalse(h.library.pending)

    def test_background_save_waits_and_captures_fresh_committed_library(self):
        h = self.host
        background_started, background_done = threading.Event(), threading.Event()
        background_result = []
        def background():
            background_started.set()
            background_result.append(h.library.save_background())
            background_done.set()
        threads = []
        def mutate():
            thread = threading.Thread(target=background)
            threads.append(thread)
            thread.start()
            self.assertTrue(background_started.wait(5))
            self.assertFalse(background_done.is_set())
            with h.lock:
                h.runtime["settings"]["brightness"] = 17
        result, _ = self.run_paused(lambda: h.request("chosen", chosen="1"), mutate)
        for thread in threads:
            thread.join(5)
            self.assertFalse(thread.is_alive())
        self.assertEqual(result[0], 200)
        self.assertTrue(background_result[0][0])
        self.assertEqual(self.disk()["chosen"], "1")
        self.assertEqual(self.disk()["library_revision"], 1)
        self.assertEqual(self.disk()["settings"]["brightness"], 17)

    def test_background_failure_preserves_accepted_memory_and_dirty_evidence(self):
        h = self.host
        h.runtime["settings"]["brightness"] = 19
        with mock.patch.object(h.store, "write", side_effect=lib.SnapshotFailure()):
            success, runtime = h.library.save_background()
        self.assertFalse(success)
        self.assertEqual(runtime["settings"]["brightness"], 19)
        self.assertEqual(h.runtime["settings"]["brightness"], 19)
        self.assertEqual(h.status()["library_revision"], 0)

    def test_two_pages_with_same_expect_commit_once_and_refuse_stale_intent(self):
        h = self.host
        started = threading.Event()
        second_result, threads = [], []
        def second():
            started.set()
            second_result.append(h.request("chosen", chosen="2", expect=0, operation=("1" * 16, 1)))
        def mutate():
            thread = threading.Thread(target=second)
            threads.append(thread)
            thread.start()
            self.assertTrue(started.wait(5))
        result, _ = self.run_paused(lambda: h.request("chosen", chosen="1", expect=0), mutate)
        for thread in threads:
            thread.join(5)
            self.assertFalse(thread.is_alive())
        self.assertEqual(result[0], 200)
        self.assert_refusal(second_result[0], 409, "stale")
        self.assertEqual(h.status()["library_revision"], 1)
        self.assertEqual(h.status()["chosen"], "1")
        self.assertEqual(h.ledger.clients["1" * 16]["library"], 1)

    def test_background_capture_stays_dirty_if_newer_settings_arrive(self):
        h = self.host
        result, calls = self.run_paused(h.library.save_background,
            lambda: h.runtime["settings"].update(brightness=27))
        success, saved_runtime = result
        self.assertTrue(success)
        self.assertNotEqual(saved_runtime["settings"], h.runtime["settings"])
        self.assertEqual(h.runtime["settings"]["brightness"], 27)
        self.assertEqual(self.disk()["settings"]["brightness"], 80)
        self.assertEqual(len(calls), 1)

    def test_post_save_revalidation_refusal_repairs_committed_library(self):
        h = self.host
        h.create()
        original_status = h.library.make_status
        def project(view, effects):
            status = original_status(view, effects)
            if h.runtime["settings"]["brightness"] == 21 and view["chosen"] == "1":
                status["extra"] = "x" * lib.MAX_BYTES
            return status
        with mock.patch.object(h.library, "make_status", side_effect=project):
            result, calls = self.run_paused(lambda: h.request("chosen", chosen="1"),
                lambda: h.runtime["settings"].update(brightness=21))
        self.assert_refusal(result)
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.disk()["chosen"], "4")
        self.assertEqual(self.disk()["settings"]["brightness"], 21)
        self.assertFalse(h.library.repair_pending)

    def test_rebase_failure_after_successful_replace_repairs_first_candidate(self):
        h = self.host
        h.create()
        original = h.store.write
        calls = []
        def write(snapshot):
            calls.append(deepcopy(snapshot))
            if len(calls) == 2:
                raise lib.SnapshotFailure(False)
            result = original(snapshot)
            if len(calls) == 1:
                with h.lock:
                    h.runtime["settings"]["transition"] = 22
            return result
        with mock.patch.object(h.store, "write", side_effect=write):
            self.assert_refusal(h.request("chosen", chosen="1"), 500, "persistence_failed")
        self.assertEqual(len(calls), 3)
        self.assertEqual(self.disk()["chosen"], "4")
        self.assertEqual(self.disk()["library_revision"], 1)
        self.assertEqual(self.disk()["settings"]["transition"], 22)
        self.assertFalse(h.library.repair_pending)

    def test_invalid_rebase_with_failed_repair_returns_persistence_failed(self):
        h = self.host
        h.create()
        original_write, original_status = h.store.write, h.library.make_status
        calls = []
        def project(view, effects):
            status = original_status(view, effects)
            if calls and view["chosen"] == "1":
                status["extra"] = "x" * lib.MAX_BYTES
            return status
        def write(snapshot):
            calls.append(deepcopy(snapshot))
            if len(calls) == 2:
                raise lib.SnapshotFailure()
            return original_write(snapshot)
        with mock.patch.object(h.store, "write", side_effect=write), \
             mock.patch.object(h.library, "make_status", side_effect=project):
            self.assert_refusal(h.request("chosen", chosen="1"), 500, "persistence_failed")
        self.assertEqual(h.library.state["chosen"], "4")
        self.assertEqual(self.disk()["chosen"], "1")
        self.assertTrue(h.library.repair_pending)
        self.assertTrue(h.library.repair(blocking=False))
        self.assertEqual(self.disk()["chosen"], "4")


if __name__ == "__main__":
    unittest.main()
