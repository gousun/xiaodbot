from __future__ import annotations

import os
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from fact_evidence_index import FactEvidenceIndex
from fact_index_runtime import FactIndexRuntime
from fact_recall import recall_user_facts
from memory_store import MemoryStore


class FactIndexRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = MemoryStore(os.path.join(self.tmp.name, "source.sqlite3"))
        self.path = os.path.join(self.tmp.name, "facts.sqlite3")

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_worker_recalls_history_then_syncs_correction_and_revocation(self):
        early = self.store.append_turn("user", "我的生日是合成旧日期")
        for i in range(651):
            self.store.append_turn("user", f"普通聊天{i}")
        runtime = FactIndexRuntime(self.store, self.path, query_timeout_ms=2000)
        try:
            deadline = time.monotonic() + 5
            while runtime.status()["status"] == "starting" and time.monotonic() < deadline:
                time.sleep(.01)
            fact, meta = runtime.recall("我的生日是哪天？")
            self.assertEqual(fact["source_turn_ids"], [early])
            self.assertEqual(meta["status"], "ready")
            corrected = self.store.append_turn("user", "我的生日不是合成旧日期，而是合成新日期")
            self.assertTrue(runtime.notify_change())
            fact, _ = runtime.recall("我的生日是哪天？")
            self.assertEqual(fact["source_turn_ids"], [corrected])
            self.store.append_turn("user", "我不确定自己的生日")
            fact, _ = runtime.recall("我的生日是哪天？")
            self.assertIsNone(fact)
        finally:
            runtime.close(timeout=3)

    def test_slow_startup_times_out_and_cancelled_query_is_not_published(self):
        self.store.append_turn("user", "我的生日是合成日期")
        original = self.store.iter_user_conversation_rows
        entered = threading.Event()
        release = threading.Event()

        def slow(**kwargs):
            entered.set()
            release.wait(2)
            yield from original(**kwargs)

        self.store.iter_user_conversation_rows = slow
        runtime = FactIndexRuntime(self.store, self.path, query_timeout_ms=30)
        try:
            self.assertTrue(entered.wait(1))
            fact, meta = runtime.recall("我的生日是哪天？")
            self.assertIsNone(fact)
            self.assertEqual(meta["status"], "timeout")
            release.set()
        finally:
            release.set()
            runtime.close(timeout=3)

    def test_queue_is_bounded_and_cancel_returns_immediately(self):
        self.store.append_turn("user", "我的生日是合成日期")
        runtime = FactIndexRuntime(self.store, self.path, query_timeout_ms=100, queue_size=1)
        try:
            deadline = time.monotonic() + 2
            while runtime.status()["status"] == "starting" and time.monotonic() < deadline:
                time.sleep(.01)
            event = threading.Event()
            event.set()
            fact, meta = runtime.recall("我的生日是哪天？", cancel_event=event)
            self.assertIsNone(fact)
            self.assertEqual(meta["status"], "cancelled")
            self.assertLessEqual(runtime.status()["queue_size"], 1)
        finally:
            runtime.close(timeout=3)

    def test_source_path_rejected_and_shutdown_timeout_keeps_store_usable(self):
        rejected = FactIndexRuntime(self.store, self.store.conversation_source_identity())
        try:
            deadline = time.monotonic() + 2
            while rejected.status()["status"] == "starting" and time.monotonic() < deadline:
                time.sleep(.01)
            self.assertEqual(rejected.status()["error_class"], "ValueError")
        finally:
            rejected.close(timeout=2)
        self.store.append_turn("user", "我的生日是合成日期")
        original = self.store.iter_user_conversation_rows
        entered = threading.Event()
        release = threading.Event()

        def slow(**kwargs):
            entered.set()
            release.wait(2)
            yield from original(**kwargs)

        self.store.iter_user_conversation_rows = slow
        runtime = FactIndexRuntime(self.store, self.path, query_timeout_ms=500)
        self.assertTrue(entered.wait(1))
        with self.assertRaises(TimeoutError):
            runtime.close(timeout=.01)
        # Store remains valid until the owner worker has exited.
        self.assertGreater(self.store.conversation_max_turn_id(), 0)
        release.set()
        runtime.close(timeout=3)

    def test_persisted_index_restarts_and_rejects_different_source_binding(self):
        turn_id = self.store.append_turn("user", "我的生日是合成持久日期")
        first = FactIndexRuntime(self.store, self.path, query_timeout_ms=1000)
        try:
            deadline = time.monotonic() + 3
            while first.status()["status"] == "starting" and time.monotonic() < deadline:
                time.sleep(.01)
            self.assertEqual(first.recall("我的生日是哪天？")[0]["source_turn_ids"], [turn_id])
        finally:
            first.close(timeout=3)
        original_rebuild = FactEvidenceIndex.rebuild
        with patch.object(FactEvidenceIndex, "rebuild", wraps=original_rebuild) as rebuild:
            restarted = FactIndexRuntime(self.store, self.path, query_timeout_ms=1000)
            try:
                deadline = time.monotonic() + 3
                while restarted.status()["status"] == "starting" and time.monotonic() < deadline:
                    time.sleep(.01)
                self.assertEqual(restarted.recall("我的生日是哪天？")[0]["source_turn_ids"], [turn_id])
                self.assertEqual(rebuild.call_count, 0)
            finally:
                restarted.close(timeout=3)
        other = MemoryStore(os.path.join(self.tmp.name, "other.sqlite3"))
        bound = FactIndexRuntime(other, self.path, query_timeout_ms=100)
        try:
            deadline = time.monotonic() + 2
            while bound.status()["status"] == "starting" and time.monotonic() < deadline:
                time.sleep(.01)
            self.assertEqual(bound.status()["status"], "error")
            self.assertEqual(bound.status()["error_class"], "ValueError")
        finally:
            bound.close(timeout=2)
            other.close()

    def test_source_rollback_is_rebuilt_before_recall(self):
        kept = self.store.append_turn("user", "我的生日是合成回滚日期")
        removed = self.store.append_turn("user", "普通对话待删除")
        runtime = FactIndexRuntime(self.store, self.path, query_timeout_ms=1000)
        try:
            deadline = time.monotonic() + 3
            while runtime.status()["status"] == "starting" and time.monotonic() < deadline:
                time.sleep(.01)
            self.assertEqual(runtime.status()["watermark"], removed)
            with self.store._lock:
                self.store._conn.execute("DELETE FROM conversation WHERE id = ?", (removed,))
                self.store._conn.commit()
            result, meta = runtime.recall("我的生日是哪天？")
            self.assertEqual(result["source_turn_ids"], [kept])
            self.assertEqual(meta["watermark"], kept)
        finally:
            runtime.close(timeout=3)

    def test_ready_query_skips_recent_600_scan_for_old_fact_under_100ms(self):
        turn_id = self.store.append_turn("user", "我的生日是合成早期日期")
        for i in range(700):
            self.store.append_turn("user", f"普通闲聊{i}")
        runtime = FactIndexRuntime(self.store, self.path, query_timeout_ms=100)
        try:
            deadline = time.monotonic() + 4
            while runtime.status()["status"] == "starting" and time.monotonic() < deadline:
                time.sleep(.005)
            self.assertEqual(runtime.status()["status"], "ready")
            with patch.object(self.store, "recent_user_turns", side_effect=AssertionError("O(600) fallback")):
                fact, meta = runtime.recall("我的生日是哪天？")
            self.assertEqual(fact["source_turn_ids"], [turn_id])
            self.assertEqual(meta["status"], "ready")
        finally:
            runtime.close(timeout=3)

    def test_shadow_default_keeps_unsynced_recent_fallback(self):
        self.store.append_turn("user", "普通开场")
        index = FactEvidenceIndex(self.path)
        try:
            index.rebuild(self.store)
            recent_fact = self.store.append_turn("user", "我的生日是合成刚新增日期")
            result = recall_user_facts("我的生日是哪天？", self.store, evidence_index=index)
            self.assertEqual(result["source_turn_ids"], [recent_fact])
        finally:
            index.close()

    def test_manager_indexes_targeted_preference_retraction(self):
        coffee = self.store.append_turn("user", "我喜欢喝合成咖啡")
        tea = self.store.append_turn("user", "我还喜欢喝合成绿茶")
        runtime = FactIndexRuntime(self.store, self.path, query_timeout_ms=1000)
        try:
            deadline = time.monotonic() + 3
            while runtime.status()["status"] == "starting" and time.monotonic() < deadline:
                time.sleep(.01)
            self.store.append_turn("user", "我不喜欢合成绿茶")
            fact, meta = runtime.recall("我喜欢喝什么？")
            self.assertEqual(meta["status"], "ready")
            self.assertEqual(fact["source_turn_ids"], [coffee])
            self.assertNotIn(tea, fact["source_turn_ids"])
        finally:
            runtime.close(timeout=3)

    def test_manager_metadata_reports_retracted_query_state(self):
        self.store.append_turn("user", "我的生日是2月19日")
        for i in range(700):
            self.store.append_turn("user", f"无关闲聊{i}")
        self.store.append_turn("user", "我的生日不是2月19日")
        runtime = FactIndexRuntime(self.store, self.path, query_timeout_ms=100)
        try:
            deadline = time.monotonic() + 4
            while runtime.status()["status"] == "starting" and time.monotonic() < deadline:
                time.sleep(.005)
            fact, meta = runtime.recall("我的生日是哪天？")
            self.assertIsNone(fact)
            self.assertEqual(meta["status"], "ready")
            self.assertEqual(meta["evidence_state"], "retracted")
            self.assertEqual(meta["retracted_topics"], ["birthday"])
            self.assertNotIn("2月19日", str(meta))
        finally:
            runtime.close(timeout=3)

    def test_schema_one_projection_is_rebuilt_with_new_retraction_classification(self):
        coffee = self.store.append_turn("user", "我喜欢喝合成咖啡")
        tea = self.store.append_turn("user", "我还喜欢喝合成绿茶")
        self.store.append_turn("user", "我不喜欢合成绿茶")
        legacy = FactEvidenceIndex(self.path)
        try:
            legacy.rebuild(self.store)
            legacy._conn.execute("UPDATE fact_index_meta SET schema_version = 1 WHERE id = 1")
            legacy._conn.commit()
        finally:
            legacy.close()
        other = MemoryStore(os.path.join(self.tmp.name, "different-source.sqlite3"))
        wrong_source = FactIndexRuntime(other, self.path, query_timeout_ms=100)
        try:
            deadline = time.monotonic() + 3
            while wrong_source.status()["status"] == "starting" and time.monotonic() < deadline:
                time.sleep(.01)
            self.assertEqual(wrong_source.status()["status"], "error")
            self.assertEqual(wrong_source.status()["error_class"], "ValueError")
        finally:
            wrong_source.close(timeout=3)
            other.close()
        runtime = FactIndexRuntime(self.store, self.path, query_timeout_ms=1000)
        try:
            deadline = time.monotonic() + 3
            while runtime.status()["status"] == "starting" and time.monotonic() < deadline:
                time.sleep(.01)
            fact, meta = runtime.recall("我喜欢喝什么？")
            self.assertEqual(meta["status"], "ready")
            self.assertEqual(fact["source_turn_ids"], [coffee])
            self.assertNotIn(tea, fact["source_turn_ids"])
        finally:
            runtime.close(timeout=3)


if __name__ == "__main__":
    unittest.main()
