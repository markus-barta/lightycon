"""Hue interface-v2 results, receipt fences and private runtime construction.

Only synthetic in-memory peers, controlled clocks and private temporary files.
"""

from copy import deepcopy
from dataclasses import asdict, replace
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from service.adapters.base import Adapter, AdapterConfig, DispatchContext, DispatchResult, PlaySettings, revision
from service.adapters.hue import (
    ClipReply, HueAdapter, HueBridge, HueRecoveryJournal, _runtime_credentials, build_runtime_adapter,
)
from fakes.hue_bridge_fake import HueBridgeFake, HueTLSFake, make_hue
from test_adapter_hue import frame_for
from test_adapter_hue_recovery import DeferredHTTPS


class HueInterfaceV2Tests(unittest.TestCase):
    def setUp(self):
        self.adapter, self.fake, self.bridge = make_hue()
        self.clock = self.fake.clock
        self.call("refresh", "health")
        self.call("refresh", "layout")

    def call(self, method, *args, **kwargs):
        context = kwargs.pop("context", DispatchContext.from_receipt(self.clock(), lambda: True))
        result = getattr(self.adapter, method)(*args, context=context, **kwargs)
        self.assertIsInstance(result, DispatchResult)
        return result

    def uncertain(self):
        self.fake.timeout_after_write = True
        result = self.call("set_power", True, colour={"ct": 370})
        self.fake.timeout_after_write = False
        self.assertEqual((result.outcome, result.error, result.cancelled),
                         ("uncertain", "ambiguous-command", True))
        self.assertEqual(result.components, ("uncertain", "not-sent", "not-sent"))
        self.assertEqual(result.quarantine_epoch, self.adapter.snapshot().quarantine.epoch)
        return result.quarantine_epoch

    def test_quarantined_stop_cancels_without_any_write_or_clearance(self):
        epoch = self.uncertain()
        before = list(self.fake.calls)
        generation = self.adapter.snapshot().generation
        for on in (False, True):
            result = self.call("set_power", on, stop=True)
            self.assertEqual((result.outcome, result.error, result.cancelled, result.quarantine_epoch),
                             ("not-sent", "ambiguous-command", True, epoch))
            self.assertEqual(result.components, ())
        self.assertGreater(self.adapter.snapshot().generation, generation)
        self.assertEqual(self.fake.calls, before)
        self.assertIsNone(self.adapter.read_frame()["frame"])

    def test_pairing_and_every_refresh_surface_never_clear_quarantine(self):
        epoch = self.uncertain()
        writes = len(self.fake.commands)
        self.assertTrue(self.call("pairing_start").pairing.paired)
        for surface in ("health", "layout", "effect-list", "current"):
            with self.subTest(surface=surface):
                result = self.call("refresh", surface)
                self.assertEqual(result.outcome, "accepted")
                self.assertEqual(self.adapter.snapshot().quarantine.epoch, epoch)
                self.assertIsNone(self.adapter.snapshot().reconciliation)
        self.assertEqual(len(self.fake.commands), writes)
        self.assertIsNone(self.adapter.read_frame()["frame"])

    def test_epoch_reconciliation_keeps_actual_state_stopped_and_detached(self):
        epoch = self.uncertain()
        before = list(self.fake.calls)
        stale = self.call("reconcile", epoch=epoch + 1)
        self.assertEqual((stale.outcome, stale.error), ("not-sent", "ambiguous-command"))
        self.assertEqual(self.fake.calls, before)
        pending = self.adapter.snapshot().quarantine
        # A proven device observation need not agree with the old intent.
        self.fake.resources["light"][0]["on"]["on"] = False
        result = self.call("reconcile", epoch=epoch)
        self.assertEqual((result.outcome, result.error, result.frame), ("accepted", None, None))
        snapshot = self.adapter.snapshot()
        self.assertIsNone(snapshot.quarantine)
        self.assertTrue(snapshot.reconciliation.qualifies(pending))
        self.assertFalse(snapshot.reconciliation.cleared_by_relaxation)
        self.assertFalse(snapshot.reconciliation.state["lights"][0]["on"])
        snapshot.reconciliation.state["lights"].clear()
        self.assertTrue(self.adapter.snapshot().reconciliation.state["lights"])
        self.assertIsNone(self.adapter.read_frame()["frame"])

    def test_result_components_map_accept_reject_partial_and_uncertain_exactly(self):
        accepted = self.call("set_power", True)
        self.assertEqual((accepted.outcome, accepted.error, accepted.components),
                         ("accepted", None, ("accepted",) * 3))
        first = self.adapter.binding.elements[0].light
        self.fake.write_reply = lambda identity: ClipReply(400, {
            "errors": [{"description": "synthetic refusal"}], "data": []}) if identity != first else ClipReply(
                200, {"errors": [], "data": [{"rid": identity, "rtype": "light"}]})
        partial = self.call("set_power", True)
        self.assertEqual((partial.outcome, partial.error, partial.components),
                         ("known-partial", "device-unreachable", ("accepted", "definitely-rejected", "not-sent")))
        self.assertTrue(partial.cancelled)
        self.fake.write_reply = ClipReply(400, {"errors": [{"description": "synthetic refusal"}], "data": []})
        rejected = self.call("set_power", True)
        self.assertEqual((rejected.outcome, rejected.components),
                         ("definitely-rejected", ("definitely-rejected", "not-sent", "not-sent")))
        self.fake.write_reply = lambda identity: ClipReply(200, {"errors": [{"description": "synthetic unknown warning"}],
                                                               "data": [{"rid": identity, "rtype": "light"}]})
        with self.assertLogs("service.adapters.hue", level="WARNING"):
            partial = self.call("set_power", True)
        self.assertEqual((partial.outcome, partial.components),
                         ("known-partial", ("known-partial", "not-sent", "not-sent")))
        self.assertIsNone(self.adapter.snapshot().quarantine)
        self.fake.write_reply = None
        self.uncertain()

    def test_uncertain_result_keeps_guard_truth_precedence(self):
        for word in ("syncing", "sync-unknown"):
            with self.subTest(word=word):
                adapter, fake, bridge = make_hue()
                context = lambda: DispatchContext.from_receipt(fake.clock(), lambda: True)
                adapter.refresh("health", context=context())
                def fail(method, path):
                    if method == "PUT":
                        if word == "syncing":
                            fake.external(2)
                            fake.event(bridge, fake.area(2))
                        else:
                            bridge.event_lost()
                        raise TimeoutError("synthetic ambiguous completion")
                fake.after_request = fail
                result = adapter.set_power(True, context=context())
                self.assertEqual((result.outcome, result.error, result.cancelled), ("uncertain", word, True))
                self.assertIn("uncertain", result.components)
                self.assertEqual(result.quarantine_epoch, adapter.snapshot().quarantine.epoch)

    def test_original_receipt_and_controller_supersession_never_restart_deadline(self):
        before = list(self.fake.calls)
        context = DispatchContext.from_receipt(self.clock(), lambda: True)
        self.clock.advance(3)
        for context in (None, context, DispatchContext(self.clock().mono + 3, lambda: False)):
            for method, args in (("set_power", (True,)), ("apply_colours", (frame_for(self.adapter),)),
                                 ("play_effect", ("invalid", PlaySettings())), ("pairing_start", ()),
                                 ("refresh", ("current",)), ("reconcile", ())):
                kwargs = {"epoch": 1} if method == "reconcile" else {}
                result = self.call(method, *args, context=context, **kwargs)
                self.assertEqual((result.outcome, result.error), ("not-sent", "deadline-exceeded"))
        self.assertEqual(self.fake.calls, before)
        self.assertIsNone(self.adapter.snapshot().quarantine)

    def test_expiry_between_components_is_partial_and_complete_late_acceptance_is_retained(self):
        for expire_after, outcome in ((1, "known-partial"), (3, "accepted")):
            with self.subTest(expire_after=expire_after):
                adapter, fake, _ = make_hue()
                context = lambda: DispatchContext.from_receipt(fake.clock(), lambda: True)
                adapter.refresh("health", context=context())
                def expire(method, path):
                    if method == "PUT" and len(fake.commands) == expire_after:
                        fake.clock.advance(3)
                fake.after_request = expire
                result = adapter.set_power(True, context=context())
                self.assertEqual((result.outcome, result.error, result.cancelled),
                                 (outcome, "deadline-exceeded", True))
                self.assertEqual(result.components, ("accepted",) * expire_after + ("not-sent",) * (3 - expire_after))
                self.assertEqual(len(fake.commands), expire_after)
                self.assertIsNone(adapter.snapshot().quarantine)
                self.assertIsNone(adapter.read_frame()["frame"])

    def test_local_publication_accepts_only_current_complete_receipt_program_remap(self):
        result = self.call("apply_colours", frame_for(self.adapter))
        self.assertEqual(result.outcome, "accepted")
        original = deepcopy(result.frame)
        before = list(self.fake.calls)
        remap = deepcopy(original)
        remap["sent"]["program"] = "scene"
        sent = {key: value for key, value in remap["sent"].items() if key != "frame"}
        remap["sent"]["frame"] = revision(dict(sent=sent, samples=remap["samples"]))
        self.assertEqual(self.call("publish_frame", remap).frame, remap)
        forged = deepcopy(remap)
        forged["samples"][0]["colour"] = {"ct": 400}
        self.assertEqual(self.call("publish_frame", forged).error, "bad-request")
        self.assertEqual(self.adapter.configure_connection(mode="direct", fallback=False).outcome, "accepted")
        self.assertEqual(self.adapter.read_frame()["frame"], remap)
        self.assertEqual(self.adapter.connection_refusal(mode="home-assistant", fallback=False), "ha-unbound")
        self.assertEqual(self.adapter.clear_frame().outcome, "accepted")
        self.assertEqual(self.call("publish_frame", remap).error, "bad-request")
        self.assertEqual(self.adapter.cancel().outcome, "accepted")
        self.assertEqual(self.fake.calls, before)
        self.assertIsInstance(self.adapter, Adapter)

    def test_inflight_context_supersession_preserves_sent_accounting(self):
        current = [True]
        self.fake.after_request = lambda method, path: current.__setitem__(0, False) if method == "PUT" else None
        result = self.call("set_power", True, context=DispatchContext(self.clock().mono + 3, lambda: current[0]))
        self.assertEqual((result.outcome, result.error, result.cancelled),
                         ("known-partial", "deadline-exceeded", True))
        self.assertEqual(result.components, ("accepted", "not-sent", "not-sent"))
        self.assertEqual(len(self.fake.commands), 1)

    def test_cancellation_between_handoff_and_return_cannot_publish_the_old_receipt(self):
        complete = self.adapter._completion
        def intervene(operation, **kwargs):
            self.adapter.cancel()
            return complete(operation, **kwargs)
        self.adapter._completion = intervene
        result = self.call("apply_colours", frame_for(self.adapter))
        self.assertEqual((result.outcome, result.error, result.cancelled, result.frame),
                         ("accepted", "deadline-exceeded", True, None))
        self.assertEqual(result.components, ("accepted", "accepted"))
        self.assertIsNone(self.adapter.read_frame()["frame"])

    def test_clearance_racing_an_uncertain_return_preserves_its_original_epoch(self):
        complete = self.adapter._completion
        def intervene(operation, **kwargs):
            if operation["dispatch"] and operation["dispatch"].uncertain:
                self.adapter._completion = complete
                epoch = self.adapter.snapshot().quarantine.epoch
                self.fake.timeout_after_write = False
                self.call("reconcile", epoch=epoch)
                self.assertIsNone(self.adapter.snapshot().quarantine)
            return complete(operation, **kwargs)
        self.adapter._completion = intervene
        self.fake.timeout_after_write = True
        result = self.call("set_power", True)
        self.assertEqual((result.outcome, result.error, result.cancelled, result.quarantine_epoch),
                         ("uncertain", "ambiguous-command", True, 1))
        self.assertEqual(result.components, ("uncertain", "not-sent", "not-sent"))

    def test_refresh_failure_is_a_failed_read_and_keeps_quarantine(self):
        epoch = self.uncertain()
        self.fake.offline = True
        result = self.call("refresh", "current")
        self.assertEqual((result.outcome, result.error, result.components),
                         ("not-sent", "device-unreachable", ()))
        self.assertEqual(self.adapter.snapshot().quarantine.epoch, epoch)
        self.assertTrue(result.cancelled)

    def test_stop_notification_failure_is_sanitized_after_local_cancellation(self):
        self.call("apply_colours", frame_for(self.adapter))
        def failed(_):
            raise RuntimeError("synthetic callback failure")
        self.adapter._on_cancel = failed
        before = list(self.fake.calls)
        result = self.call("set_power", False, stop=True)
        self.assertEqual((result.outcome, result.error, result.cancelled), ("accepted", "internal", True))
        self.assertIsNone(self.adapter.read_frame()["frame"])
        self.assertEqual(self.fake.calls, before)

    def test_keyword_off_cancels_even_without_a_context(self):
        self.call("apply_colours", frame_for(self.adapter))
        before = list(self.fake.calls)
        result = self.adapter.set_power(on=False)
        self.assertEqual((result.outcome, result.error, result.cancelled),
                         ("not-sent", "deadline-exceeded", True))
        self.assertIsNone(self.adapter.read_frame()["frame"])
        self.assertEqual(self.fake.calls, before)

    def test_explicit_start_power_on_is_accepted_without_reporting_cancellation(self):
        self.call("set_power", False)
        self.call("refresh", "current")
        self.assertTrue(all(state["on"] is False for state in self.adapter.observed_state))
        result = self.call("apply_colours", frame_for(self.adapter), start=True)
        self.assertEqual((result.outcome, result.error, result.cancelled), ("accepted", None, False))
        self.assertEqual(result.components, ("accepted",) * 5)
        self.assertIsNotNone(result.frame)


