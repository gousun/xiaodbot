from __future__ import annotations

import os
import tempfile
import unittest

from fact_evidence_index import FactEvidenceIndex
from fact_recall import recall_user_facts
from memory_store import MemoryStore


class FactEvidenceIndexTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.source_path = os.path.join(self.tmp.name, "source.sqlite3")
        self.index_path = os.path.join(self.tmp.name, "shadow.sqlite3")
        self.store = MemoryStore(self.source_path)
        self.index = FactEvidenceIndex(self.index_path, page_size=7)

    def tearDown(self):
        self.index.close()
        self.store.close()
        self.tmp.cleanup()

    def test_explicit_index_finds_early_user_fact_after_recent_window(self):
        early = self.store.append_turn("user", "我的生日是合成最早日期")
        for i in range(605):
            self.store.append_turn("user", f"普通对话记录{i}")
        self.store.append_turn("assistant", "助手说生日是合成助手日期")
        self.assertIsNone(recall_user_facts("我的生日是哪天？", self.store))
        self.index.rebuild(self.store)
        result = recall_user_facts("我的生日是哪天？", self.store,
                                   evidence_index=self.index)
        self.assertEqual(result["source_turn_ids"], [early])
        self.assertEqual(result["reply_text"], "我的生日是合成最早日期")

    def test_shadow_comparison_matches_default_for_recent_guarded_cases(self):
        self.store.append_turn("user", "我的生日是合成日期甲")
        self.store.append_turn("user", "朋友的生日是合成朋友日期")
        self.store.append_turn("user", "我的幸运数字是合成数字17")
        self.store.append_turn("assistant", "用户生日是合成助手日期")
        self.index.rebuild(self.store)
        for query in ("我的生日是哪天？", "朋友的生日是哪天？", "我的幸运数字是几？",
                      "你叫什么名字？"):
            with self.subTest(query=query):
                baseline = recall_user_facts(query, self.store)
                shadow = recall_user_facts(query, self.store, evidence_index=self.index)
                self.assertEqual(
                    None if baseline is None else (baseline["reply_text"], baseline["source_turn_ids"]),
                    None if shadow is None else (shadow["reply_text"], shadow["source_turn_ids"]),
                )

    def test_topic_index_preserves_existing_subject_and_slot_guards(self):
        self.store.append_turn("user", "我的名字叫合成人名")
        sister = self.store.append_turn("user", "我妹妹的名字叫合成妹妹名")
        cat = self.store.append_turn("user", "我家猫的名字叫合成猫名")
        dog = self.store.append_turn("user", "我家狗的名字叫合成狗名")
        favorite = self.store.append_turn("user", "我最喜欢的数字是合成数字29")
        lucky = self.store.append_turn("user", "我的幸运数字是合成数字17")
        self.store.append_turn("user", "我的生日是合成日期甲")
        corrected = self.store.append_turn("user", "我更正一下，生日是合成日期乙")
        self.store.append_turn("user", "我的生日不是合成日期乙")
        self.store.append_turn("user", "我不确定自己的生日")
        self.store.append_turn("user", "引用：‘我的生日是合成引用日期’")
        self.store.append_turn("assistant", "你的生日是合成助手日期")
        self.index.rebuild(self.store)
        self.assertEqual(recall_user_facts("我妹妹叫什么？", self.store,
                                           evidence_index=self.index)["source_turn_ids"], [sister])
        self.assertEqual(recall_user_facts("我家猫叫什么名字？", self.store,
                                           evidence_index=self.index)["source_turn_ids"], [cat])
        self.assertEqual(recall_user_facts("狗狗叫什么？", self.store,
                                           evidence_index=self.index)["source_turn_ids"], [dog])
        self.assertEqual(recall_user_facts("我的幸运数字是几？", self.store,
                                           evidence_index=self.index)["source_turn_ids"], [lucky])
        self.assertEqual(recall_user_facts("我最喜欢数字是多少？", self.store,
                                           evidence_index=self.index)["source_turn_ids"], [favorite])
        self.assertIsNone(recall_user_facts("我的生日是哪天？", self.store,
                                            evidence_index=self.index))
        self.assertIsNone(recall_user_facts("我的护照编号是多少？", self.store,
                                            evidence_index=self.index))

    def test_correction_is_kept_but_later_denial_retracts_and_scopes_subject(self):
        # A clean correction remains evidence when no later revocation exists.
        self.store.append_turn("user", "我的生日是合成旧日期")
        corrected = self.store.append_turn(
            "user", "我的生日不是合成旧日期，而是合成确定日期"
        )
        self.index.rebuild(self.store)
        for enabled in (False, True):
            result = recall_user_facts(
                "我的生日是哪天？", self.store,
                evidence_index=self.index if enabled else None,
            )
            self.assertEqual(result["source_turn_ids"], [corrected])
            self.assertIn("合成确定日期", result["reply_text"])

        # A relative's denial cannot retract the user's own same-topic evidence.
        self.store.append_turn("user", "我妹妹的生日不是合成日期")
        self.index.sync(self.store)
        for enabled in (False, True):
            result = recall_user_facts(
                "我的生日是哪天？", self.store,
                evidence_index=self.index if enabled else None,
            )
            self.assertEqual(result["source_turn_ids"], [corrected])

    def test_same_family_role_retraction_only_clears_that_relative(self):
        sister = self.store.append_turn("user", "我妹妹的生日是合成妹妹日期")
        self.store.append_turn("user", "我弟弟的生日是合成弟弟日期")
        self.store.append_turn("user", "我妹妹的生日不确定")
        self.index.rebuild(self.store)
        for enabled in (False, True):
            self.assertIsNone(recall_user_facts(
                "我妹妹生日是哪天？", self.store,
                evidence_index=self.index if enabled else None,
            ))
            brother = recall_user_facts(
                "我弟弟生日是哪天？", self.store,
                evidence_index=self.index if enabled else None,
            )
            self.assertEqual(brother["source_turn_ids"], [sister + 1])

    def test_family_query_does_not_borrow_user_value_and_question_denial_is_not_retraction(self):
        sister = self.store.append_turn("user", "我妹妹的生日是合成妹妹日期")
        self.store.append_turn("user", "我的生日是合成自己的日期")
        self.store.append_turn("user", "我的生日不是合成自己的日期吗")
        self.index.rebuild(self.store)
        for enabled in (False, True):
            result = recall_user_facts(
                "我妹妹生日是哪天？", self.store,
                evidence_index=self.index if enabled else None,
            )
            self.assertEqual(result["source_turn_ids"], [sister])
            own = recall_user_facts(
                "我的生日是哪天？", self.store,
                evidence_index=self.index if enabled else None,
            )
            self.assertEqual(own["source_turn_ids"], [sister + 1])

    def test_incremental_sync_is_idempotent_and_rebuild_sets_snapshot_watermark(self):
        one = self.store.append_turn("user", "我的生日是合成日期甲")
        assistant = self.store.append_turn("assistant", "我记下了")
        self.assertEqual(self.index.rebuild(self.store), assistant)
        next_turn = self.store.append_turn("user", "我喜欢的颜色是合成颜色甲")
        self.assertEqual(self.index.sync(self.store), next_turn)
        self.assertEqual(self.index.sync(self.store), next_turn)
        count = self.index._conn.execute("SELECT COUNT(*) FROM fact_evidence").fetchone()[0]
        self.assertEqual(count, 2)
        self.assertEqual(self.index.topic_rows(self.store, ["birthday"])[0]["id"], one)

    def test_failed_rebuild_rolls_back_and_source_edit_is_rejected_as_evidence(self):
        original = self.store.append_turn("user", "我的生日是合成日期旧")
        self.index.rebuild(self.store)

        class BrokenSource:
            def __getattr__(self, name):
                return getattr(self_outer.store, name)

            def iter_user_conversation_rows(self, **kwargs):
                yield {"id": original, "role": "user", "text": "破坏性替代", "ts": "x"}
                raise RuntimeError("simulated interrupted rebuild")

        self_outer = self
        with self.assertRaises(RuntimeError):
            self.index.rebuild(BrokenSource())
        result = recall_user_facts("我的生日是哪天？", self.store,
                                   evidence_index=self.index)
        self.assertEqual(result["source_turn_ids"], [original])
        self.store._conn.execute("UPDATE conversation SET text = ? WHERE id = ?",
                                 ("我的生日是合成日期新", original))
        self.store._conn.commit()
        edited = recall_user_facts("我的生日是哪天？", self.store,
                                   evidence_index=self.index)
        self.assertEqual(edited["source_turn_ids"], [original])
        self.assertIn("合成日期新", edited["reply_text"])
        self.assertNotIn("合成日期旧", edited["reply_text"])

    def test_source_binding_and_shadow_path_are_checked(self):
        other = MemoryStore(os.path.join(self.tmp.name, "other.sqlite3"))
        try:
            self.index.rebuild(self.store)
            with self.assertRaisesRegex(ValueError, "different conversation source"):
                self.index.topic_rows(other, ["birthday"])
            before = {row[0] for row in self.store._conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )}
            with self.assertRaisesRegex(ValueError, "dedicated fact evidence index"):
                FactEvidenceIndex(self.source_path).rebuild(self.store)
            after = {row[0] for row in self.store._conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )}
            self.assertEqual(after, before)
        finally:
            other.close()

    def test_independent_in_memory_sources_have_distinct_bindings(self):
        first = MemoryStore(":memory:")
        second = MemoryStore(":memory:")
        index = FactEvidenceIndex(":memory:")
        try:
            first.append_turn("user", "我的生日是合成日期")
            second.append_turn("user", "我的生日是合成日期")
            index.rebuild(first)
            self.assertNotEqual(first.conversation_source_identity(),
                                second.conversation_source_identity())
            with self.assertRaisesRegex(ValueError, "different conversation source"):
                index.topic_rows(second, ["birthday"])
        finally:
            index.close()
            first.close()
            second.close()

    def test_uncertainty_guard_matches_recent_and_indexed_paths(self):
        for text in ("我的生日可能是合成日期甲", "我大概是合成日期乙出生",
                     "我不确定自己的生日", "我的生日我记不清"):
            self.store.append_turn("user", text)
        self.index.rebuild(self.store)
        self.assertIsNone(recall_user_facts("我的生日是哪天？", self.store))
        self.assertIsNone(recall_user_facts("我的生日是哪天？", self.store,
                                            evidence_index=self.index))
        self.store.append_turn("user", "我的生日是合成旧日期乙")
        for i in range(605):
            self.store.append_turn("user", f"另一段无关闲聊{i}")
        self.store.append_turn("user", "我不确定自己的生日")
        self.index.rebuild(self.store)
        self.assertIsNone(recall_user_facts("我的生日是哪天？", self.store))
        self.assertIsNone(recall_user_facts("我的生日是哪天？", self.store,
                                            evidence_index=self.index))

    def test_late_old_fact_retraction_and_uncertainty_match_both_paths(self):
        self.store.append_turn("user", "我的生日是合成旧日期")
        for i in range(605):
            self.store.append_turn("user", f"无关闲聊{i}")
        self.store.append_turn("user", "我的生日不是合成旧日期")
        self.index.rebuild(self.store)
        self.assertIsNone(recall_user_facts("我的生日是哪天？", self.store))
        self.assertIsNone(recall_user_facts("我的生日是哪天？", self.store,
                                            evidence_index=self.index))

    def test_narrow_preference_revocation_keeps_unrelated_preference(self):
        coffee = self.store.append_turn("user", "我喜欢喝合成咖啡")
        tea = self.store.append_turn("user", "我还喜欢喝合成绿茶")
        self.index.rebuild(self.store)
        self.store.append_turn("user", "我不喜欢合成绿茶")
        self.index.sync(self.store)
        for enabled in (False, True):
            result = recall_user_facts(
                "我喜欢喝什么？", self.store,
                evidence_index=self.index if enabled else None,
            )
            self.assertEqual(result["source_turn_ids"], [coffee])
            self.assertNotIn(tea, result["source_turn_ids"])

    def test_sync_rebuilds_when_source_high_watermark_rolls_back(self):
        old = self.store.append_turn("user", "我的生日是合成旧日期")
        self.index.rebuild(self.store)
        self.store.append_turn("user", "我的生日是合成后续日期")
        self.index.sync(self.store)
        with self.store._lock:
            self.store._conn.execute("DELETE FROM conversation WHERE id > ?", (old,))
            self.store._conn.commit()
        self.assertEqual(self.index.sync(self.store), old)
        result = recall_user_facts("我的生日是哪天？", self.store,
                                   evidence_index=self.index)
        self.assertEqual(result["source_turn_ids"], [old])
        self.assertNotIn("合成后续日期", result["reply_text"])


if __name__ == "__main__":
    unittest.main()
