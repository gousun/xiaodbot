"""Tests for the SQLite memory store (index tree / memories / logs / jobs).

Stdlib-only unittest; every test builds its store inside a
``tempfile.TemporaryDirectory`` so nothing is written into the repository.
"""

from __future__ import annotations

import os
import tempfile
import threading
import unittest

from memory_store import MemoryStore, normalize_text, similarity


def wave_spec() -> dict:
    """A minimal valid ActionSpec (passes action_model.validate_action)."""
    return {
        "name": "wave",
        "duration_ms": 500,
        "keyframes": [
            {"t": 0, "joints": {"head_lift": 90}},
            {"t": 500, "joints": {"head_lift": 140}},
        ],
    }


def invalid_spec() -> dict:
    """Violates duration_ms and keyframes on purpose."""
    return {"name": "broken", "duration_ms": 0, "keyframes": []}


class StoreTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._tmp.name, "memory.db")
        self.store = MemoryStore(self.db_path)

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()


class TestIndexTree(StoreTestCase):
    def test_reopen_same_db_is_idempotent(self):
        self.store.create_index("greeting", "greeting", "打招呼类")
        self.store.close()
        again = MemoryStore(self.db_path)  # CREATE TABLE IF NOT EXISTS must not raise
        try:
            self.assertIsNotNone(again.get_index("greeting"))
        finally:
            again.close()

    def test_two_connections_on_same_db(self):
        other = MemoryStore(self.db_path)
        try:
            other.create_index("greeting", "greeting", "打招呼类")
            self.assertIsNotNone(self.store.get_index("greeting"))
        finally:
            other.close()

    def test_create_and_get_index(self):
        leaf = self.store.create_index("greeting", "greeting", "打招呼相关")
        self.assertEqual(leaf, "greeting")
        node = self.store.get_index("greeting")
        self.assertEqual(node["path"], "greeting")
        self.assertEqual(node["label"], "greeting")
        self.assertEqual(node["description"], "打招呼相关")
        self.assertIsNone(node["parent_path"])
        self.assertEqual(node["hit_count"], 0)

    def test_create_index_requires_existing_parent(self):
        with self.assertRaises(ValueError):
            self.store.create_index("greeting/hello", "hello", "具体打招呼")
        self.store.create_index("greeting", "greeting", "")
        self.assertEqual(
            self.store.create_index("greeting/hello", "hello", "具体打招呼"),
            "greeting/hello",
        )

    def test_create_index_duplicate_and_parent_mismatch_raise(self):
        self.store.create_index("a", "a", "")
        with self.assertRaises(ValueError):
            self.store.create_index("a", "a2", "")
        with self.assertRaises(ValueError):
            self.store.create_index("a/b", "b", "", parent_path="zzz")

    def test_ensure_path_multilevel_and_leaf_description(self):
        leaf = self.store.ensure_path("greeting/hello/short", description="简短寒暄")
        self.assertEqual(leaf, "greeting/hello/short")
        self.assertIsNone(self.store.get_index("greeting")["parent_path"])
        self.assertEqual(self.store.get_index("greeting/hello")["parent_path"], "greeting")
        self.assertEqual(self.store.get_index("greeting/hello/short")["description"], "简短寒暄")
        # ensure again: existing nodes untouched, returns the same leaf
        self.store.update_index("greeting", label="RENAMED")  # relabel to detect overwrite
        leaf2 = self.store.ensure_path(["greeting", "hello"])
        self.assertEqual(leaf2, "greeting/hello")
        self.assertEqual(self.store.get_index("greeting")["label"], "RENAMED")

    def test_path_normalization_equivalence(self):
        self.store.create_index("a", "a", "")
        self.store.create_index("/a/b/", "b", "")
        for variant in ("a/b", "/a/b", "a/b/", "a//b/", "//a/b//"):
            node = self.store.get_index(variant)
            self.assertIsNotNone(node, f"variant {variant!r} should resolve")
            self.assertEqual(node["path"], "a/b")
        self.assertEqual(self.store.all_paths(), ["a", "a/b"])

    def test_list_children_root_and_nested(self):
        self.store.create_index("x", "x", "")
        self.store.create_index("y", "y", "")
        self.store.create_index("x/z", "z", "")
        self.assertEqual([n["path"] for n in self.store.list_children()], ["x", "y"])
        self.assertEqual([n["path"] for n in self.store.list_children("x")], ["x/z"])
        self.assertEqual(self.store.list_children("nonexistent"), [])

    def test_update_index_patch_rules(self):
        self.store.create_index("a", "a", "旧描述")
        updated = self.store.update_index("a", label="alpha", description="新描述")
        self.assertEqual(updated["label"], "alpha")
        self.assertEqual(updated["description"], "新描述")
        relabelled = self.store.update_index("a", label="beta")
        self.assertEqual(relabelled["description"], "新描述")
        with self.assertRaises(ValueError):
            self.store.update_index("a", hit_count=5)  # field not allowed（原写 path= 会与被占位的形参冲突，抛 TypeError 而非 ValueError）
        with self.assertRaises(ValueError):
            self.store.update_index("a")  # empty patch
        with self.assertRaises(ValueError):
            self.store.update_index("missing", label="x")

    def test_delete_index_cascade_removes_subtree_and_memories(self):
        self.store.ensure_path("a/b/c")
        self.store.create_index("keep", "keep", "")
        m_a = self.store.create_memory("a", "直挂a")
        m_b = self.store.create_memory("a/b", "挂b")
        m_c = self.store.create_memory("a/b/c", "挂c")
        m_keep = self.store.create_memory("keep", "不受影响")
        deleted = self.store.delete_index("a/b")
        self.assertEqual(deleted, 2)  # a/b and a/b/c
        self.assertIsNone(self.store.get_index("a/b"))
        self.assertIsNone(self.store.get_index("a/b/c"))
        self.assertIsNotNone(self.store.get_index("a"))
        self.assertEqual(self.store.find_memories("a/b", include_descendants=True), [])
        self.assertEqual([m["id"] for m in self.store.find_memories("a")], [m_a])
        self.assertEqual([m["id"] for m in self.store.find_memories("keep")], [m_keep])
        self.assertEqual(self.store.get_memory(m_b), None)
        self.assertEqual(self.store.get_memory(m_c), None)

    def test_delete_index_without_cascade_refuses_children(self):
        self.store.ensure_path("a/b")
        with self.assertRaises(ValueError):
            self.store.delete_index("a", cascade=False)
        self.assertEqual(self.store.delete_index("a/b", cascade=False), 1)
        self.assertEqual(self.store.delete_index("a", cascade=False), 1)  # now a leaf
        with self.assertRaises(ValueError):
            self.store.delete_index("a")  # already gone

    def test_tree_structure_and_memory_counts(self):
        self.store.ensure_path("greeting/hello")
        self.store.update_index("greeting", description="打招呼")
        self.store.create_memory("greeting", "m1")
        self.store.create_memory("greeting/hello", "m2")
        self.store.create_memory("greeting/hello", "m3")
        tree = self.store.tree()
        self.assertEqual(tree["path"], "")
        self.assertEqual(tree["memory_count"], 3)  # virtual root carries the total
        self.assertEqual(len(tree["children"]), 1)
        greeting = tree["children"][0]
        self.assertEqual(greeting["path"], "greeting")
        self.assertEqual(greeting["memory_count"], 1)
        self.assertEqual(len(greeting["children"]), 1)
        hello = greeting["children"][0]
        self.assertEqual(hello["path"], "greeting/hello")
        self.assertEqual(hello["memory_count"], 2)
        self.assertEqual(hello["children"], [])

    def test_touch_index_increments(self):
        self.store.create_index("a", "a", "")
        self.assertEqual(self.store.touch_index("a"), 1)
        self.assertEqual(self.store.touch_index("a"), 2)
        self.assertEqual(self.store.get_index("a")["hit_count"], 2)
        with self.assertRaises(ValueError):
            self.store.touch_index("missing")

    def test_all_paths_sorted(self):
        self.store.create_index("b", "b", "")
        self.store.create_index("b/a", "ba", "")
        self.store.create_index("a", "a", "")
        self.assertEqual(self.store.all_paths(), ["a", "b", "b/a"])


