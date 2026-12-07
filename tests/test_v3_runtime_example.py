"""Construct the shipped runtime example with private temporary files, offline."""

import json
from pathlib import Path
import unittest
from unittest.mock import patch

from service import farbspiel, v3_runtime as v3
from service.adapters import home_assistant, lametric_sky
from service.adapters.home_assistant import HomeAssistantAdapter
from service.adapters.lametric_sky import LaMetricSkyAdapter
from service.adapters.pendant import PendantAdapter
from fakes.ha_fake import FakeHA, ImmediateBudget
from test_adapter_pendant import MQTT, Store
from test_v3_runtime import Clock, Files, light


class RuntimeExampleTests(unittest.TestCase):
    def example_config(self, *, ids=None, extra=()):
        files = Files()
        self.addCleanup(files.close)
        example = Path(__file__).resolve().parents[1] / "docs/v3-runtime.example.json"
        files.value = json.loads(example.read_text())
        if ids is not None:
            files.value["lights"] = [row for row in files.value["lights"] if row["id"] in ids]
        files.value["lights"].extend(extra)

        def private_path(value):
            # Relocate existing placeholders only; never supply an omitted key.
            relative = Path(value).relative_to("/path/to")
            directory = files.root
            for part in relative.parts[:-1]:
                directory /= part
                directory.mkdir(mode=0o700, exist_ok=True)
            return directory / relative.name

        for row in files.value["lights"]:
            for route in [row] + row.get("routes", []):
                if "credential_file" in route:
                    credential = private_path(route["credential_file"])
                    route["credential_file"] = str(credential)
                    if row["kind"] == "pendant":
                        credential.write_text("MQTT_USER=synthetic-user\nMQTT_PASS=synthetic-password\n")
                        credential.chmod(0o600)
            options = row.get("options", {})
            if "pendant_recovery_file" in options:
                recovery = private_path(options["pendant_recovery_file"])
                recovery.write_text("{}")
                recovery.chmod(0o600)
                options["pendant_recovery_file"] = str(recovery)

        for name in ("socket", "create_connection", "getaddrinfo"):
            self.enterContext(patch("socket." + name,
                                    side_effect=AssertionError("offline example boundary")))
        return files, files.config()  # load_config validates the real example schema.

    def test_example_constructs_and_closes_without_start_or_network(self):
        files, config = self.example_config()
        pendant_row = next(row for row in config.lights if row.public.adapter.light == "pendant")
        self.assertFalse(pendant_row.public.adapter.listed_only)
        self.assertEqual(pendant_row.endpoint, v3.Endpoint("127.0.0.1", 1883))
        self.assertNotIn("endpoint", files.value["lights"][0])
        self.assertNotIn("pendant_recovery_profile", pendant_row.options)

        runtime = v3.Runtime(config, producer=farbspiel)
        try:
            self.assertIsInstance(runtime.registry.get("pendant").adapter, PendantAdapter)
            sky = runtime.registry.get("sky").adapter
            self.assertIsInstance(sky, LaMetricSkyAdapter)
            self.assertEqual(sky.truth().state, "needs-secret")
            canvas = runtime.registry.get("canvas-via-ha")
            self.assertIsInstance(canvas.adapter, HomeAssistantAdapter)
            self.assertEqual(canvas.config.adapter.mode, "home-assistant")
            canvas_row = next(row for row in config.lights if row.public.adapter.light == "canvas-via-ha")
            self.assertEqual([route.route for route in canvas_row.routes], ["direct", "ha"])
            self.assertTrue(runtime.registry.get("strip-listed").config.adapter.listed_only)
            self.assertIsNone(runtime.scheduler.thread)
        finally:
            runtime.close()
        self.assertTrue(runtime.closed)
        self.assertEqual(runtime.shutdown_errors, 0)

    def test_missing_sky_secret_in_mixed_light_set_refuses_health_once_per_minute(self):
        files, config = self.example_config(
            ids=("pendant", "sky", "canvas-via-ha", "strip-listed"),
            extra=(light("hue-listed", "hue", listed=True, index=9),))
        clock = Clock()
        core = FakeHA(("light.reference_canvas",))
        core.clock = clock
        mqtt = MQTT(Store())
        # Keep the actual adapters, replacing only their device transports.
        # The absent Sky credential must refuse before its transport is called.
        with patch.object(home_assistant, "HAHTTPTransport", return_value=core), \
                patch.object(home_assistant, "HABudget", return_value=ImmediateBudget()), \
                patch.object(lametric_sky.HTTPSTransport, "run",
                             side_effect=AssertionError("Sky must refuse before transport")) as sky_io:
            runtime = v3.Runtime(config, producer=farbspiel, clock=clock)
            self.addCleanup(runtime.close)
            runtime.registry.get("pendant").adapter._mqtt_module = mqtt
            self.assertEqual(runtime.scheduler.ids, ("pendant", "canvas-via-ha", "sky"))
            self.assertIsInstance(runtime.registry.get("sky").adapter, LaMetricSkyAdapter)
            emissions = []
            with self.assertLogs(v3.LOGGER, level="WARNING") as logs:
                for second in range(121):
                    clock.now = second
                    before = len(logs.records)
                    for lid in runtime.scheduler.ids:
                        runtime.scheduler.work(lid)
                    emissions.extend((second, record.getMessage()) for record in logs.records[before:])
            self.assertEqual(emissions, [(second,
                "v3-scheduler-refused light=sky surface=health error=needs-secret")
                for second in (0, 60, 120)])
            self.assertEqual(runtime.scheduler.errors, 0)
            states = {row["id"]: row["state"] for row in runtime.api.status()["lights"]}
            self.assertEqual(states, {"pendant": "ready", "sky": "needs-secret",
                "canvas-via-ha": "ready", "strip-listed": "listed-only", "hue-listed": "listed-only"})
            self.assertTrue(mqtt.clients)
            self.assertTrue(core.reads)
            sky_io.assert_not_called()
            runtime.close()
        self.assertEqual(runtime.shutdown_errors, 0)
