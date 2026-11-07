"""Opt-in asynchronous fact-index wiring regressions (temporary DBs only)."""
from __future__ import annotations

import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest import mock

from fact_index_runtime import FactIndexRuntime
from fact_evidence_index import FactEvidenceIndex
from memory_store import MemoryStore
from pipeline import ProcessingPipeline, _normalize_config
from tests.test_pipeline import FakeAgent, FakeLaya, FakeReply, miss_route


class FactIndexRuntimeIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.source_path = os.path.join(self.tmp.name, "source.db")
        self.sidecar_path = self.source_path + ".facts.db"
        self.store = MemoryStore(self.source_path)

    def tearDown(self):
        if getattr(self, "pipeline", None):
            self.pipeline.close_fact_index(timeout=2)
        self.store.close()
        self.tmp.cleanup()

    def _wait_ready(self, index):
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            if index.status().get("status") == "ready":
                return
            if index.status().get("status") == "error":
                self.fail(f"index failed: {index.status()}")
            time.sleep(.01)
        self.fail(f"index startup timed out: {index.status()}")

    def _pipeline(self, enabled=True):
        self.pipeline = ProcessingPipeline(
            self.store, laya=FakeLaya(route_result=miss_route()), reply=FakeReply(), agent=FakeAgent(),
            config={"memory": {"fact_index_enabled": enabled,
                                "fact_index_path": self.sidecar_path,
                                "fact_index_query_timeout_ms": 500},
                    "pipeline": {"action_templates_enabled": False}},
        )
        return self.pipeline

    def _saved_exact_birthday(self):
        self.store.ensure_path(["personal"])
        memory_id = self.store.create_memory(
            "personal", "生日", keywords="我的生日是哪天", reply_text="你的生日是 2 月 19 日。")
        return memory_id

    def test_config_is_strict_and_bounds_worker_options(self):
        config = _normalize_config({"memory": {"fact_index_enabled": "false",
                                                "fact_index_query_timeout_ms": 9999,
                                                "fact_index_queue_size": 0}})["memory"]
        self.assertFalse(config["fact_index_enabled"])
        self.assertEqual(config["fact_index_query_timeout_ms"], 500)
        self.assertEqual(config["fact_index_queue_size"], 1)

    def test_default_path_uses_canonical_source_and_memory_is_in_memory(self):
        original_cwd = os.getcwd()
        other_cwd = Path(self.tmp.name) / "other"
        other_cwd.mkdir()
        relative_dir = Path(self.tmp.name) / "relative"
        relative_dir.mkdir()
        try:
            os.chdir(relative_dir)
            relative_store = MemoryStore("source.db")
            canonical_path = relative_store.conversation_source_identity() + ".facts.db"
            os.chdir(other_cwd)
            relative_pipeline = ProcessingPipeline(
                relative_store, config={"memory": {"fact_index_enabled": True}},
                laya=FakeLaya(route_result=miss_route()), reply=FakeReply(), agent=FakeAgent())
            try:
                self.assertEqual(relative_pipeline._fact_index.path, canonical_path)
            finally:
                relative_pipeline.close_fact_index(timeout=2)
                relative_store.close()
        finally:
            os.chdir(original_cwd)
        pipeline = ProcessingPipeline(
            self.store, config={"memory": {"fact_index_enabled": True}},
            laya=FakeLaya(route_result=miss_route()), reply=FakeReply(), agent=FakeAgent())
        self.pipeline = pipeline
        self.assertEqual(pipeline._fact_index.path,
                         self.store.conversation_source_identity() + ".facts.db")
        pipeline.close_fact_index(timeout=2)
        self.pipeline = None

        memory_store = MemoryStore(":memory:")
        memory_pipeline = ProcessingPipeline(
            memory_store, config={"memory": {"fact_index_enabled": True}},
            laya=FakeLaya(route_result=miss_route()), reply=FakeReply(), agent=FakeAgent())
        try:
            self.assertEqual(memory_pipeline._fact_index.path, ":memory:")
            memory_pipeline.close_fact_index(timeout=2)
        finally:
            memory_pipeline.close_fact_index(timeout=2)
            memory_store.close()

    def test_close_timeout_retains_index_handle_for_retry(self):
        pipeline = self._pipeline()
        class IndexStub:
            should_fail = True
            def close(self, timeout):
                if self.should_fail:
                    raise TimeoutError("still active")
        stub = IndexStub()
        real_index = pipeline._fact_index
        real_index.close(2)
        pipeline._fact_index = stub
        with self.assertRaises(TimeoutError):
            pipeline.close_fact_index(timeout=.01)
        self.assertIs(pipeline._fact_index, stub)
        stub.should_fail = False
        pipeline.close_fact_index(timeout=.01)
        self.assertIsNone(pipeline._fact_index)

    def test_incremental_fact_recall_and_current_turn_exclusion(self):
        pipeline = self._pipeline()
        index = pipeline._fact_index
        self._wait_ready(index)
        self.store.append_turn("user", "我的生日是 3 月 2 日。")
        # The user-turn append path emits a nonblocking change hint.
        index.notify_change()
        result = pipeline.process("我生日是哪天？")
        self.assertTrue(result.hit)
        self.assertEqual(result.route_path, "conversation/facts")
        self.assertEqual(result.metrics["fact_index"]["state"], "ready")
        self.assertFalse(result.metrics["fact_index"]["fallback"])
        self.assertIn("3 月 2 日", pipeline._reply.calls[0]["memory"]["reply_text"])
        current_id = self.store.recent_user_turns(limit=1)[0]["id"]
        self.assertNotIn(current_id, pipeline._reply.calls[0]["memory"]["source_turn_ids"])

    def test_incremental_correction_replaces_old_fact(self):
        pipeline = self._pipeline()
        index = pipeline._fact_index
        self._wait_ready(index)
        self.store.append_turn("user", "我的生日是 3 月 2 日。")
        first = pipeline.process("我生日是哪天？")
        self.assertTrue(first.hit)
        self.store.append_turn("user", "更正一下，我的生日是 5 月 6 日。")
        second = pipeline.process("我生日是哪天？")
        self.assertTrue(second.hit)
        self.assertIn("5 月 6 日", pipeline._reply.calls[-1]["memory"]["reply_text"])
        self.assertNotIn("3 月 2 日", pipeline._reply.calls[-1]["memory"]["reply_text"])

    def test_cancelled_index_lookup_and_error_fall_back_without_losing_fact(self):
        pipeline = self._pipeline()
        self._wait_ready(pipeline._fact_index)
        self.store.append_turn("user", "我的生日是 3 月 2 日。")
        cancelled = threading.Event()
        cancelled.set()
        fact, metadata = pipeline._fact_index.recall("我生日是哪天？", cancel_event=cancelled)
        self.assertIsNone(fact)
        self.assertEqual(metadata["status"], "cancelled")

        with mock.patch.object(pipeline._fact_index, "recall", side_effect=RuntimeError("ignored detail")):
            result = pipeline.process("我生日是哪天？")
        self.assertTrue(result.hit)
        self.assertIn("3 月 2 日", pipeline._reply.calls[-1]["memory"]["reply_text"])
        self.assertTrue(result.metrics["fact_index"]["fallback"])
        self.assertEqual(result.metrics["fact_index"]["error"], "RuntimeError")

    def test_query_timeout_metadata_survives_ready_worker_status(self):
        pipeline = self._pipeline()
        with mock.patch.object(pipeline._fact_index, "recall",
                               return_value=(None, {"status": "timeout", "state": "timeout",
                                                   "watermark": 17, "source_watermark": 20})), \
             mock.patch.object(pipeline._fact_index, "status",
                               return_value={"status": "ready", "watermark": 20,
                                             "source_watermark": 20, "queue_size": 0}):
            result = pipeline.process("我生日是哪天？")
        fact_status = result.metrics["fact_index"]
        self.assertEqual(fact_status["status"], "timeout")
        self.assertEqual(fact_status["state"], "timeout")
        self.assertEqual(fact_status["worker_status"], "ready")
        self.assertFalse(fact_status["ready"])
        self.assertTrue(fact_status["worker_ready"])
        self.assertEqual(fact_status["watermark"], 17)

    def test_non_fact_chat_and_template_action_skip_index_query(self):
        pipeline = ProcessingPipeline(
            self.store, laya=FakeLaya(route_result=miss_route()), reply=FakeReply(), agent=FakeAgent(),
            config={"memory": {"fact_index_enabled": True,
                                "fact_index_path": self.sidecar_path},
                    "pipeline": {"action_templates_enabled": True}},
        )
        self.pipeline = pipeline
        with mock.patch.object(pipeline._fact_index, "recall", wraps=pipeline._fact_index.recall) as recall:
            chat = pipeline.process("今天天气怎么样？")
            action = pipeline.process("摇摇头")
        self.assertEqual(recall.call_count, 0)
        self.assertEqual(chat.metrics["fact_index"]["status"], "skipped")
        self.assertEqual(action.route_reason, "action_template_ready")
        self.assertEqual(action.metrics["fact_index"]["status"], "skipped")

    def test_retracted_older_fact_blocks_saved_exact_cache(self):
        memory_id = self._saved_exact_birthday()
        self.store.append_turn("user", "我的生日是2月19日")
        for number in range(700):
            self.store.append_turn("user", f"普通噪声对话第{number}句")
        self.store.append_turn("user", "我的生日不是2月19日")
        pipeline = self._pipeline()
        self._wait_ready(pipeline._fact_index)
        before = self.store.get_memory(memory_id)["hit_count"]
        result = pipeline.process("我的生日是哪天？")
        self.assertFalse(result.hit)
        self.assertEqual(result.route_reason, "fact_evidence_retracted")
        self.assertIsNone(result.memory_id)
        self.assertIsNone(result.action)
        self.assertIsNone(result.expression)
        self.assertIn("无法确认", result.reply_text)
        self.assertEqual(self.store.get_memory(memory_id)["hit_count"], before)
        self.assertEqual(result.metrics["fact_index"]["evidence_state"], "retracted")

    def test_uncertainty_and_later_reaffirmation_have_correct_precedence(self):
        self._saved_exact_birthday()
        self.store.append_turn("user", "我的生日是2月19日")
        for number in range(650):
            self.store.append_turn("user", f"较早普通对话第{number}句")
        self.store.append_turn("user", "我记不清我的生日了")
        pipeline = self._pipeline()
        self._wait_ready(pipeline._fact_index)
        blocked = pipeline.process("我的生日是哪天？")
        self.assertEqual(blocked.route_reason, "fact_evidence_retracted")
        self.assertFalse(blocked.hit)

        self.store.append_turn("user", "更正一下，我的生日是3月3日")
        reaffirmed = pipeline.process("我的生日是哪天？")
        self.assertTrue(reaffirmed.hit)
        self.assertEqual(reaffirmed.route_path, "conversation/facts")
        self.assertIn("3月3日", pipeline._reply.calls[-1]["memory"]["reply_text"])

    def test_valid_other_preference_is_kept_when_a_different_preference_is_revoked(self):
        pipeline = self._pipeline()
        self._wait_ready(pipeline._fact_index)
        self.store.append_turn("user", "我喜欢喝咖啡")
        self.store.append_turn("user", "我还喜欢喝绿茶")
        self.store.append_turn("user", "我不喜欢绿茶")
        result = pipeline.process("我喜欢喝什么？")
        self.assertTrue(result.hit)
        self.assertEqual(result.route_path, "conversation/facts")
        self.assertIn("咖啡", pipeline._reply.calls[-1]["memory"]["reply_text"])

    def test_disabled_legacy_window_honors_recent_retraction(self):
        self._saved_exact_birthday()
        self.store.append_turn("user", "我的生日是2月19日")
        self.store.append_turn("user", "我的生日不是2月19日")
        pipeline = self._pipeline(enabled=False)
        result = pipeline.process("我的生日是哪天？")
        self.assertFalse(result.hit)
        self.assertEqual(result.route_reason, "fact_evidence_retracted")
        self.assertIsNone(result.memory_id)

    def test_disabled_has_no_sidecar_worker_and_legacy_still_serves_fact(self):
        self.store.append_turn("user", "我的生日是 3 月 2 日。")
        pipeline = self._pipeline(enabled=False)
        result = pipeline.process("我生日是哪天？")
        self.assertTrue(result.hit)
        self.assertEqual(result.route_path, "conversation/facts")
        self.assertFalse(os.path.exists(self.sidecar_path))
        self.assertEqual(result.metrics["fact_index"]["state"], "disabled")

    def test_early_startup_recall_falls_back_and_close_keeps_source_available(self):
        entered, release = __import__("threading").Event(), __import__("threading").Event()
        original_rebuild = FactEvidenceIndex.rebuild
        def slow_rebuild(index, *args, **kwargs):
            entered.set()
            release.wait(2)
            return original_rebuild(index, *args, **kwargs)
        with mock.patch.object(FactEvidenceIndex, "rebuild", slow_rebuild):
            pipeline = self._pipeline()
            self.assertTrue(entered.wait(1))
            self.store.append_turn("user", "我的生日是 3 月 2 日。")
            result = pipeline.process("我生日是哪天？")
            release.set()
        self.assertTrue(result.hit)
        self.assertEqual(result.route_path, "conversation/facts")
        self.assertTrue(result.metrics["fact_index"]["fallback"])
        pipeline.close_fact_index(timeout=2)
        self.assertIsNone(pipeline._fact_index)
        self.store.stats()  # worker shutdown must not close the source store


if __name__ == "__main__":
    unittest.main()
