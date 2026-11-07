"""Unit coverage for runtime event epochs and future-cursor resync."""
from __future__ import annotations

import dataclasses
import time
import unittest

from app_runtime import AppRuntime


@dataclasses.dataclass
class Result:
    reply_text: str
    metrics: dict


class Pipeline:
    def process(self, text, **kwargs):
        return Result(text, {})


class RuntimeStreamEpochTests(unittest.TestCase):
    def test_each_runtime_has_an_epoch_and_events_carry_it(self):
        first = AppRuntime(Pipeline())
        second = AppRuntime(Pipeline())
        try:
            event_a = first.emit("test.event")
            event_b = second.emit("test.event")
            self.assertTrue(event_a["stream_id"])
            self.assertTrue(event_b["stream_id"])
            self.assertNotEqual(event_a["stream_id"], event_b["stream_id"])
            self.assertEqual(first.events_after(0)[0][0]["stream_id"], event_a["stream_id"])
        finally:
            first.close()
            second.close()

    def test_future_cursor_returns_resync_without_waiting(self):
        runtime = AppRuntime(Pipeline())
        try:
            started = time.monotonic()
            events, stale = runtime.events_after(17, timeout=.5)
            elapsed = time.monotonic() - started
            self.assertTrue(stale)
            self.assertLess(elapsed, .2)
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0]["type"], "resync")
            self.assertEqual(events[0]["id"], 0)
            self.assertEqual(events[0]["stream_id"], runtime._stream_id)
        finally:
            runtime.close()

    def test_expired_journal_resync_includes_current_epoch(self):
        runtime = AppRuntime(Pipeline(), journal_size=1)
        try:
            runtime.emit("one")
            runtime.emit("two")
            events, stale = runtime.events_after(0)
            self.assertTrue(stale)
            self.assertEqual(events[0]["type"], "resync")
            self.assertEqual(events[0]["id"], 2)
            self.assertEqual(events[0]["stream_id"], runtime._stream_id)
        finally:
            runtime.close()


if __name__ == "__main__":
    unittest.main()
