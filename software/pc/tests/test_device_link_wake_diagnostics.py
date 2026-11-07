from __future__ import annotations

import math
import unittest

from device_link import DeviceLink


class WakeDiagnosticsWhitelistTests(unittest.TestCase):
    def setUp(self):
        self.link = DeviceLink()

    def telemetry(self, wake_diagnostics):
        self.link._handle_device_message({
            "type": "device.status",
            "proto": 1,
            "wake_diagnostics": wake_diagnostics,
        })
        return self.link._device["telemetry"]["wake_diagnostics"]

    def test_last_detected_fields_accept_bounded_values_and_u64_timing(self):
        safe = self.telemetry({
            "ready": False,
            "last_detected_count": (1 << 64) - 1,
            "last_detected_uptime_ms": 1 << 40,
            "last_detected_id": 2,
            "last_detected_phrase_id": 399,
            "last_detected_probability": 0.246,
            "last_detected_num": 5,
            "raw_string": "must not be retained",
        })

        self.assertEqual(safe["last_detected_count"], (1 << 64) - 1)
        self.assertEqual(safe["last_detected_uptime_ms"], 1 << 40)
        self.assertEqual(safe["last_detected_id"], 2)
        self.assertEqual(safe["last_detected_phrase_id"], 399)
        self.assertEqual(safe["last_detected_probability"], 0.246)
        self.assertEqual(safe["last_detected_num"], 5)
        self.assertNotIn("raw_string", safe)

    def test_invalid_last_detected_values_are_dropped(self):
        safe = self.telemetry({
            "ready": False,
            "last_detected_count": -1,
            "last_detected_uptime_ms": -1,
            "last_detected_id": 32768,
            "last_detected_phrase_id": 400,
            "last_detected_probability": math.nan,
            "last_detected_num": 6,
        })

        for key in (
            "last_detected_count", "last_detected_uptime_ms", "last_detected_id",
            "last_detected_phrase_id", "last_detected_probability", "last_detected_num",
        ):
            self.assertNotIn(key, safe)

    def test_bool_is_not_accepted_as_numeric_diagnostic(self):
        safe = self.telemetry({
            "ready": False,
            "last_detected_count": True,
            "last_detected_id": False,
            "last_detected_probability": True,
            "last_detected_num": True,
        })

        for key in ("last_detected_count", "last_detected_id",
                    "last_detected_probability", "last_detected_num"):
            self.assertNotIn(key, safe)

    def test_huge_integer_probabilities_are_dropped_without_overflow(self):
        safe = self.telemetry({
            "ready": False,
            "last_detected_probability": 10**10000,
            "candidate_probability": -(10**10000),
        })

        self.assertNotIn("last_detected_probability", safe)
        self.assertNotIn("candidate_probability", safe)


if __name__ == "__main__":
    unittest.main()