class HueV2RecoveryTests(unittest.TestCase):
    def test_late_reply_and_a7_clearance_are_visible_without_a_receipt_or_restart(self):
        with tempfile.TemporaryDirectory(prefix="hue-v2-recovery-") as temporary:
            os.chmod(temporary, 0o700)
            model = HueBridgeFake()
            transport = DeferredHTTPS(model)
            bridge = HueBridge(transport, clock=model.clock, wait=model.clock.advance,
                               recovery=HueRecoveryJournal(temporary))
            adapter = HueAdapter(AdapterConfig("area", "hue"), bridge=bridge, binding=model.binding)
            context = lambda: DispatchContext.from_receipt(model.clock(), lambda: True)
            try:
                adapter.refresh("health", context=context())
                result = adapter.set_power(True, colour={"ct": 370}, context=context())
                self.assertEqual(result.outcome, "uncertain")
                epoch = result.quarantine_epoch
                transport.finish.set()
                self.assertTrue(transport._exchange.done.wait(2))
                result = adapter.reconcile(epoch=epoch, context=context())
                self.assertEqual((result.outcome, result.error), ("not-sent", "ambiguous-command"))
                snapshot = adapter.snapshot()
                self.assertEqual(snapshot.quarantine.epoch, epoch)
                self.assertEqual((snapshot.dispatches[-1].outcome, snapshot.dispatches[-1].late_reply,
                                  snapshot.dispatches[-1].draining), ("accepted", True, False))
                model.clock.advance(adapter.RELAXATION_WINDOW)
                adapter.refresh("current", context=context())
                self.assertIsNotNone(adapter.snapshot().quarantine)
                pending = adapter.snapshot().quarantine
                result = adapter.reconcile(epoch=epoch, context=context())
                snapshot = adapter.snapshot()
                self.assertEqual((result.outcome, result.error, result.frame), ("accepted", None, None))
                self.assertIsNone(snapshot.quarantine)
                self.assertTrue(snapshot.reconciliation.cleared_by_relaxation)
                self.assertFalse(snapshot.reconciliation.qualifies(pending))
                self.assertTrue(snapshot.dispatches[-1].cleared_by_relaxation)
                self.assertIsNone(adapter.read_frame()["frame"])
                self.assertEqual(len(model.commands), 1)
            finally:
                transport.finish.set()
                self.assertTrue(transport._exchange.done.wait(2))
                bridge.close()


