"""Focused tests for web-search and local-context settings in the UI API."""

from __future__ import annotations

import json
import os
import tempfile
import unittest

from ui_server import ApiRouter


class WebSearchSettingsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "config.json")
        self.config = {
            "llm": {"api_key": "secret-key-value", "model": "runtime-model"},
            "web_search": {"enabled": False, "count": 3, "timeout": 8},
            "local_context": {
                "city": "", "timezone": "", "network_location_enabled": False,
                "location_refresh_sec": 3600,
            },
        }
        self._write()
        self.ctx = {"config_path": self.path, "config": self.config}
        self.router = ApiRouter()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _write(self) -> None:
        with open(self.path, "w", encoding="utf-8") as stream:
            json.dump(self.config, stream)

    def _post(self, payload):
        return self.router.handle(
            "POST", "/api/config", {},
            json.dumps(payload, allow_nan=True).encode("utf-8"), self.ctx,
        )

    def _read(self):
        with open(self.path, "r", encoding="utf-8") as stream:
            return json.load(stream)

    def test_saves_supported_settings_and_keeps_restart_contract(self):
        status, result = self._post({
            "web_search": {"enabled": True, "count": 5, "timeout": 2.5},
            "local_context": {
                "city": "上海", "timezone": "Asia/Shanghai",
                "network_location_enabled": True, "location_refresh_sec": 7200,
            },
        })
        self.assertEqual(status, 200)
        self.assertTrue(result["saved"])
        self.assertTrue(result["restart_required"])
        self.assertFalse(result["applied"])
        saved = self._read()
        self.assertEqual(saved["web_search"], {"enabled": True, "count": 5, "timeout": 2.5})
        self.assertEqual(saved["local_context"]["city"], "上海")
        self.assertEqual(saved["local_context"]["timezone"], "Asia/Shanghai")
        self.assertEqual(saved["local_context"]["location_refresh_sec"], 7200)

    def test_empty_manual_city_and_timezone_can_be_cleared(self):
        self.config["local_context"].update(city="上海", timezone="Asia/Shanghai")
        self._write()
        status, _ = self._post({"local_context": {"city": "", "timezone": ""}})
        self.assertEqual(status, 200)
        self.assertEqual(self._read()["local_context"]["city"], "")
        self.assertEqual(self._read()["local_context"]["timezone"], "")

    def test_rejects_invalid_types_ranges_and_nonfinite_numbers(self):
        invalid = [
            {"web_search": {"enabled": 1}},
            {"web_search": {"count": True}},
            {"web_search": {"count": 6}},
            {"web_search": {"timeout": float("inf")}},
            {"web_search": {"timeout": 0.1}},
            {"local_context": {"network_location_enabled": "true"}},
            {"local_context": {"timezone": "Not/AZone"}},
            {"local_context": {"city": "x" * 101}},
            {"local_context": {"location_refresh_sec": 59}},
            {"local_context": {"location_refresh_sec": True}},
        ]
        for payload in invalid:
            with self.subTest(payload=payload):
                status, response = self._post(payload)
                self.assertEqual(status, 400, response)
                self.assertEqual(self._read(), self.config)

    def test_config_get_masks_keys_and_state_reports_runtime_settings_safely(self):
        status, config_response = self.router.handle("GET", "/api/config", {}, None, self.ctx)
        self.assertEqual(status, 200)
        encoded = json.dumps(config_response)
        self.assertNotIn("secret-key-value", encoded)
        self.assertEqual(config_response["config"]["llm"]["api_key"], "secr…alue")

        status, state = self.router.handle("GET", "/api/state", {}, None, self.ctx)
        self.assertEqual(status, 200)
        self.assertEqual(state["web_search"], {"enabled": False, "count": 3, "timeout": 8})
        self.assertIn("local_context", state)
        context = state["local_context"]
        self.assertEqual(context["location_status"], "disabled")
        self.assertNotIn("ip", json.dumps(context).lower())
        self.assertNotIn("latitude", context)
        self.assertNotIn("longitude", context)


if __name__ == "__main__":
    unittest.main()
