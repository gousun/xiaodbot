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
        self.assertIsNone(mem["satisfaction"])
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

    def test_set_satisfaction_values(self):
        mid = self.store.create_memory("greeting/hello", "t")
        self.store.set_satisfaction(mid, True)
        self.assertEqual(self.store.get_memory(mid)["satisfaction"], 1)
        self.store.set_satisfaction(mid, False)
        self.assertEqual(self.store.get_memory(mid)["satisfaction"], 0)
        with self.assertRaises(ValueError):
            self.store.set_satisfaction(mid, "yes")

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
              satisfaction INTEGER,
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
                " need_agent, notes, hit_count, satisfaction, created_at, updated_at)"
                " VALUES ('g', '老记忆', '', '', NULL, 0, '', 0, NULL,"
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


if __name__ == "__main__":
    unittest.main()
