"""Acceptance tests for cancellation, late candidates and event cursors."""
from __future__ import annotations

import dataclasses
import threading
import unittest

from app_runtime import AppRuntime


@dataclasses.dataclass
class Result:
    reply_text: str
    metrics: dict


class LateProviderPipeline:
    def __init__(self):
        self.entered = threading.Event()
        self.release = threading.Event()
        self.calls = []
        self.late_emit_result = None

    def process(self, text, **kwargs):
        self.calls.append((text, kwargs["turn_id"]))
        if text == "old provider call":
            self.entered.set()
            self.release.wait(3)
            self.late_emit_result = kwargs["emit"]("action.ready", {
                "status": "ready",
                "action": {"name": "stale-candidate", "keyframes": []},
            })
            return Result("late old response", {"total_ms": 1})
        kwargs["emit"]("action.ready", {
            "status": "ready",
            "action": {"name": "new-candidate", "keyframes": []},
        })
        return Result("new response", {"total_ms": 1})

    def process_stop_result(self, text):
        return {"reply_text": "stopped", "metrics": {}}


class RuntimeLateEventAcceptanceTests(unittest.TestCase):
    def _exercise(self, *, typed_stop):
        pipeline = LateProviderPipeline()
        runtime = AppRuntime(pipeline)
        try:
            old_id = runtime.submit("old provider call")
            self.assertTrue(pipeline.entered.wait(1))
            if typed_stop:
                stop_id = runtime.submit("停下")
                self.assertEqual(runtime.wait_turn(stop_id, .2)["status"], "done")
            else:
                self.assertTrue(runtime.cancel(old_id))
            self.assertEqual(runtime.turn_status(old_id), "cancelled")

            new_id = runtime.submit("new turn")
            pipeline.release.set()
            new_row = runtime.wait_turn(new_id, 2)
            self.assertEqual(new_row["status"], "done")
            self.assertEqual(pipeline.calls, [("old provider call", old_id), ("new turn", new_id)])
            self.assertTrue(pipeline.late_emit_result["suppressed"])

            events, _stale = runtime.events_after(0)
            self.assertFalse(any(e["type"] == "action.ready" and e.get("turn_id") == old_id
                                 for e in events))
            new_candidates = [e for e in events if e["type"] == "action.ready"
                              and e.get("turn_id") == new_id]
            self.assertEqual(len(new_candidates), 1)
            self.assertEqual(new_candidates[0]["data"]["action"]["name"], "new-candidate")

            ids = [int(e["id"]) for e in events]
            self.assertEqual(ids, sorted(set(ids)))
            replay, _ = runtime.events_after(ids[-1], timeout=0)
            self.assertEqual(replay, [])
        finally:
            pipeline.release.set()
            runtime.close()

    def test_cancelled_blocked_provider_cannot_publish_candidate_then_new_turn_runs(self):
        self._exercise(typed_stop=False)

    def test_stop_cancels_blocked_provider_and_runtime_accepts_next_turn(self):
        self._exercise(typed_stop=True)


if __name__ == "__main__":
    unittest.main()