class TestMemories(StoreTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.store.ensure_path("greeting/hello")

    def test_create_and_get_memory_full_fields(self):
        mid = self.store.create_memory(
            "greeting/hello",
            "见面问好",
            keywords="你好,hi",
            reply_text="你好呀！",
            need_agent=1,
            notes="用户喜欢被叫名字",
        )
        mem = self.store.get_memory(mid)
        self.assertEqual(mem["id"], mid)
        self.assertEqual(mem["index_path"], "greeting/hello")
        self.assertEqual(mem["title"], "见面问好")
        self.assertEqual(mem["keywords"], "你好,hi")
        self.assertEqual(mem["reply_text"], "你好呀！")
        self.assertEqual(mem["need_agent"], 1)
        self.assertEqual(mem["notes"], "用户喜欢被叫名字")
        self.assertIsNone(mem["action"])
        self.assertEqual(mem["hit_count"], 0)
        self.assertTrue(mem["created_at"] and mem["updated_at"])

    def test_memory_without_action_is_valid(self):
        mid = self.store.create_memory("greeting/hello", "纯文本记忆")
        self.assertIsNone(self.store.get_memory(mid)["action"])

    def test_invalid_action_raises_with_validation_message(self):
        with self.assertRaises(ValueError) as ctx:
            self.store.create_memory("greeting/hello", "坏动作", action=invalid_spec())
        self.assertIn("invalid action spec", str(ctx.exception))
        self.assertIn("duration_ms", str(ctx.exception))

    def test_action_json_round_trip(self):
        spec = wave_spec()
        mid = self.store.create_memory("greeting/hello", "挥手", action=spec)
        self.assertEqual(self.store.get_memory(mid)["action"], spec)
        self.assertNotIn("action_json", self.store.get_memory(mid))

    def test_create_memory_unknown_index_path_raises(self):
        with self.assertRaises(ValueError):
            self.store.create_memory("nowhere", "无处安放")

    def test_find_memories_exact_and_descendants(self):
        m1 = self.store.create_memory("greeting", "挂在父级")
        m2 = self.store.create_memory("greeting/hello", "挂在子级")
        m3 = self.store.create_memory("greeting/hello", "子级第二条")
        self.assertEqual([m["id"] for m in self.store.find_memories("greeting")], [m1])
        descendants = self.store.find_memories("greeting", include_descendants=True)
        self.assertEqual([m["id"] for m in descendants], [m1, m2, m3])
        self.assertEqual(len(self.store.find_memories("greeting/hello")), 2)

    def test_search_memories_hit_and_hit_count_order(self):
        m1 = self.store.create_memory("greeting/hello", "打招呼方式")
        m2 = self.store.create_memory("greeting/hello", "礼貌用语", keywords="问候 打招呼")
        m3 = self.store.create_memory("greeting/hello", "天气", notes="不支持打招呼")
        m4 = self.store.create_memory("greeting/hello", "无关条目")
        self.store.touch_memory(m1)
        self.store.touch_memory(m1)
        self.store.touch_memory(m2)
        hits = self.store.search_memories("打招呼")
        self.assertEqual([m["id"] for m in hits], [m1, m2, m3])  # hit_count DESC
        self.assertEqual(self.store.search_memories("zzz-not-there"), [])
        self.assertEqual(len(self.store.search_memories("打招呼", limit=2)), 2)

    def test_search_memories_like_escaping(self):
        m1 = self.store.create_memory("greeting/hello", "100%通过")
        m2 = self.store.create_memory("greeting/hello", "file_name 说明")
        self.assertEqual([m["id"] for m in self.store.search_memories("0%通")], [m1])
        self.assertEqual([m["id"] for m in self.store.search_memories("file_name")], [m2])
        self.assertEqual(self.store.search_memories("filename"), [])

    def test_update_memory_fields_and_clear_action(self):
        mid = self.store.create_memory("greeting/hello", "旧标题", action=wave_spec())
        updated = self.store.update_memory(
            mid, title="新标题", keywords="k", reply_text="r", notes="n", need_agent=True
        )
        self.assertEqual(updated["title"], "新标题")
        self.assertEqual(updated["need_agent"], 1)
        self.assertIsNotNone(updated["action"])
        cleared = self.store.update_memory(mid, action=None)  # None means: clear action
        self.assertIsNone(cleared["action"])

    def test_update_memory_rejects_bad_patch(self):
        mid = self.store.create_memory("greeting/hello", "t")
        with self.assertRaises(ValueError):
            self.store.update_memory(mid, index_path="elsewhere")  # not allowed
        with self.assertRaises(ValueError):
            self.store.update_memory(mid, action={"name": "x"})  # invalid spec
        with self.assertRaises(ValueError):
            self.store.update_memory(mid)  # empty patch
        with self.assertRaises(ValueError):
            self.store.update_memory(999, title="ghost")

    def test_touch_memory_counter(self):
        mid = self.store.create_memory("greeting/hello", "t")
        self.assertEqual(self.store.touch_memory(mid), 1)
        self.assertEqual(self.store.touch_memory(mid), 2)
        self.assertEqual(self.store.get_memory(mid)["hit_count"], 2)
        with self.assertRaises(ValueError):
            self.store.touch_memory(999)

    def test_delete_memory_then_missing_raises(self):
        mid = self.store.create_memory("greeting/hello", "t")
        self.store.delete_memory(mid)
        self.assertIsNone(self.store.get_memory(mid))
        with self.assertRaises(ValueError):
            self.store.delete_memory(mid)

    def test_get_memory_missing_returns_none(self):
        self.assertIsNone(self.store.get_memory(12345))


class TestLogsAndJobs(StoreTestCase):
    def test_log_hit_and_recent_hits_order(self):
        self.store.log_hit("你好")
        self.store.log_hit(
            "跳个舞",
            route_path="/dance/wave/",
            confidence=0.83,
            memory_id=7,
            outcome="agent_created",
            detail="新建动作",
        )
        recent = self.store.recent_hits()
        self.assertEqual(len(recent), 2)
        self.assertEqual(recent[0]["input_text"], "跳个舞")  # newest first
        self.assertEqual(recent[0]["route_path"], "dance/wave")  # normalized
        self.assertAlmostEqual(recent[0]["confidence"], 0.83)
        self.assertEqual(recent[0]["memory_id"], 7)
        self.assertEqual(recent[0]["outcome"], "agent_created")
        self.assertEqual(recent[0]["detail"], "新建动作")
        self.assertEqual(recent[1]["outcome"], "hit")
        self.assertEqual(len(self.store.recent_hits(limit=1)), 1)

    def test_agent_job_lifecycle(self):
        job = self.store.start_agent_job("miss")
        running = self.store.recent_agent_jobs()[0]
        self.assertEqual(running["id"], job)
        self.assertEqual(running["status"], "running")
        self.assertEqual(running["trigger"], "miss")
        self.store.finish_agent_job(job, "done", summary="整理了 3 条描述", transcript="...")
        finished = self.store.recent_agent_jobs()[0]
        self.assertEqual(finished["status"], "done")
        self.assertEqual(finished["summary"], "整理了 3 条描述")
        self.assertEqual(finished["transcript"], "...")

    def test_agent_job_error_paths(self):
        job = self.store.start_agent_job("idle")
        with self.assertRaises(ValueError):
            self.store.finish_agent_job(job, "running")  # not a finished status
        with self.assertRaises(ValueError):
            self.store.finish_agent_job(999, "done")  # unknown job
        with self.assertRaises(ValueError):
            self.store.start_agent_job("")  # empty trigger

    def test_stats_counts(self):
        self.store.ensure_path("a/b")
        self.store.create_memory("a", "m1")
        self.store.create_memory("a/b", "m2")
        self.store.log_hit("hi")
        job = self.store.start_agent_job("manual")
        self.store.finish_agent_job(job, "failed", summary="超时")
        self.assertEqual(
            self.store.stats(),
            # 0012a 起 stats() 增加了 conversations 计数
            {"index_nodes": 2, "memories": 2, "hits": 1, "agent_jobs": 1, "conversations": 0},
        )
        self.store.delete_index("a")
        self.assertEqual(self.store.stats()["memories"], 0)
        self.assertEqual(self.store.stats()["index_nodes"], 0)


class TestLifecycle(StoreTestCase):
    def test_close_then_reopen_persists(self):
        self.store.ensure_path("greeting/hello")
        mid = self.store.create_memory("greeting/hello", "要留下的记忆", action=wave_spec())
        self.store.close()
        reopened = MemoryStore(self.db_path)
        try:
            mem = reopened.get_memory(mid)
            self.assertEqual(mem["title"], "要留下的记忆")
            self.assertEqual(mem["action"], wave_spec())
        finally:
            reopened.close()

    def test_context_manager_closes_store(self):
        with MemoryStore(self.db_path) as store:
            store.create_index("a", "a", "")
        self.assertTrue(store.closed)
        with self.assertRaises(ValueError):
            store.create_index("b", "b", "")  # store is closed

    def test_concurrent_access_thread_safety(self):
        self.store.ensure_path("work")
        mid = self.store.create_memory("work", "共享记忆")
        errors: list[Exception] = []

        def worker() -> None:
            try:
                for _ in range(20):
                    self.store.touch_memory(mid)
                    self.store.search_memories("共享")
            except Exception as exc:  # pragma: no cover - recorded on failure
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        self.assertEqual(self.store.get_memory(mid)["hit_count"], 80)  # 4 x 20 touches


# ---- 0012a: expression 列 + conversation 表（以下为追加用例） -------------------

import sqlite3  # noqa: E402  (仅老库兼容用例需要)

from expression_model import builtin_expressions  # noqa: E402


def happy_expression() -> dict:
    return dict(builtin_expressions()["happy"])


class TestExpressionColumn(StoreTestCase):
    def test_create_memory_expression_none_ok(self):
        self.store.create_index("greeting", "greeting", "打招呼类")
        mid = self.store.create_memory("greeting", "问好", reply_text="你好呀")
        memory = self.store.get_memory(mid)
        self.assertIsNone(memory["expression"])

    def test_create_memory_with_expression_roundtrip(self):
        self.store.create_index("greeting", "greeting", "打招呼类")
        expression = happy_expression()
        mid = self.store.create_memory("greeting", "问好", expression=expression)
        self.assertEqual(self.store.get_memory(mid)["expression"], expression)
        self.assertEqual(self.store.find_memories("greeting")[0]["expression"], expression)
        self.assertEqual(self.store.search_memories("问好")[0]["expression"], expression)

    def test_create_memory_invalid_expression_raises(self):
        self.store.create_index("greeting", "greeting", "打招呼类")
        with self.assertRaises(ValueError) as caught:
            self.store.create_memory("greeting", "问好", expression={"name": "happy"})  # 缺 label
        self.assertIn("invalid expression spec", str(caught.exception))
        self.assertIn("label", str(caught.exception))

    def test_update_memory_expression_and_clear(self):
        self.store.create_index("greeting", "greeting", "打招呼类")
        mid = self.store.create_memory("greeting", "问好")
        updated = self.store.update_memory(mid, expression=happy_expression())
        self.assertEqual(updated["expression"], happy_expression())
        cleared = self.store.update_memory(mid, expression=None)
        self.assertIsNone(cleared["expression"])

    def test_update_memory_invalid_expression_raises(self):
        self.store.create_index("greeting", "greeting", "打招呼类")
        mid = self.store.create_memory("greeting", "问好")
        with self.assertRaises(ValueError) as caught:
            self.store.update_memory(mid, expression={"name": "x", "eyes": {"openness": 5}})
        self.assertIn("invalid expression spec", str(caught.exception))
        self.assertIn("openness", str(caught.exception))

    def test_legacy_db_without_expression_column(self):
        legacy_path = os.path.join(self._tmp.name, "legacy.db")
        conn = sqlite3.connect(legacy_path)
        try:
            conn.executescript("""
            CREATE TABLE index_node (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              path TEXT NOT NULL UNIQUE,
              parent_path TEXT,
              label TEXT NOT NULL,
              description TEXT NOT NULL,
              hit_count INTEGER NOT NULL DEFAULT 0,
              created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            );
            CREATE TABLE memory (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              index_path TEXT NOT NULL,
              title TEXT NOT NULL,
              keywords TEXT NOT NULL DEFAULT '',
              reply_text TEXT NOT NULL DEFAULT '',
              action_json TEXT,
              need_agent INTEGER NOT NULL DEFAULT 0,
              notes TEXT NOT NULL DEFAULT '',
              hit_count INTEGER NOT NULL DEFAULT 0,
              created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            );
            """)
            conn.execute(
                "INSERT INTO index_node (path, parent_path, label, description, hit_count,"
                " created_at, updated_at) VALUES ('g', NULL, 'g', '', 0, '2020-01-01T00:00:00',"
                " '2020-01-01T00:00:00')"
            )
            conn.execute(
                "INSERT INTO memory (index_path, title, keywords, reply_text, action_json,"
                " need_agent, notes, hit_count, created_at, updated_at)"
                " VALUES ('g', '老记忆', '', '', NULL, 0, '', 0,"
                " '2020-01-01T00:00:00', '2020-01-01T00:00:00')"
            )
            conn.commit()
        finally:
            conn.close()

        store = MemoryStore(legacy_path)  # 打开老库：自动补列，不报错
        try:
            old = store.get_memory(1)
            self.assertEqual(old["title"], "老记忆")
            self.assertIsNone(old["expression"])  # 老行 expression 为 None
            mid = store.create_memory("g", "新记忆", expression=happy_expression())  # 新列可写
            self.assertEqual(store.get_memory(mid)["expression"], happy_expression())
        finally:
            store.close()


class TestConversationTurns(StoreTestCase):
    def test_append_and_recent_turns_chronological(self):
        first = self.store.append_turn("user", "你好")
        second = self.store.append_turn("assistant", "你好呀", memory_id=None, outcome="hit")
        third = self.store.append_turn("user", "再见")
        turns = self.store.recent_turns()
        self.assertEqual([t["id"] for t in turns], [first, second, third])  # 时间正序
        self.assertEqual([t["role"] for t in turns], ["user", "assistant", "user"])
        self.assertEqual(turns[1]["outcome"], "hit")
        limited = self.store.recent_turns(limit=2)
        self.assertEqual([t["id"] for t in limited], [second, third])  # 最近 2 条，仍正序

    def test_recent_turns_within_sec_filter(self):
        self.store.append_turn("user", "刚刚说的")
        self.store.append_turn("assistant", "刚刚答的")
        self.assertEqual(len(self.store.recent_turns(within_sec=3600)), 2)
        # 直接把时间戳改老，验证 within_sec 过滤
        import sqlite3 as _sqlite3
        raw = _sqlite3.connect(self.store.db_path)
        try:
            raw.execute("UPDATE conversation SET ts = '2020-01-01T00:00:00'")
            raw.commit()
        finally:
            raw.close()
        self.assertEqual(self.store.recent_turns(within_sec=3600), [])
        self.assertEqual(len(self.store.recent_turns()), 2)  # 不带过滤仍能取到

    def test_conversation_count_and_stats(self):
        self.store.append_turn("user", "一")
        self.store.append_turn("assistant", "二")
        self.assertEqual(self.store.conversation_count(), 2)
        self.assertEqual(self.store.stats()["conversations"], 2)

    def test_append_turn_validation(self):
        with self.assertRaises(ValueError):
            self.store.append_turn("system", "不行")
        with self.assertRaises(ValueError):
            self.store.append_turn("user", "   ")
        with self.assertRaises(ValueError):
            self.store.append_turn("user", "")


# ---- 0024：文本归一化 / 相似度 / 查重 / 合并 ----

class TestNormalizeAndSimilarity(unittest.TestCase):
    def test_normalize_strips_punct_case_and_spaces(self):
        self.assertEqual(normalize_text("  你好，世界！  "), "你好 世界")
        self.assertEqual(normalize_text("Hello   World"), "hello world")
        self.assertEqual(normalize_text("A-B_C"), "a b c")
        self.assertEqual(normalize_text(123), "")

    def test_similarity_identical_is_one(self):
        self.assertEqual(similarity("转个圈", "转个圈"), 1.0)

    def test_similarity_unrelated_is_low(self):
        self.assertLess(similarity("转个圈", "往前走"), 0.75)

    def test_similarity_close_chinese_above_threshold(self):
        self.assertGreaterEqual(similarity("打个招呼", "打个招呼呀"), 0.75)

    def test_similarity_empty_side_is_zero(self):
        self.assertEqual(similarity("", "你好"), 0.0)
        self.assertEqual(similarity("你好", None), 0.0)


class TestFindSimilarMemories(StoreTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.store.create_index("greeting", "greeting", "打招呼类")
        self.store.create_index("greeting/hello", "hello", "说你好")
        self.store.create_index("motion", "motion", "运动类")
        self.store.create_memory("greeting/hello", "打个招呼", reply_text="好呀，我在这")
        self.store.create_memory("greeting/hello", "问好", reply_text="你好呀")
        self.store.create_memory("motion", "转个圈", reply_text="好，转一圈")

    def test_finds_in_same_node_including_descendants(self):
        results = self.store.find_similar_memories("打个招呼呀", index_path="greeting")
        self.assertTrue(results)
        self.assertEqual(results[0]["memory"]["title"], "打个招呼")
        self.assertGreaterEqual(results[0]["score"], 0.75)

    def test_searches_whole_store_by_default(self):
        results = self.store.find_similar_memories("转个圈圈")  # 不给 index_path → 全库
        self.assertTrue(any(r["memory"]["title"] == "转个圈" for r in results))

    def test_index_path_scopes_search(self):
        results = self.store.find_similar_memories("转个圈圈", index_path="greeting")
        self.assertEqual(results, [])  # 目标在 motion 子树，greeting 内无相似

    def test_threshold_filters(self):
        self.assertTrue(self.store.find_similar_memories("转个圈圈", threshold=0.3))
        self.assertEqual(self.store.find_similar_memories("转个圈圈", threshold=0.95), [])

    def test_exclude_id(self):
        first = self.store.find_similar_memories("打个招呼呀", index_path="greeting")[0]
        excluded = self.store.find_similar_memories(
            "打个招呼呀", index_path="greeting", exclude_id=first["memory"]["id"]
        )
        self.assertNotIn(first["memory"]["id"], [r["memory"]["id"] for r in excluded])

    def test_sorted_by_score_desc_and_limit(self):
        self.store.create_memory("greeting/hello", "打个招呼呀", reply_text="打个招呼呀")
        results = self.store.find_similar_memories("打个招呼", index_path="greeting", limit=1)
        self.assertEqual(len(results), 1)
        scores = [r["score"] for r in self.store.find_similar_memories("打个招呼", index_path="greeting")]
        self.assertEqual(scores, sorted(scores, reverse=True))

    def test_invalid_index_path_raises(self):
        with self.assertRaises(ValueError):
            self.store.find_similar_memories("x", index_path="   ")


class TestMergeMemories(StoreTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.store.create_index("greeting", "greeting", "打招呼类")
        self.store.create_index("greeting/hello", "hello", "说你好")
        self.keep_id = self.store.create_memory(
            "greeting/hello", "打个招呼", reply_text="好呀", keywords="打招呼", action=wave_spec(),
        )
        self.store.touch_memory(self.keep_id)
        self.dup_id = self.store.create_memory(
            "greeting/hello", "打个招呼呀", reply_text="", keywords="问好,打招呼",
            notes="来自闲聊",
            expression={"name": "happy", "label": "开心",
                        "eyes": {"openness": 0.65, "width": 1.0, "squint": 0.35, "shape": "arc_up"},
                        "mouth": {"curve": 0.9, "open": 0.2}, "color": "#7CE0FF", "ttl_ms": 2500},
        )
        self.store.touch_memory(self.dup_id)
        self.store.touch_memory(self.dup_id)
        self.store.log_hit("打个招呼", route_path="greeting/hello", memory_id=self.dup_id)

    def test_merge_sums_hits_and_unions_keywords(self):
        result = self.store.merge_memories(self.keep_id, [self.dup_id])
        self.assertEqual(result["kept"], self.keep_id)
        self.assertEqual(result["merged"], [self.dup_id])
        self.assertEqual(result["hit_count"], 3)  # 1 + 2
        merged = self.store.get_memory(self.keep_id)
        self.assertEqual(merged["hit_count"], 3)
        self.assertEqual(merged["keywords"], "打招呼,问好")  # 并集去重、保持首见顺序

    def test_merge_backfills_empty_fields_and_deletes_merged(self):
        self.store.merge_memories(self.keep_id, [self.dup_id])
        merged = self.store.get_memory(self.keep_id)
        self.assertEqual(merged["reply_text"], "好呀")                 # keep 非空 → 保留
        self.assertEqual(merged["notes"], "来自闲聊")                  # keep 空 → 用被合并条目补
        self.assertEqual(merged["expression"]["name"], "happy")        # keep 无表情 → 补
        self.assertEqual(merged["action"]["name"], "wave")             # keep 有动作 → 保留
        self.assertIsNone(self.store.get_memory(self.dup_id))          # 被合并条目已删除
        self.assertIsNotNone(self.store.get_memory(self.keep_id))      # keep 存活

    def test_merge_redirects_hit_log(self):
        self.store.merge_memories(self.keep_id, [self.dup_id])
        self.assertEqual(self.store.recent_hits()[0]["memory_id"], self.keep_id)

    def test_merge_unknown_keep_id_raises(self):
        with self.assertRaises(ValueError):
            self.store.merge_memories(999, [self.dup_id])

    def test_merge_unknown_merge_id_raises(self):
        with self.assertRaises(ValueError):
            self.store.merge_memories(self.keep_id, [999])

    def test_merge_keep_in_merge_ids_raises(self):
        with self.assertRaises(ValueError):
            self.store.merge_memories(self.keep_id, [self.keep_id, self.dup_id])

    def test_merge_bad_types_raise(self):
        with self.assertRaises(ValueError):
            self.store.merge_memories("abc", [self.dup_id])
        with self.assertRaises(ValueError):
            self.store.merge_memories(self.keep_id, "not-a-list")


# ---- 0037：确定性记忆匹配（概率路由之前的纯读查询） ----

class TestMatchMemoryExact(StoreTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.store.ensure_path("motion", description="移动指令")
        self.store.ensure_path("motion/forward", description="向前走")
        self.forward_id = self.store.create_memory(
            "motion/forward", "向前走", reply_text="好，我往前走", keywords="向前走,往前走,前进"
        )

    def test_input_equals_title_hits(self):
        # 意图：输入与 title 完全相等 → 以 title 命中。setUp 的 forward 记忆
        # keywords 里也有「向前走」（同分时 keyword 先占位），故用无 keywords 的
        # 独立记忆验证：title 长度 4 > forward 的 keyword 3 → title 胜出。
        self.store.ensure_path("greeting", description="打招呼")
        greeting_id = self.store.create_memory("greeting", "向前走呀", reply_text="好呀")
        result = self.store.match_memory_exact("向前走呀")
        self.assertIsNotNone(result)
        self.assertEqual(result["memory"]["id"], greeting_id)
        self.assertEqual(result["source"], "title")
        self.assertEqual(result["matched"], "向前走呀")

    def test_input_contains_keyword_hits(self):
        result = self.store.match_memory_exact("再往前走一次")
        self.assertIsNotNone(result)
        self.assertEqual(result["source"], "keyword")
        self.assertIn(result["matched"], ("向前走", "往前走"))

    def test_longest_keyword_wins(self):
        self.store.create_memory("motion/forward", "往前走啊", keywords="走啊,往前走啊")
        result = self.store.match_memory_exact("我想往前走啊")
        self.assertIsNotNone(result)
        self.assertEqual(result["matched"], "往前走啊")  # 4 字 > 2 字

    def test_normalization_case_punct_and_spaces(self):
        self.store.ensure_path("greeting", description="打招呼")
        self.store.create_memory("greeting", "Hello World", reply_text="hello!")
        result = self.store.match_memory_exact("hello,  WORLD!")
        self.assertIsNotNone(result)  # 标点/大小写/多空格归一化后相等
        self.assertEqual(result["source"], "title")

    def test_no_match_returns_none(self):
        self.assertIsNone(self.store.match_memory_exact("完全无关的一句话"))

    def test_empty_keywords_and_title_mismatch_returns_none(self):
        # 意图：keywords 为空、title 与输入不匹配的记忆不得命中。
        # setUp 的 forward 记忆（title=向前走）对「你好呀」本来就不匹配；
        # 再造一条 keywords 为空的闲聊记忆（title 问好也不含输入）——两者都必须 None。
        self.store.ensure_path("chat", description="闲聊")
        self.store.create_memory("chat", "问好", reply_text="你好呀")  # keywords 为空
        self.assertIsNone(self.store.match_memory_exact("你好呀"))

    def test_single_char_keyword_ignored_by_default(self):
        # 单独建一条只有 1 字 keyword 的记忆；输入「走起」不碰 forward 那条
        self.store.create_memory("motion/forward", "走", keywords="走")
        self.assertIsNone(self.store.match_memory_exact("走起"))  # 「走」1 字 < min_len=2

    def test_title_containing_input_hits(self):
        title_id = self.store.create_memory("motion/forward", "用户让机器人向前走", reply_text="好")
        result = self.store.match_memory_exact("用户让机器人")
        self.assertIsNotNone(result)
        self.assertEqual(result["memory"]["id"], title_id)
        self.assertEqual(result["source"], "title")
        self.assertEqual(result["score"], len("用户让机器人"))

    def test_tie_broken_stably_by_id(self):
        # 两条记忆同分（title 相同长度、都命中）→ 按 id 升序取第一条
        self.store.create_memory("motion/forward", "向前走", keywords="向前走")
        result = self.store.match_memory_exact("向前走")
        self.assertIsNotNone(result)
        self.assertEqual(result["memory"]["id"], self.forward_id)  # id 更小者胜

    def test_min_len_configurable(self):
        self.store.create_memory("motion/forward", "走", keywords="走")
        self.assertIsNone(self.store.match_memory_exact("走起", min_len=2))
        result = self.store.match_memory_exact("走起", min_len=1)
        self.assertIsNotNone(result)
        self.assertEqual(result["matched"], "走")

    def test_garbage_input_and_closed_store_return_none(self):
        self.assertIsNone(self.store.match_memory_exact(None))
        self.assertIsNone(self.store.match_memory_exact(123))
        self.store.close()
        try:
            self.assertIsNone(self.store.match_memory_exact("向前走"))  # 关闭后不抛
        finally:
            pass  # close() 幂等，tearDown 再次调用是安全的


# ---- 0042a：context_summary（更早对话的滚动摘要） ---------------------------

class TestContextSummary(StoreTestCase):
    def test_fresh_db_creates_table_and_survives_reopen(self):
        # 全新库：建表随 _SCHEMA 一起跑，get 不抛；重开库（CREATE TABLE IF NOT EXISTS）不炸
        self.assertEqual(
            self.store.get_context_summary(),
            {"summary": "", "covered_until": 0, "updated_at": ""},
        )
        self.store.close()
        again = MemoryStore(self.db_path)
        try:
            self.assertEqual(
                again.get_context_summary(),
                {"summary": "", "covered_until": 0, "updated_at": ""},
            )
        finally:
            again.close()

    def test_empty_store_get_returns_defaults(self):
        data = self.store.get_context_summary()
        self.assertEqual(data["summary"], "")
        self.assertEqual(data["covered_until"], 0)
        self.assertEqual(data["updated_at"], "")

    def test_set_get_roundtrip(self):
        written = self.store.set_context_summary("用户喜欢蓝色，养了只猫", 7)
        self.assertEqual(written["summary"], "用户喜欢蓝色，养了只猫")
        self.assertEqual(written["covered_until"], 7)
        self.assertRegex(written["updated_at"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}$")
        self.assertEqual(self.store.get_context_summary(), written)

    def test_repeated_set_keeps_single_row(self):
        self.store.set_context_summary("第一版", 1)
        self.store.set_context_summary("第二版", 2)
        conn = sqlite3.connect(self.db_path)
        try:
            count = conn.execute("SELECT COUNT(*) FROM context_summary").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(count, 1)  # UPSERT：永远只有 id=1 一行
        latest = self.store.get_context_summary()
        self.assertEqual((latest["summary"], latest["covered_until"]), ("第二版", 2))

    def test_turns_before_excludes_covered_and_recent(self):
        for i in range(1, 11):  # conversation id 1..10
            self.store.append_turn("user" if i % 2 else "assistant", f"第{i}句")
        # covered_until=3（id≤3 已进摘要）+ keep_recent=2（最近 9、10 保留）→ 剩 4..8
        turns = self.store.turns_before(3, 2)
        self.assertEqual([t["id"] for t in turns], [4, 5, 6, 7, 8])
        self.assertEqual(turns[0]["text"], "第4句")
        self.assertEqual([t["id"] for t in self.store.turns_before(3, 2, limit=2)], [4, 5])
        # 全部覆盖且都在最近窗口内 → 空
        self.assertEqual(self.store.turns_before(8, 2), [])
        # keep_recent=0 → 只按 covered_until 过滤
        self.assertEqual(
            [t["id"] for t in self.store.turns_before(3, 0)],
            [4, 5, 6, 7, 8, 9, 10],
        )
        # covered_until=0 → 全量减最近窗口
        self.assertEqual(
            [t["id"] for t in self.store.turns_before(0, 3)],
            [1, 2, 3, 4, 5, 6, 7],
        )


# ---- 0043：人格文本（persona）+ 修订记录 --------------------------------------

from datetime import date, datetime, time  # noqa: E402  (仅 persona 跨日用例需要)

from memory_store import DEFAULT_PERSONA  # noqa: E402


class TestPersona(StoreTestCase):
    def revision_rows(self) -> list[tuple[int, str]]:
        conn = sqlite3.connect(self.db_path)
        try:
            rows = conn.execute(
                "SELECT revision, created_at FROM persona_revision ORDER BY id"
            ).fetchall()
        finally:
            conn.close()
        return [(int(r), str(c)) for r, c in rows]

    def backdate_revisions(self, created_at: str) -> None:
        """把全部修订日志回拨到指定时刻（制造"前几天改过"的时间线）。"""
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute("UPDATE persona_revision SET created_at = ?", (created_at,))
            conn.commit()
        finally:
            conn.close()

    def test_fresh_db_seeds_default_persona(self):
        data = self.store.get_persona()
        self.assertEqual(data["text"], DEFAULT_PERSONA)
        self.assertEqual(data["revision"], 0)
        self.assertTrue(data["updated_at"])

    def test_get_persona_is_idempotent(self):
        first = self.store.get_persona()
        second = self.store.get_persona()
        self.assertEqual(first, second)  # 幂等：重复读不加版本、不重建
        conn = sqlite3.connect(self.db_path)
        try:
            count = conn.execute("SELECT COUNT(*) FROM persona").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(count, 1)  # 不重复插入：永远只有 id=1 一行
        self.assertEqual(self.revision_rows(), [])  # 读不产生修订日志

    def test_set_persona_increments_revision_and_logs(self):
        self.store.get_persona()
        data = self.store.set_persona("第一版")
        self.assertEqual(data["revision"], 1)
        data = self.store.set_persona("第二版")
        self.assertEqual(data["revision"], 2)
        reread = self.store.get_persona()
        self.assertEqual(reread["text"], "第二版")
        self.assertEqual(reread["revision"], 2)
        self.assertEqual([revision for revision, _ts in self.revision_rows()], [1, 2])

    def test_set_persona_without_prior_get_starts_at_revision_1(self):
        # 从没读过也允许直接写：建行即 revision 1 并记日志
        data = self.store.set_persona("初始")
        self.assertEqual(data["revision"], 1)
        self.assertEqual(self.store.get_persona()["text"], "初始")
        self.assertEqual(len(self.revision_rows()), 1)

    def test_set_persona_requires_nonempty_text(self):
        with self.assertRaises(ValueError):
            self.store.set_persona("   ")
        with self.assertRaises(ValueError):
            self.store.set_persona(None)

    def test_set_persona_log_revision_false_skips_log(self):
        self.store.get_persona()
        data = self.store.set_persona("不记日志的一版", log_revision=False)
        self.assertEqual(data["revision"], 1)
        self.assertEqual(self.revision_rows(), [])  # revision 加了，但日志没追加

    def test_persona_revisions_since_counts_correctly(self):
        self.store.get_persona()
        self.store.set_persona("v1")
        self.store.set_persona("v2")
        # 第 1 次修订回拨到过去某天；第 2 次保持真实当前时间
        self.backdate_revisions("2026-01-01T08:00:00")
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                "UPDATE persona_revision SET created_at = ? WHERE revision = 2",
                (datetime.now().isoformat(timespec="seconds"),),
            )
            conn.commit()
        finally:
            conn.close()
        self.assertEqual(self.store.persona_revisions_since("2026-01-01T00:00:00"), 2)
        self.assertEqual(self.store.persona_revisions_since("2026-01-01T09:00:00"), 1)
        self.assertEqual(self.store.persona_revisions_since("2030-01-01T00:00:00"), 0)

    def test_persona_revisions_since_zero_for_older_days(self):
        # 跨日归零：全部修订都落在过去某天 → 按"今天 00:00"统计为 0
        self.store.get_persona()
        self.store.set_persona("v1")
        self.store.set_persona("v2")
        self.backdate_revisions("2026-01-01T10:00:00")
        midnight = datetime.combine(date.today(), time.min).isoformat(timespec="seconds")
        self.assertEqual(self.store.persona_revisions_since(midnight), 0)

    def test_persona_tables_recreated_for_legacy_db(self):
        # 老库（没有 persona 两张表）打开时 CREATE TABLE IF NOT EXISTS 必须补齐
        self.store.close()
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute("DROP TABLE IF EXISTS persona")
            conn.execute("DROP TABLE IF EXISTS persona_revision")
            conn.commit()
        finally:
            conn.close()
        again = MemoryStore(self.db_path)
        try:
            data = again.get_persona()
            self.assertEqual(data["text"], DEFAULT_PERSONA)
            self.assertEqual(data["revision"], 0)
            again.set_persona("新库上的第一版")
            self.assertEqual(again.persona_revisions_since("2026-01-01T00:00:00"), 1)
        finally:
            again.close()

    def test_list_memories_best_used_first_and_limit(self):
        # 进化摘要的数据源：按 hit_count 降序、id 降序，截断 limit
        self.store.create_index("a", "a", "")
        cold = self.store.create_memory("a", "冷门")
        hot = self.store.create_memory("a", "热门")
        self.store.touch_memory(hot)
        self.store.touch_memory(hot)
        memories = self.store.list_memories(limit=10)
        self.assertEqual([m["id"] for m in memories], [hot, cold])
        self.assertEqual([m["title"] for m in memories], ["热门", "冷门"])
        self.assertEqual([m["id"] for m in self.store.list_memories(limit=1)], [hot])


# ---- 0045：宽松受控匹配（长短语 keyword 按共享非停用 2 字组兜底命中） ----

class TestMatchMemoryLooseBigram(StoreTestCase):
    """0045：模型只写长短语 keywords（如「我的生日,3月5日」）时，换个说法的输入
    （「我生日是哪天」）也要能命中；停用 2 字组单独共享不构成命中；完整包含的
    精确匹配分数必须更高。注意：宽松门槛是 keyword 归一化后长度 ≥ 4（简报写 ≥3，
    为不抢 TestSemanticRecall 的确定性命中收紧到 ≥4，见 memory_store._LOOSE_KEYWORD_MIN_LEN）。
    """

    def setUp(self) -> None:
        super().setUp()
        self.store.ensure_path("user_info", description="用户信息")
        self.store.ensure_path("user_info/birthday", description="生日")

    def birthday_memory(self, keywords: str = "我的生日,3月5日") -> int:
        return self.store.create_memory(
            "user_info/birthday", "生日信息", reply_text="你的生日是3月5日", keywords=keywords
        )

    def test_rephrased_birthday_question_hits(self):
        # 「我生日是哪天」与「我的生日」共享非停用 bigram「生日」→ 宽松命中
        mid = self.birthday_memory()
        result = self.store.match_memory_exact("我生日是哪天")
        self.assertIsNotNone(result)
        self.assertEqual(result["memory"]["id"], mid)
        self.assertEqual(result["source"], "keyword")
        self.assertEqual(result["matched"], "我的生日")
        self.assertEqual(result["score"], 2)  # 共享 1 个非停用 bigram ×2

    def test_when_is_my_birthday_hits(self):
        mid = self.birthday_memory()
        result = self.store.match_memory_exact("我什么时候生日")
        self.assertIsNotNone(result)
        self.assertEqual(result["memory"]["id"], mid)
        self.assertEqual(result["source"], "keyword")

    def test_date_phrase_hits_via_full_keyword(self):
        # 「3月5日是什么日子」完整包含 keyword「3月5日」→ 精确命中（4 分 > 宽松 2 分）
        mid = self.birthday_memory()
        result = self.store.match_memory_exact("3月5日是什么日子")
        self.assertIsNotNone(result)
        self.assertEqual(result["memory"]["id"], mid)
        self.assertEqual(result["source"], "keyword")
        self.assertEqual(result["matched"], "3月5日")
        self.assertEqual(result["score"], 4)

    def test_cat_question_does_not_hit_birthday(self):
        # 「我的猫叫什么」与「我的生日」只共享停用组「我的」→ 不得命中
        self.birthday_memory(keywords="我的生日")
        self.assertIsNone(self.store.match_memory_exact("我的猫叫什么"))

    def test_exact_containment_outranks_loose(self):
        # 完整匹配级别必须压过共享 bigram 松匹配。
        self.store.create_memory("user_info/birthday", "生日信息", keywords="我的生日")  # 宽松 2 分，id 小
        strict_id = self.store.create_memory(
            "user_info/birthday", "生日日期", keywords="生日是哪天"
        )  # 完整包含 5 分
        result = self.store.match_memory_exact("我生日是哪天")
        self.assertIsNotNone(result)
        self.assertEqual(result["memory"]["id"], strict_id)
        self.assertEqual(result["score"], 5)

    def test_exact_match_tier_beats_higher_loose_score(self):
        self.store.ensure_path("motion/forward", description="向前移动")
        exact_id = self.store.create_memory("motion/forward", "短语精确", keywords="机器人向前")
        self.store.create_memory("motion/forward", "长短语宽松", keywords="机器人现在马上向前移动")
        result = self.store.match_memory_exact("机器人向前移动")
        self.assertEqual(result["memory"]["id"], exact_id)
        self.assertEqual(result["source"], "keyword")

    def test_personal_fact_slot_blocks_cross_topic_loose_match(self):
        self.store.ensure_path("user_info/phone", description="联系号码")
        self.store.ensure_path("user_info/vehicle", description="车辆信息")
        phone_id = self.store.create_memory("user_info/phone", "用户手机号尾号", keywords="手机号后四位")
        plate_id = self.store.create_memory("user_info/vehicle", "用户车牌尾号", keywords="车牌后四位")
        result = self.store.match_memory_exact("我的车牌后四位是多少")
        self.assertEqual(result["memory"]["id"], plate_id)
        self.assertNotEqual(result["memory"]["id"], phone_id)

    def test_personal_fact_slot_distinguishes_pet_user_and_name_languages(self):
        self.store.ensure_path("user_info/pet", description="宠物信息")
        self.store.ensure_path("user_info/profile", description="用户资料")
        cat = self.store.create_memory("user_info/pet", "猫的名字", keywords="我家猫叫什么名字")
        user = self.store.create_memory("user_info/profile", "用户姓名", keywords="我叫什么名字,我的名字")
        self.store.create_memory("user_info/profile", "用户中文名字", keywords="我的中文名字")
        english = self.store.create_memory("user_info/profile", "用户英文名字", keywords="我的英文名字")
        self.assertEqual(self.store.match_memory_exact("我叫什么名字")["memory"]["id"], user)
        self.assertEqual(self.store.match_memory_exact("我的猫叫什么名字")["memory"]["id"], cat)
        self.assertEqual(self.store.match_memory_exact("我的英文名字是什么")["memory"]["id"], english)

    def test_personal_fact_slot_distinguishes_city_from_community(self):
        self.store.ensure_path("user_info/city", description="城市")
        self.store.ensure_path("user_info/address", description="住址")
        self.store.create_memory("user_info/city", "居住城市", keywords="所在城市")
        community = self.store.create_memory("user_info/address", "居住小区", keywords="住的小区")
        result = self.store.match_memory_exact("我住的小区在哪里")
        self.assertEqual(result["memory"]["id"], community)

    def test_same_fact_slot_prefers_later_created_value_not_touched_value(self):
        old = self.store.create_memory("user_info/birthday", "生日记录", keywords="我的生日是哪天")
        new = self.store.create_memory(
            "user_info/birthday", "生日更新", keywords="我的生日是哪天,生日日期是什么"
        )
        self.store.update_memory(old, keywords="我的生日是哪天", reply_text="旧值")
        result = self.store.match_memory_exact("我的生日是哪天")
        self.assertEqual(result["memory"]["id"], new)

    def test_short_keywords_do_not_join_loose_rule(self):
        # 长度 < 4 的 keyword 不参与宽松规则：单字没有 bigram；两字组若共享必然
        # 已被「完整包含」覆盖——不包含时不得凭空命中
        self.store.create_memory("user_info/birthday", "生日信息", keywords="走")
        self.assertIsNone(self.store.match_memory_exact("走起"))
        cat_id = self.store.create_memory("user_info/birthday", "喂猫", keywords="猫粮")
        self.assertIsNone(self.store.match_memory_exact("猫和粮"))  # 两字组「猫粮」未被包含
        # 对照：两字 keyword 被完整包含时照常精确命中（宽松规则只是不参与）
        result = self.store.match_memory_exact("猫粮多少钱")
        self.assertIsNotNone(result)
        self.assertEqual(result["memory"]["id"], cat_id)
        self.assertEqual(result["score"], 2)

    def test_stop_bigrams_alone_do_not_hit(self):
        # 停用组「我的」「什么」「帮我」各自不单独构成命中
        self.birthday_memory(keywords="我的生日")
        self.assertIsNone(self.store.match_memory_exact("我的猫叫什么"))  # 我的
        self.store.create_memory("user_info/birthday", "意思信息", keywords="什么意思")
        self.assertIsNone(self.store.match_memory_exact("什么都不知道"))  # 什么
        self.store.create_memory("user_info/birthday", "拍照信息", keywords="帮我拍照")
        self.assertIsNone(self.store.match_memory_exact("帮我去拿快递"))  # 帮我

    def test_empty_keywords_empty_input_and_no_memories_unchanged(self):
        # 无记忆 → None
        self.assertIsNone(self.store.match_memory_exact("我生日是哪天"))
        # 空 keywords：只剩 title，与输入无包含关系 → None（宽松规则不碰 title）
        self.store.create_memory("user_info/birthday", "生日信息", keywords="")
        self.assertIsNone(self.store.match_memory_exact("我生日是哪天"))
        # 空输入 / 纯空白 → None
        self.assertIsNone(self.store.match_memory_exact(""))
        self.assertIsNone(self.store.match_memory_exact("   "))

    def test_loose_hit_returns_keyword_as_matched_and_keyword_source(self):
        self.birthday_memory(keywords="我的生日")
        result = self.store.match_memory_exact("我什么时候生日")
        self.assertIsNotNone(result)
        self.assertEqual(result["source"], "keyword")
        self.assertEqual(result["matched"], "我的生日")  # 宽松命中 matched=触发命中的 keyword
        self.assertEqual(result["score"], 2)

    def test_higher_loose_score_wins(self):
        # 两条都是宽松候选：共享 bigram 多者分高（4×2=8 > 1×2=2）
        self.store.create_memory("user_info/birthday", "生日信息", keywords="我的生日")
        high_id = self.store.create_memory(
            "user_info/birthday", "生日哪天信息", keywords="我的生日是哪天"
        )
        result = self.store.match_memory_exact("我生日是哪天")
        self.assertIsNotNone(result)
        self.assertEqual(result["memory"]["id"], high_id)
        self.assertEqual(result["score"], 8)

    def test_three_char_keyword_stays_strict_only(self):
        # 偏差守护（0045）：len=3 的 keyword 不参与宽松规则——否则「往前挪一点」会
        # 在确定性层抢走 TestSemanticRecall（往前走）的输入，破坏受保护用例
        self.store.ensure_path("motion", description="移动")
        self.store.create_memory("motion", "向前走信息", keywords="往前走")
        self.assertIsNone(self.store.match_memory_exact("往前挪一点"))
        # 对照：完整包含时照常精确命中
        result = self.store.match_memory_exact("往前走呀")
        self.assertIsNotNone(result)
        self.assertEqual(result["matched"], "往前走")


if __name__ == "__main__":
    unittest.main()


class TestStaleAgentJobReaper(unittest.TestCase):
    """0050：卡在 running 的 agent_job 会被回收成 failed。实测有个僵死任务让后续
    每一轮"等待空闲"都白等满超时；UI 也会永久显示它在跑。"""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.store = MemoryStore(os.path.join(self.dir, "m.db"))

    def tearDown(self):
        self.store.close()

    def _job(self, ts):
        with self.store._lock:
            cur = self.store._conn.execute(
                "INSERT INTO agent_job (ts, trigger, status, summary, transcript) VALUES (?,?,?,?,?)",
                (ts, "miss", "running", "", ""),
            )
            self.store._conn.commit()
        return int(cur.lastrowid)

    def test_old_running_job_is_reaped(self):
        from datetime import datetime, timedelta
        old = (datetime.now() - timedelta(seconds=3600)).isoformat(timespec="seconds")
        jid = self._job(old)
        self.assertEqual(self.store.reap_stale_agent_jobs(600), 1)
        row = [j for j in self.store.recent_agent_jobs(limit=5) if j["id"] == jid][0]
        self.assertEqual(row["status"], "failed")

    def test_fresh_running_job_is_untouched(self):
        from datetime import datetime
        jid = self._job(datetime.now().isoformat(timespec="seconds"))
        self.assertEqual(self.store.reap_stale_agent_jobs(600), 0)
        row = [j for j in self.store.recent_agent_jobs(limit=5) if j["id"] == jid][0]
        self.assertEqual(row["status"], "running")

    def test_finished_jobs_are_not_touched(self):
        from datetime import datetime, timedelta
        old = (datetime.now() - timedelta(seconds=3600)).isoformat(timespec="seconds")
        jid = self._job(old)
        self.store.finish_agent_job(jid, "done", "ok")
        self.assertEqual(self.store.reap_stale_agent_jobs(600), 0)
        self.assertEqual([j for j in self.store.recent_agent_jobs(limit=5) if j["id"] == jid][0]["status"], "done")

    def test_reap_never_raises_on_closed_store(self):
        self.store.close()
        self.assertEqual(self.store.reap_stale_agent_jobs(600), 0)


# ---- 0052：fact_scan（idle 隐式事实提取的水位线） ----------------------------

class TestFactScan(StoreTestCase):
    def test_new_db_creates_fact_scan_table_and_survives_reopen(self):
        # 全新库：建表随 _SCHEMA 一起跑，get 不抛；重开库（CREATE TABLE IF NOT EXISTS）不炸
        self.assertEqual(
            self.store.get_fact_scan(),
            {"scanned_until": 0, "updated_at": ""},
        )
        self.store.close()
        again = MemoryStore(self.db_path)
        try:
            self.assertEqual(
                again.get_fact_scan(),
                {"scanned_until": 0, "updated_at": ""},
            )
        finally:
            again.close()

    def test_get_fact_scan_defaults(self):
        data = self.store.get_fact_scan()
        self.assertEqual(data["scanned_until"], 0)
        self.assertEqual(data["updated_at"], "")

    def test_set_get_roundtrip(self):
        written = self.store.set_fact_scan(7)
        self.assertEqual(written["scanned_until"], 7)
        self.assertRegex(written["updated_at"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}$")
        self.assertEqual(self.store.get_fact_scan(), written)
        # 覆盖写：新值生效
        again = self.store.set_fact_scan(42)
        self.assertEqual(again["scanned_until"], 42)
        self.assertEqual(self.store.get_fact_scan()["scanned_until"], 42)

    def test_upsert_keeps_single_row(self):
        self.store.set_fact_scan(1)
        self.store.set_fact_scan(2)
        conn = sqlite3.connect(self.db_path)
        try:
            count = conn.execute("SELECT COUNT(*) FROM fact_scan").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(count, 1)  # UPSERT：永远只有 id=1 一行
        self.assertEqual(self.store.get_fact_scan()["scanned_until"], 2)
