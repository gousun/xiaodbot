import threading
import unittest

from app_runtime import AppRuntime


class QuickPipeline:
    def process(self, text, **_kwargs):
        return {"reply_text": text, "metrics": {}}


class GatedPipeline:
    def __init__(self):
        self.entered = threading.Event()
        self.release = threading.Event()

    def process(self, text, **_kwargs):
        self.entered.set()
        self.release.wait(2)
        return {"reply_text": text, "metrics": {}}


class ActionFeedbackRuntimeTests(unittest.TestCase):
    def test_whitelist_and_snapshot_round_trip(self):
        runtime = AppRuntime(QuickPipeline())
        try:
            turn_id = runtime.submit("动作反馈")
            self.assertIsNotNone(runtime.wait_foreground(turn_id, 2))
            runtime.emit("action.ready", turn_id, {"action_feedback": {
                "status": "ready", "text": "方案已准备", "extra": "must not persist"}})
            snapshot = next(row for row in runtime.turns() if row["turn_id"] == turn_id)
            expected = {"status": "ready", "text": "方案已准备"}
            self.assertEqual(snapshot["metrics"]["action_feedback"], expected)
            self.assertEqual(snapshot["result"]["metrics"]["action_feedback"], expected)

            # A completion error without structured feedback cannot establish
            # whether a candidate was dispatched; preserve the prior status.
            runtime.emit("action.complete", turn_id, {"status": "failed", "error": "timeout"})
            snapshot = next(row for row in runtime.turns() if row["turn_id"] == turn_id)
            self.assertEqual(snapshot["metrics"]["action_feedback"], expected)

            runtime.emit("action.complete", turn_id, {"action_feedback": {
                "status": "failed", "text": "后台处理失败"}})
            snapshot = next(row for row in runtime.turns() if row["turn_id"] == turn_id)
            self.assertEqual(snapshot["metrics"]["action_feedback"], {
                "status": "failed", "text": "后台处理失败"})
            # Untrusted status/value types and unsupported fields are ignored.
            runtime.emit("action.complete", turn_id, {"action_feedback": {
                "status": "done", "text": "not in the contract"}})
            runtime.emit("action.complete", turn_id, {"action_feedback": {
                "status": "refused", "text": 12}})
            snapshot = next(row for row in runtime.turns() if row["turn_id"] == turn_id)
            self.assertEqual(snapshot["metrics"]["action_feedback"], {
                "status": "failed", "text": "后台处理失败"})
        finally:
            runtime.close()

    def test_cancelled_turn_suppresses_late_feedback(self):
        pipeline = GatedPipeline()
        runtime = AppRuntime(pipeline)
        try:
            turn_id = runtime.submit("准备动作但稍后取消")
            self.assertTrue(pipeline.entered.wait(1))
            self.assertTrue(runtime.cancel(turn_id))
            event = runtime.emit("action.complete", turn_id, {"action_feedback": {
                "status": "failed", "text": "迟到的后台异常"}})
            self.assertTrue(event["suppressed"])
            snapshot = next(row for row in runtime.turns() if row["turn_id"] == turn_id)
            self.assertEqual(snapshot["status"], "cancelled")
            self.assertNotIn("action_feedback", snapshot["metrics"])
        finally:
            pipeline.release.set()
            runtime.close()


if __name__ == "__main__":
    unittest.main()