class HueRuntimeConstructionTests(unittest.TestCase):
    def row(self, temporary, *, binding=None):
        model = HueBridgeFake()
        return SimpleNamespace(public=SimpleNamespace(adapter=AdapterConfig("area", "hue")),
            endpoint=SimpleNamespace(address="127.0.0.1", port=443),
            credential=SimpleNamespace(path=Path(temporary) / "authority"),
            options=dict(bridge_id=HueTLSFake.bridge_id, bridge_mac=HueTLSFake.bridge_mac,
                         binding=asdict(binding or model.binding), recovery_directory=temporary))

    def test_raw_rows_and_runtime_context_share_one_inert_bridge_for_disjoint_areas(self):
        with tempfile.TemporaryDirectory(prefix="hue-v2-runtime-") as temporary:
            model = HueBridgeFake()
            row = self.row(temporary)
            row.public.adapter = replace(row.public.adapter, credential_owner="area")
            closers, foreign = [], []
            construction = SimpleNamespace(row=row, clock=model.clock, register_close=closers.append,
                                           on_foreign=foreign.append)
            with patch("service.adapters.hue._runtime_credentials", side_effect=AssertionError("construction read")), \
                    patch("socket.create_connection", side_effect=AssertionError("construction connected")):
                first = build_runtime_adapter(construction)
                other = self.row(temporary, binding=model.add_disjoint_area())
                other.public.adapter = replace(other.public.adapter, light="second-area", credential_owner="area")
                second = build_runtime_adapter(other)
                self.assertIs(first.bridge, second.bridge)
                self.assertIs(first.config, row.public.adapter)
                self.assertIs(second.config, other.public.adapter)
                self.assertIsInstance(first, Adapter)
                self.assertFalse(first.pairing_status())
                self.assertEqual(list(Path(temporary).iterdir()), [])
                owned = first.snapshot().generation
                first.cancel()
                self.assertEqual(foreign, [owned])
                self.assertEqual(len(closers), 1)
                closers[0]()
                self.assertEqual(first.set_power(False).error, "deadline-exceeded")

    def test_inline_authority_unknown_options_and_duplicate_outputs_are_refused(self):
        from service.adapters.base import AdapterError
        with tempfile.TemporaryDirectory(prefix="hue-v2-runtime-") as temporary:
            row = self.row(temporary)
            row.options["application_key"] = "synthetic-test-only"
            with self.assertRaises(AdapterError) as caught:
                build_runtime_adapter(row)
            self.assertEqual(caught.exception.word, "bad-request")
            del row.options["application_key"]
            for identity in ("bridge_id", "bridge_mac"):
                invalid = deepcopy(row)
                invalid.options[identity] = None
                with self.assertRaises(AdapterError) as caught:
                    build_runtime_adapter(invalid)
                self.assertEqual(caught.exception.word, "bad-request")
            adapter = build_runtime_adapter(row)
            try:
                with self.assertRaises(AdapterError) as caught:
                    build_runtime_adapter(row)
                self.assertEqual(caught.exception.word, "bad-request")
            finally:
                adapter.close()

    def test_private_authority_reader_checks_custody_and_never_follows_links(self):
        with tempfile.TemporaryDirectory(prefix="hue-v2-authority-") as temporary:
            directory = Path(temporary).resolve()
            os.chmod(directory, 0o700)
            path = directory / "authority"
            path.write_text('{"application_key":"synthetic-test-only","client_key":"' + "00" * 16 + '"}')
            os.chmod(path, 0o600)
            self.assertIsNotNone(_runtime_credentials(str(path)))
            os.chmod(path, 0o644)
            self.assertIsNone(_runtime_credentials(str(path)))
            os.chmod(path, 0o600)
            link = directory / "link"
            link.symlink_to(path)
            self.assertIsNone(_runtime_credentials(str(link)))
            os.chmod(directory, 0o755)
            self.assertIsNone(_runtime_credentials(str(path)))


if __name__ == "__main__":
    unittest.main()
