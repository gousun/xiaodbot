import json
import tempfile
import unittest
from argparse import Namespace
from pathlib import Path
from unittest.mock import patch

import app_runtime
import benchmark_optimization as benchmark
import memory_store
import run_robot


class _Store:
    def __init__(self, **_kwargs):
        self.closed = False

    def close(self):
        self.closed = True


class _FakeRuntime:
    mode = "done"

    def __init__(self, _pipeline):
        self.turn_id = "fake-turn"
        self.status = "done" if self.mode == "done" else "running"
        self.closed = False

    def submit(self, _text, **_kwargs):
        return self.turn_id

    def events_after(self, _cursor, timeout=0):
        return [], False

    def turns(self, _limit):
        result = {"reply_text": "测试完成", "metrics": {}} if self.status == "done" else None
        return [{"turn_id": self.turn_id, "status": self.status, "result": result, "error": None}]

    def cancel(self, _turn_id):
        self.status = "cancelled"
        return True

    def stop(self):
        pass

    def close(self, timeout=5):
        self.closed = True


class BenchmarkDeadlineTests(unittest.TestCase):
    def _run_fake(self, mode):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "isolated.sqlite3"
            outdir = root / "output"
            outdir.mkdir()
            _FakeRuntime.mode = mode
            args = Namespace(seed_db=None, limit=1, ground_truth_ids=None,
                             timeout=0, cancel_grace=0, run_metadata={})
            with patch.object(benchmark, "make_isolated_db", return_value=db_path), \
                 patch.object(app_runtime, "AppRuntime", _FakeRuntime), \
                 patch.object(memory_store, "MemoryStore", _Store), \
                 patch.object(run_robot, "build_context", return_value={"pipeline": object()}):
                _, summary_path = benchmark.run_api(args, [{"text": "你好"}], {}, root / "config.json", outdir)
            row = json.loads((outdir / "benchmark_turns.jsonl").read_text().strip())
            summary = json.loads(summary_path.read_text())
            return row, summary

    def test_final_snapshot_rescues_a_turn_ready_at_deadline_check(self):
        row, summary = self._run_fake("done")
        self.assertEqual(row["status"], "done")
        self.assertFalse(row["timeout"])
        self.assertIsNotNone(row["total_ms"])
        self.assertEqual(summary["latency_ms"]["total_ms"]["count"], 1)

    def test_real_timeout_excludes_cancel_drain_from_turn_total(self):
        row, summary = self._run_fake("running")
        self.assertEqual(row["status"], "timeout")
        self.assertTrue(row["timeout"])
        self.assertIsNone(row["total_ms"])
        self.assertIsNotNone(row["timeout_elapsed_ms"])
        self.assertIsNotNone(row["cancel_drain_ms"])
        self.assertEqual(summary["latency_ms"]["total_ms"]["count"], 0)
        self.assertEqual(summary["timeouts"]["count"], 1)

    def test_failed_runtime_close_does_not_close_store(self):
        class UnstoppedRuntime:
            def close(self, timeout=5):
                raise TimeoutError("worker still alive")

        store = _Store()
        with self.assertRaises(TimeoutError):
            benchmark._close_runtime_and_store(UnstoppedRuntime(), store)
        self.assertFalse(store.closed)

    def test_reply_first_agent_metrics_unknown_and_sync_tokens_not_double_counted(self):
        reply_first = {
            "result": {"used_agent": False, "package": {"action_pending": True}},
            "event_types": ["action.pending"], "agent_metrics_status": "unavailable",
            "tokens": {"total_tokens": 12, "provider_attempts": 2,
                       "provider_successes": 1, "provider_failures": 1,
                       "provider_usage_known": 0, "provider_usage_unknown": 1,
                       "provider_local_failures": 0},
            "agent_tokens": {"provider_attempts": 1, "provider_successes": 0,
                             "provider_failures": 1, "provider_usage_known": 0,
                             "provider_usage_unknown": 1, "provider_local_failures": 0},
        }
        sync_agent = {
            "result": {"used_agent": True, "package": {"action_pending": False}},
            "event_types": [], "tokens": {"total_tokens": 20, "provider_attempts": 3,
                                            "provider_successes": 3, "provider_failures": 0,
                                            "provider_usage_known": 3, "provider_usage_unknown": 0,
                                            "provider_local_failures": 1},
            # A duplicate Agent metric on a sync path must not add to foreground usage.
            "agent_tokens": {"total_tokens": 200, "provider_attempts": 99,
                              "provider_successes": 99, "provider_failures": 0,
                              "provider_usage_known": 99, "provider_usage_unknown": 0,
                              "provider_local_failures": 99},
        }
        chat_only = {
            "result": {"used_agent": False, "package": {"action_pending": False}},
            "event_types": [], "tokens": {"total_tokens": 7, "provider_attempts": 0,
                                            "provider_successes": 0, "provider_failures": 0,
                                            "provider_usage_known": 0, "provider_usage_unknown": 0,
                                            "provider_local_failures": 0},
            "agent_tokens": None,
        }
        expected, background = benchmark._agent_expectation(reply_first)
        self.assertTrue(expected)
        self.assertTrue(background)
        self.assertEqual(benchmark._agent_metrics_status(expected, {}), "unavailable")
        expected, background = benchmark._agent_expectation(chat_only)
        self.assertFalse(expected)
        self.assertFalse(background)
        self.assertEqual(benchmark._agent_metrics_status(expected, {}), "not_used")

        summary = benchmark.summarize([reply_first, sync_agent, chat_only], {})
        self.assertEqual(summary["tokens"]["known_sum"], 39)
        self.assertEqual(summary["tokens"]["unknown_turns"], 1)
        self.assertEqual(summary["agent_metrics_unknown"], 1)
        self.assertEqual(summary["provider_metrics"]["provider_attempts"], 6)
        self.assertEqual(summary["provider_metrics"]["provider_failures"], 2)
        self.assertEqual(summary["provider_metrics"]["provider_usage_known"], 3)
        self.assertEqual(summary["provider_metrics"]["provider_usage_unknown"], 2)
        self.assertEqual(summary["provider_metrics"]["provider_local_failures"], 1)
        unobserved = benchmark.summarize([{"result": {}, "tokens": None}], {})
        self.assertIsNone(unobserved["provider_metrics"]["provider_attempts"])
        self.assertEqual(unobserved["provider_metrics"]["unobserved_scopes"], 1)

    def test_partial_provider_usage_keeps_known_tokens_and_marks_turn_unknown(self):
        row = {
            "result": {"used_agent": True, "package": {"action_pending": False}},
            "tokens": {"total_tokens": 10, "provider_attempts": 2,
                       "provider_successes": 2, "provider_failures": 0,
                       "provider_usage_known": 1, "provider_usage_unknown": 1,
                       "provider_local_failures": 0},
        }
        summary = benchmark.summarize([row], {})
        self.assertEqual(summary["tokens"]["known_sum"], 10)
        self.assertEqual(summary["tokens"]["unknown_turns"], 1)

    def test_action_diagnostics_are_counted_without_guessing_api_errors_from_reasons(self):
        refused = {"result": {}, "action_status": "refused",
                   "action_rejection_reason": "动作条件不满足"}
        missing = {"result": {}, "action_status": "failed",
                   "required_action_missing": True,
                   "action_rejections": [{"step": 2, "reason": "required action missing"}]}
        partial = {"result": {}, "action_status": "partial", "agent_status": "done"}
        provider = {"result": {}, "agent_status": "provider_error",
                    "agent_error": "LLMException: provider request failed"}
        arbitrary_error = {"result": {}, "agent_error": "opaque error text"}

        row = {"action_rejections": []}
        benchmark._record_action_event(row, "action.ready", {
            "action": None, "status": "refused", "reason": "动作条件不满足"})
        benchmark._record_action_event(row, "action.complete", {
            "action_status": "refused", "status": "finished", "agent_error": None,
            "action_rejection_reason": "动作条件不满足", "action_rejections": []})
        self.assertEqual(row["action_rejection_reason"], "动作条件不满足")
        self.assertEqual(row["action_status"], "refused")
        self.assertEqual(row["agent_status"], "finished")

        summary = benchmark.summarize([refused, missing, partial, provider, arbitrary_error], {})
        self.assertEqual(summary["action_outcomes"]["semantic_refused"], 1)
        self.assertEqual(summary["action_outcomes"]["failed_missing"], 1)
        self.assertEqual(summary["action_outcomes"]["partial"], 1)
        self.assertEqual(summary["action_outcomes"]["provider_error"], 1)
        self.assertNotIn("http_error", summary["action_outcomes"])
        self.assertEqual(summary["agent_error_classes"]["unclassified"], 2)
        self.assertEqual(summary["agent_statuses"]["done"], 1)

    def test_action_rejection_counter_is_numeric_final_count_and_not_double_counted(self):
        row = {}
        benchmark._record_action_event(row, "action.ready", {
            "action": None, "reason": "候选被拒", "action_status": "not_executed",
            "action_rejections": 2})
        benchmark._record_action_event(row, "action.complete", {
            "action_status": "not_executed", "status": "refused",
            "action_rejection_reason": "候选被拒", "action_rejections": 2})
        self.assertEqual(row["action_rejections"], 2)
        row["agent_status"] = "refused"
        summary = benchmark.summarize([row], {})
        self.assertEqual(summary["action_rejections"], {"turns": 1, "entries": 2})
        self.assertEqual(summary["action_outcomes"]["semantic_refused"], 1)

    def test_partial_step_exhaustion_and_action_ready_statuses_are_counted(self):
        row = {"agent_status": "partial", "steps_exhausted": True,
               "action_status": "not_executed", "action_rejections": 0}
        benchmark._record_action_event(row, "action.ready", {
            "action": None, "status": "partial", "reason": "达到动作步骤上限"})
        self.assertEqual(row["action_status"], "not_executed")
        self.assertEqual(row["agent_status"], "partial")
        summary = benchmark.summarize([row], {})
        self.assertEqual(summary["action_outcomes"]["partial"], 1)

    def test_generic_null_action_ready_reason_is_not_a_rejection(self):
        row = {}
        benchmark._record_action_event(row, "action.ready", {
            "action": None, "expression": "wave", "memory_id": 17,
            "status": "done", "action_status": "not_executed",
            "reason": "没有可执行的动作", "action_rejections": 0})
        self.assertNotIn("action_rejection_reason", row)
        summary = benchmark.summarize([row], {})
        self.assertEqual(summary["action_rejections"], {"turns": 0, "entries": 0})
        self.assertNotIn("semantic_refused", summary["action_outcomes"])

    def test_explicit_refusal_and_missing_requirement_are_independent(self):
        row = {}
        ready = {"action": None, "status": "refused", "action_status": "not_executed",
                 "required_action_missing": True, "reason": "必要动作缺失", "action_rejections": 2}
        benchmark._record_action_event(row, "action.ready", ready)
        benchmark._record_action_event(row, "action.complete", {
            **ready, "agent_status": "refused", "action_rejection_reason": "必要动作缺失"})
        self.assertEqual(row["action_rejections"], 2)
        summary = benchmark.summarize([row], {})
        self.assertEqual(summary["action_rejections"], {"turns": 1, "entries": 2})
        self.assertEqual(summary["action_outcomes"]["semantic_refused"], 1)
        self.assertEqual(summary["action_outcomes"]["failed_missing"], 1)

    def test_steps_exhaustion_is_not_a_provider_error_and_partial_ready_is_not_rejected(self):
        exhausted = {}
        benchmark._record_action_event(exhausted, "action.complete", {
            "status": "failed", "action_status": "not_executed", "steps_exhausted": True,
            "error": "steps_exhausted", "action_rejections": 4})
        partial = {}
        benchmark._record_action_event(partial, "action.ready", {
            "action": {"name": "wave"}, "status": "partial", "action_status": "ready",
            "steps_exhausted": True, "action_rejections": 0})
        benchmark._record_action_event(partial, "action.complete", {
            "status": "partial", "action_status": "ready", "steps_exhausted": True,
            "action_rejections": 0})
        summary = benchmark.summarize([exhausted, partial], {})
        self.assertEqual(exhausted["agent_status"], "failed")
        self.assertEqual(summary["action_rejections"], {"turns": 1, "entries": 4})
        self.assertNotIn("provider_error", summary["action_outcomes"])
        self.assertEqual(summary["action_outcomes"]["partial"], 1)
        self.assertEqual(summary["agent_errors"], 1)


if __name__ == "__main__":
    unittest.main()
