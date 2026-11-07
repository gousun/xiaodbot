from __future__ import annotations

import os
import sqlite3
import tempfile
import time
import unittest
import threading
from types import SimpleNamespace
from unittest.mock import patch

from entity_recall import mentions, parse_user_text, stable_entity_id
from keyword_index import KeywordIndex
from keyword_index_runtime import KeywordIndexRuntime
from memory_store import MemoryStore
from memory_facts import parse_temporal


class KeywordIndexTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = MemoryStore(os.path.join(self.tmp.name, "source.sqlite3"))
        self.index = KeywordIndex(os.path.join(self.tmp.name, "people.keywords.db"), page_size=3)

    def tearDown(self):
        self.index.close()
        self.store.close()
        self.tmp.cleanup()

    def test_parser_is_conservative_and_handles_frozen_chinese_patterns(self):
        parsed = parse_user_text("我的同事张三喜欢草莓。老张就是同事张三。")
        self.assertEqual([(e["kind"], e.get("name"), e["text"]) for e in parsed], [
            ("introduce", "张三", "我的同事张三"),
            ("alias", "张三", "老张就是同事张三"),
            ("attribute", "张三", "我的同事张三喜欢草莓"),
        ])
        self.assertEqual(parse_user_text("张三是我的邻居")[0]["text"], "张三是我的邻居")
        self.assertEqual(parse_user_text("张三不喜欢辣" )[0]["negated"], True)
        multi = parse_user_text("我的朋友陈禾喜欢苹果，不喜欢芒果。")
        self.assertEqual([(e["value"], e["negated"]) for e in multi if e["kind"] == "attribute"],
                         [("苹果", False), ("芒果", True)])
        spicy = parse_user_text("我的同事林珊喜欢清淡食物，不吃辣。")
        self.assertEqual([(e["value"], e["negated"]) for e in spicy if e["kind"] == "attribute"],
                         [("清淡食物", False), ("辣", True)])
        for text in ("张三喜欢草莓吗？", "假设张三喜欢草莓", "比如张三喜欢草莓", "张三说‘我喜欢辣’"):
            self.assertEqual(parse_user_text(text), [], text)
        self.assertEqual(parse_user_text("我的同事张三丰喜欢草莓。")[0]["name"], "张三丰")
        self.assertEqual(parse_user_text("更正一下：陈禾现在喜欢梨，不喜欢苹果了。")[1]["value"], "苹果")
        self.assertEqual(parse_user_text("顾宁确实喜欢乌龙茶。")[0]["value"], "乌龙茶")
        self.assertEqual(mentions("陈禾现在喜欢什么？", ["陈禾"]), ["陈禾"])
        for query in ("陈禾还喜欢咖啡吗？", "陈禾仍然喜欢咖啡吗？", "陈禾最近还喜欢咖啡吗？",
                      "陈禾已经喜欢咖啡了吗？", "陈禾现在还爱喝咖啡吗？"):
            self.assertEqual(mentions(query, ["陈禾"]), ["陈禾"], query)
        self.assertEqual(mentions("陈禾丰还喜欢咖啡吗？", ["陈禾"]), [])
        self.assertEqual(mentions("陈禾丰还喜欢咖啡吗？", ["陈禾丰"]), ["陈禾丰"])
        self.assertEqual(mentions("陈禾山还喜欢咖啡吗？", ["陈禾"]), [])
        self.assertEqual(mentions("陈禾对芒果的态度如何", ["陈禾"]), ["陈禾"])
        self.assertEqual(mentions("林珊和周明各自喜欢什么水果？", ["林珊", "周明"]), ["林珊", "周明"])
        self.assertEqual(mentions("你还记得我同事林珊不吃什么吗？", ["林珊"]), ["林珊"])
        self.assertEqual(mentions("陈禾见面", ["陈禾"]), ["陈禾"])
        mixed = parse_user_text("我的同事顾宁喜欢乌龙茶，我的朋友陈禾喜欢芒果，喜欢苹果。")
        inherited = [e for e in mixed if e["kind"] == "attribute" and e["text"] == "喜欢苹果"]
        self.assertFalse(inherited, "bare preference in a multi-person utterance must not borrow the first subject")

    def test_adverbial_preference_queries_survive_partial_scope_retraction(self):
        self.store.append_turn("user", "我的朋友陈禾喜欢苹果，也喜欢咖啡。")
        self.index.rebuild(self.store)
        for query in ("陈禾还喜欢咖啡吗？", "陈禾仍然喜欢咖啡吗？", "陈禾现在还爱喝咖啡吗？"):
            result = self.index.recall(query, self.store)
            self.assertTrue(result and result["entities"], query)
            self.assertTrue(any("咖啡" in source["text"] for source in result["entities"][0]["sources"]), query)
        self.store.append_turn("user", "忘记陈禾的水果偏好")
        self.index.sync(self.store)
        for query in ("陈禾还喜欢咖啡吗？", "陈禾仍然喜欢咖啡吗？", "陈禾现在还爱喝咖啡吗？"):
            result = self.index.recall(query, self.store)
            self.assertTrue(result and result["entities"], query)
            self.assertTrue(any("咖啡" in source["text"] for source in result["entities"][0]["sources"]), query)

    def test_fine_grained_preferences_and_temporal_semantics(self):
        events = parse_user_text("我的朋友陈禾喜欢苹果，不喜欢芒果。")
        attrs = [e for e in events if e["kind"] == "attribute"]
        self.assertEqual({e["scope"] for e in attrs}, {"preference:fruit"})
        self.assertEqual({e["object_value"] for e in attrs}, {"苹果", "芒果"})
        retract = [e for e in parse_user_text("忘记陈禾的水果偏好") if e["kind"] == "retract"][0]
        self.assertEqual(retract["scope"], "preference:fruit")
        ambiguous = [e for e in parse_user_text("忘记陈禾的饮食偏好") if e["kind"] == "retract"][0]
        self.assertTrue(ambiguous["ambiguous"])
        yesterday = parse_temporal("昨天陈禾参加活动", "2026-10-19T14:20:00")
        self.assertEqual((yesterday["valid_from"], yesterday["precision"]), ("2026-10-18", "day"))
        plan = parse_temporal("下周计划搬家", "2026-10-19T14:20:00")
        self.assertEqual(plan["temporal_kind"], "future_plan")
        old_news = parse_temporal("2019年8月搬到了杭州", "2026-10-19")
        self.assertEqual(old_news["valid_from"], "2019-08-01")
        self.assertEqual((old_news["valid_to"], old_news["precision"]), ("2019-08-31", "month"))
        residence = parse_temporal("2025年8月搬到杭州", "2026-10-19", fact_type="state")
        self.assertEqual((residence["time_start"], residence["time_end"], residence["precision"]),
                         ("2025-08-01", "2025-08-31", "month"))
        self.assertIsNone(residence["valid_to"], "mention precision is not the end of residence validity")
        weekend = parse_temporal("上周末参加展会", "2026-10-19")
        self.assertEqual((weekend["valid_from"], weekend["valid_to"], weekend["precision"]),
                         ("2026-10-17", "2026-10-18", "weekend"))
        self.assertEqual(parse_temporal("明天约定搬家", "2026-10-19")["temporal_kind"], "future_plan")

    def test_explicit_object_correction_preserves_other_preferences(self):
        self.store.append_turn("user", "我的朋友陈禾喜欢苹果，也喜欢咖啡。")
        self.store.append_turn("user", "把陈禾喜欢苹果更正为喜欢橙子。")
        self.index.rebuild(self.store)
        current = self.index.recall("陈禾喜欢什么", self.store)["entities"][0]["sources"]
        self.assertTrue(any("喜欢咖啡" in s["text"] for s in current))
        self.assertTrue(any("橙子" in s["text"] and s["status"] == "current" for s in current))
        history = self.index.recall("陈禾以前喜欢什么", self.store, history=True)["entities"][0]["sources"]
        self.assertTrue(any("苹果" in s["text"] and s["status"] == "historical" for s in history))

    def test_omitted_subject_correction_keeps_both_original_source_events(self):
        self.store.append_turn("user", "我的朋友陈禾喜欢苹果，也喜欢咖啡。")
        correction = "陈禾不再喜欢苹果，改喜欢橙子。"
        turn = self.store.append_turn("user", correction)
        self.index.rebuild(self.store)
        rows = self.index._conn.execute(
            "SELECT value,negated,status,text,source_turn_id FROM entity_evidence "
            "WHERE topic='preference' ORDER BY evidence_id").fetchall()
        changed = [r for r in rows if r["source_turn_id"] == turn]
        evidence_text = "陈禾不再喜欢苹果，改喜欢橙子"
        self.assertEqual({(r["value"], r["negated"], r["status"], r["text"]) for r in changed}, {
            ("苹果", 1, "historical", evidence_text), ("橙子", 0, "current", evidence_text)})
        current = self.index.recall("陈禾喜欢什么", self.store)["entities"][0]["sources"]
        self.assertTrue(any("咖啡" in s["text"] for s in current))
        self.assertTrue(any("橙子" in s["text"] for s in current))
        apple = self.index._conn.execute(
            "SELECT status FROM entity_evidence WHERE topic='preference' AND object_value='苹果' "
            "AND source_turn_id<>? ORDER BY evidence_id DESC LIMIT 1", (turn,)).fetchone()
        self.assertEqual(apple["status"], "historical")

    def test_partial_scope_retraction_does_not_suppress_other_preference_scopes(self):
        self.store.append_turn("user", "我的朋友陈禾喜欢苹果，也喜欢咖啡。")
        self.index.rebuild(self.store)
        self.store.append_turn("user", "忘记陈禾的水果偏好。")
        self.index.sync(self.store)
        entry = self.index.recall("陈禾喜欢什么", self.store)["entities"][0]
        self.assertIn("preference:fruit", entry["retracted_scopes"])
        self.assertNotIn("preference", entry["retracted_topics"])
        self.assertTrue(any("咖啡" in s["text"] for s in entry["sources"]))

    def test_explicit_relationship_is_one_hop_and_source_verified(self):
        self.store.append_turn("user", "我的同事张三喜欢草莓。")
        self.store.append_turn("user", "我的朋友李四喜欢苹果。")
        relation_turn = self.store.append_turn("user", "张三和李四是朋友。")
        self.index.rebuild(self.store)
        result = self.index.recall("张三的朋友是谁", self.store)
        rels = result["entities"][0]["relationships"]
        self.assertEqual([(r["to_name"], r["relation_type"]) for r in rels], [("李四", "朋友")])
        self.assertEqual(rels[0]["source_turn_id"], relation_turn)
        self.assertTrue(rels[0]["evidence_id"])
        self.assertEqual(rels[0]["turn_id"], relation_turn)
        relation_source = self.index._conn.execute(
            "SELECT * FROM entity_evidence WHERE evidence_id=?", (int(rels[0]["evidence_id"]),)).fetchone()
        self.assertEqual(relation_source["topic"], "relationship")
        self.assertEqual(relation_source["source_hash"], rels[0]["source_hash"])
        relation_row = self.index._conn.execute(
            "SELECT timestamp FROM entity_relation WHERE relation_id=?", (int(rels[0]["relation_id"]),)).fetchone()
        self.assertIsNone(rels[0]["valid_from"], "record time must not be fabricated as fact start")
        self.assertEqual(rels[0]["recorded_at"], relation_row["timestamp"])
        source_turn = self.store.get_user_conversation_rows_by_ids([relation_turn])[relation_turn]
        self.assertEqual(source_turn["text"][rels[0]["source_start"]:rels[0]["source_end"]], rels[0]["text"])
        query_turn = self.store.append_turn("user", "张三和李四关系是什么？")
        rel_source = {key: rels[0][key] for key in
                      ("evidence_id", "turn_id", "topic", "text", "status")}
        self.assertTrue(self.index.record_retrieval({"entities": [{
            "entity_id": result["entities"][0]["entity_id"], "status": "resolved",
            "sources": [rel_source]}]}, query_turn, self.store))
        self.assertTrue(result["entities"][0]["evidence"])
        self.assertEqual(result["entities"][0]["evidence"][0]["source_type"], "person")

    def test_relationship_is_suppressed_when_other_endpoint_anchor_is_edited_or_deleted(self):
        for mutation in ("edit", "delete"):
            with self.subTest(mutation=mutation):
                self.store.close()
                self.index.close()
                self.tmp.cleanup()
                self.tmp = tempfile.TemporaryDirectory()
                self.store = MemoryStore(os.path.join(self.tmp.name, "source.sqlite3"))
                self.index = KeywordIndex(os.path.join(self.tmp.name, "people.keywords.db"))
                self.store.append_turn("user", "我的朋友陈禾喜欢苹果")
                other_anchor = self.store.append_turn("user", "我的同事李华喜欢咖啡")
                self.store.append_turn("user", "陈禾的同事是李华")
                self.index.rebuild(self.store)
                if mutation == "edit":
                    self.store._conn.execute("UPDATE conversation SET text=? WHERE id=?",
                                             ("我的同事王五喜欢咖啡", other_anchor))
                else:
                    self.store._conn.execute("DELETE FROM conversation WHERE id=?", (other_anchor,))
                self.store._conn.commit()
                result = self.index.recall("陈禾的同事是谁", self.store)
                self.assertTrue(result["entities"])
                self.assertEqual(result["entities"][0]["relationships"], [])

    def test_relationship_is_suppressed_when_its_source_turn_is_edited(self):
        self.store.append_turn("user", "我的朋友陈禾喜欢苹果")
        self.store.append_turn("user", "我的同事李华喜欢咖啡")
        relation_turn = self.store.append_turn("user", "陈禾的同事是李华")
        self.index.rebuild(self.store)
        self.store._conn.execute("UPDATE conversation SET text=? WHERE id=?",
                                 ("陈禾的朋友是李华", relation_turn))
        self.store._conn.commit()
        result = self.index.recall("陈禾的同事是谁", self.store)
        self.assertTrue(result["entities"])
        self.assertEqual(result["entities"][0]["relationships"], [])

    def test_ambiguous_relationship_endpoint_does_not_create_edge(self):
        self.store.append_turn("user", "我的朋友陈禾喜欢苹果")
        self.store.append_turn("user", "我的同事李华喜欢咖啡")
        self.store.append_turn("user", "我的朋友李华喜欢梨")
        self.store.append_turn("user", "陈禾的同事是李华")
        self.index.rebuild(self.store)
        self.assertEqual(self.index._conn.execute("SELECT COUNT(*) FROM entity_relation").fetchone()[0], 0)

    def test_explicit_relationship_cessation_retracts_current_edge_and_preserves_history(self):
        self.store.append_turn("user", "我的朋友陈禾喜欢苹果")
        self.store.append_turn("user", "我的同事李华喜欢咖啡")
        self.store.append_turn("user", "陈禾的同事是李华")
        self.index.rebuild(self.store)
        entity_id = self.index.recall("陈禾的同事是谁", self.store)["entities"][0]["entity_id"]
        initial = next(row for row in self.index.profile_candidates(self.store)
                       if row["entity_id"] == entity_id)
        selected = [source["evidence_id"] for source in initial["sources"]]
        self.assertTrue(self.index.save_profile(initial, selected, self.store,
            observed_evidence_version=initial["important_evidence_change"]["evidence_version"]))

        cease_turn = self.store.append_turn("user", "陈禾和李华不再是同事")
        self.index.sync(self.store)
        current = self.index.recall("陈禾的同事是谁", self.store)["entities"][0]
        self.assertEqual(current["relationships"], [])
        state = self.index._profile_state(entity_id)
        self.assertTrue(state["important_pending"])
        profile = self.index._conn.execute(
            "SELECT status FROM person_profile WHERE entity_id=? ORDER BY revision DESC LIMIT 1", (entity_id,)).fetchone()
        self.assertEqual(profile["status"], "stale")

        history = self.index.recall("陈禾以前的同事是谁", self.store)["entities"][0]
        self.assertEqual([r["relation_type"] for r in history["relationships"]], ["同事"])
        candidates = self.index.profile_candidates(self.store)
        self.assertTrue(candidates)
        candidate = next(row for row in candidates if row["entity_id"] == entity_id)
        self.assertTrue(candidate["important_evidence_change"]["pending"])
        self.assertEqual(candidate["important_evidence_change"]["source_turn_ids"], [cease_turn])
        evidence_ids = [source["evidence_id"] for source in candidate["sources"]]
        self.assertTrue(self.index.save_profile(candidate, evidence_ids, self.store,
            observed_evidence_version=candidate["important_evidence_change"]["evidence_version"]))
        self.assertFalse(self.index._profile_state(entity_id)["important_pending"])

        self.store._conn.execute("UPDATE conversation SET text=? WHERE id=?",
                                 ("陈禾和李华还是同事", cease_turn))
        self.store._conn.commit()
        invalidated_history = self.index.recall("陈禾以前的同事是谁", self.store)["entities"][0]
        self.assertEqual(invalidated_history["relationships"], [],
                         "a changed closure source must not validate historical edge status")

        correction_turn = self.store.append_turn("user", "更正之前的记录，陈禾和李华从来不是同事")
        self.index.sync(self.store)
        current = self.index.recall("陈禾的同事是谁", self.store)["entities"][0]
        history = self.index.recall("陈禾以前的同事是谁", self.store)["entities"][0]
        self.assertEqual(current["relationships"], [])
        self.assertEqual(history["relationships"], [], "retroactive denial also closes an earlier historical edge")
        self.assertEqual(self.index._conn.execute(
            "SELECT status FROM entity_relation WHERE relation_type='同事'").fetchone()[0], "retracted")
        self.assertTrue(self.index._profile_state(entity_id)["important_pending"])
        candidate = next(row for row in self.index.profile_candidates(self.store)
                         if row["entity_id"] == entity_id)
        self.assertEqual(candidate["important_evidence_change"]["source_turn_ids"], [correction_turn])
        self.assertTrue(self.index.save_profile(candidate,
            [source["evidence_id"] for source in candidate["sources"]], self.store,
            observed_evidence_version=candidate["important_evidence_change"]["evidence_version"]))
        self.assertFalse(self.index._profile_state(entity_id)["important_pending"])

    def test_explicit_relationship_denial_removes_edge_without_claiming_history(self):
        self.store.append_turn("user", "我的朋友陈禾喜欢苹果")
        self.store.append_turn("user", "我的同事李华喜欢咖啡")
        self.store.append_turn("user", "陈禾的同事是李华")
        self.index.rebuild(self.store)
        denial = self.store.append_turn("user", "陈禾的同事不是李华")
        self.index.sync(self.store)
        current = self.index.recall("陈禾的同事是谁", self.store)["entities"][0]
        history = self.index.recall("陈禾以前的同事是谁", self.store)["entities"][0]
        self.assertEqual(current["relationships"], [])
        self.assertEqual(history["relationships"], [])
        evidence = self.index._conn.execute(
            "SELECT event_kind,status FROM entity_evidence WHERE source_turn_id=? AND topic='relationship' LIMIT 1",
            (denial,)).fetchone()
        self.assertEqual(tuple(evidence), ("relation_retract", "retracted"))

    def test_residence_uses_valid_time_and_participation_relationship(self):
        self.store.append_turn("user", "我的朋友陈禾喜欢苹果。")
        self.store.append_turn("user", "我的同事李华喜欢咖啡。")
        self.store.append_turn("user", "陈禾2025年8月搬到杭州。")
        self.store.append_turn("user", "去年陈禾住在北京。")
        self.store.append_turn("user", "陈禾和李华上周一起参加了机器人展。")
        self.store.append_turn("user", "陈禾的同事是李华。")
        self.index.rebuild(self.store)
        now = self.index.recall("陈禾住哪", self.store)
        current = [s for s in now["entities"][0]["sources"] if s["topic"] == "residence"]
        self.assertEqual([s["text"] for s in current], ["陈禾2025年8月搬到杭州"])
        past = self.index.recall("陈禾2025年3月住哪", self.store)
        past_places = [s for s in past["entities"][0]["sources"] if s["topic"] == "residence"]
        self.assertEqual([s["text"] for s in past_places], ["去年陈禾住在北京"])
        relations = now["entities"][0]["relationships"]
        self.assertTrue(any(r["relation_type"].startswith("共同参与活动:机器人展") for r in relations), relations)
        self.assertTrue(any(r["relation_type"] == "同事" for r in relations), relations)

    def test_v6_upgrade_rebuilds_old_watermark_and_preserves_profile_counts(self):
        turns = [
            self.store.append_turn("user", "我的朋友陈禾喜欢苹果。"),
            self.store.append_turn("user", "我的同事李华喜欢咖啡。"),
            self.store.append_turn("user", "陈禾的同事是李华。"),
            self.store.append_turn("user", "陈禾2025年1月搬到北京。"),
            self.store.append_turn("user", "陈禾2026年8月搬到杭州。"),
        ]
        source_identity = self.index._verify_path(self.store)
        entity_id = stable_entity_id(source_identity, turns[0], "朋友", "陈禾")
        path = os.path.join(self.tmp.name, "legacy.keywords.db")
        conn = sqlite3.connect(path)
        conn.executescript("""
            CREATE TABLE keyword_index_meta(id INTEGER PRIMARY KEY,schema_version INTEGER NOT NULL,source_identity TEXT,source_watermark INTEGER NOT NULL DEFAULT 0,watermark INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE entity(entity_id TEXT PRIMARY KEY,name TEXT NOT NULL,name_norm TEXT NOT NULL,qualifier TEXT NOT NULL,anchor_turn_id INTEGER NOT NULL,anchor_hash TEXT NOT NULL);
            CREATE TABLE entity_alias(alias_norm TEXT,alias TEXT,entity_id TEXT,source_turn_id INTEGER,source_hash TEXT,PRIMARY KEY(alias_norm,entity_id));
            CREATE TABLE entity_evidence(evidence_id INTEGER PRIMARY KEY,entity_id TEXT,source_turn_id INTEGER,source_hash TEXT,timestamp TEXT,memory_id INTEGER,topic TEXT,value TEXT,negated INTEGER,event_kind TEXT,status TEXT,text TEXT,source_start INTEGER,source_end INTEGER);
            CREATE TABLE source_row(turn_id INTEGER PRIMARY KEY,source_hash TEXT,timestamp TEXT,memory_id INTEGER,outcome TEXT);
            CREATE TABLE person_profile_state(entity_id TEXT PRIMARY KEY,retrieval_count INTEGER NOT NULL DEFAULT 0,generated_count INTEGER NOT NULL DEFAULT 0,evidence_version INTEGER NOT NULL DEFAULT 0);
        """)
        conn.execute("INSERT INTO keyword_index_meta(id,schema_version,source_watermark,watermark) VALUES(1,6,?,?)", (turns[-1], turns[-1]))
        conn.execute("INSERT INTO person_profile_state(entity_id,retrieval_count,generated_count,evidence_version) VALUES(?,17,10,3)", (entity_id,))
        conn.commit()
        conn.close()
        migrated = KeywordIndex(path)
        try:
            state = migrated._conn.execute("SELECT retrieval_count,generated_count,evidence_version FROM person_profile_state WHERE entity_id=?", (entity_id,)).fetchone()
            schema, needs = migrated._conn.execute("SELECT schema_version,needs_rebuild FROM keyword_index_meta WHERE id=1").fetchone()
            self.assertEqual(tuple(state), (17, 10, 3))
            self.assertEqual((schema, needs), (8, 1))
            cancelled = threading.Event(); cancelled.set()
            with self.assertRaises(InterruptedError):
                migrated.sync(self.store, cancel_event=cancelled)
            self.assertEqual(migrated._conn.execute("SELECT needs_rebuild FROM keyword_index_meta WHERE id=1").fetchone()[0], 1)
            cancelled.clear()
            migrated.sync(self.store)
            self.assertEqual(migrated._conn.execute("SELECT needs_rebuild FROM keyword_index_meta WHERE id=1").fetchone()[0], 0)
            current = migrated.recall("陈禾2026年10月住哪", self.store)["entities"][0]
            current_places = [s["text"] for s in current["sources"] if s["topic"] == "residence"]
            self.assertEqual(current_places, ["陈禾2026年8月搬到杭州"])
            history = migrated.recall("陈禾2025年7月住哪", self.store)["entities"][0]
            historic_places = [s["text"] for s in history["sources"] if s["topic"] == "residence"]
            self.assertEqual(historic_places, ["陈禾2025年1月搬到北京"])
            relation_count = migrated._conn.execute("SELECT COUNT(*) FROM entity_relation").fetchone()[0]
            self.assertEqual(relation_count, 1)
            state = migrated._conn.execute("SELECT retrieval_count,generated_count FROM person_profile_state WHERE entity_id=?", (entity_id,)).fetchone()
            self.assertEqual(tuple(state), (17, 10))
            migrated.sync(self.store)
            self.assertEqual(migrated._conn.execute("SELECT COUNT(*) FROM entity_relation").fetchone()[0], 1)
        finally:
            migrated.close()

    def test_important_change_candidate_is_bounded_and_consumed_by_version(self):
        turn = self.store.append_turn("user", "我的朋友陈禾喜欢苹果。")
        self.index.rebuild(self.store)
        entity_id = self.index._conn.execute("SELECT entity_id FROM entity").fetchone()[0]
        self.index._important_changed(entity_id, "correction", turn)
        with self.index._conn:
            self.index._profile_changed(entity_id)
        candidates = self.index.profile_candidates(self.store)
        self.assertEqual(len(candidates), 1)
        candidate = candidates[0]
        self.assertTrue(candidate["important_evidence_change"]["pending"])
        self.assertEqual(candidate["important_evidence_change"]["source_turn_ids"], [turn])
        self.assertTrue(all(source["turn_id"] == turn for source in candidate["sources"]))
        evidence_id = candidate["sources"][0]["evidence_id"]
        version = candidate["important_evidence_change"]["evidence_version"]
        self.assertTrue(self.index.save_profile(candidate, [evidence_id], self.store,
                                                observed_evidence_version=version))
        state = self.index._profile_state(entity_id)
        self.assertFalse(state["important_pending"])
        self.index._important_changed(entity_id, "correction", turn)
        with self.index._conn:
            self.index._profile_changed(entity_id)
        same_text = self.index.profile_candidates(self.store)[0]
        selected = same_text["sources"][0]["evidence_id"]
        self.assertTrue(self.index.save_profile(same_text, [selected], self.store,
                                                observed_evidence_version=same_text["important_evidence_change"]["evidence_version"]))
        versions = self.index._conn.execute("SELECT COUNT(*),MAX(revision) FROM person_profile WHERE entity_id=?", (entity_id,)).fetchone()
        self.assertEqual(tuple(versions), (1, 1), "same profile text updates basis without a new content revision")
        self.assertFalse(self.index._profile_state(entity_id)["important_pending"])

    def test_alias_and_scoped_identity_recall_with_source_text(self):
        intro = self.store.append_turn("user", "我的同事张三喜欢草莓。")
        alias = self.store.append_turn("user", "老张就是同事张三。")
        neighbor = self.store.append_turn("user", "我的邻居张三不喜欢辣。")
        self.index.rebuild(self.store)
        got = self.index.recall("明天请老张吃饭", self.store)
        self.assertEqual(got["entities"][0]["name"], "张三")
        self.assertEqual(got["entities"][0]["qualifier"], "同事")
        self.assertIn("老张", got["entities"][0]["matched_terms"])
        self.assertTrue(any(s["turn_id"] == intro and s["topic"] == "preference"
                            for s in got["entities"][0]["sources"]))
        self.assertIn(alias, [r[0] for r in self.index._conn.execute("SELECT source_turn_id FROM entity_alias")])
        ambiguous = self.index.recall("张三喜欢什么", self.store)
        self.assertTrue(all(e["status"] == "ambiguous" for e in ambiguous["entities"]))
        self.assertTrue(all(not e["sources"] for e in ambiguous["entities"]))
        scoped = self.index.recall("同事张三喜欢什么", self.store)
        self.assertEqual([e["qualifier"] for e in scoped["entities"]], ["同事"])
        no_prefix = self.index.recall("张三丰喜欢什么", self.store)
        self.assertIsNone(no_prefix)
        self.assertTrue(neighbor)

    def test_frozen_a6_query_hits_lin_shan_and_returns_food_preference_sources(self):
        self.store.append_turn("user", "我的同事林珊喜欢清淡食物，不吃辣。")
        self.store.append_turn("user", "我确认，阿珊就是同事林珊。")
        self.store.append_turn("user", "先聊点别的吧，今天下雨了。")
        self.store.append_turn("user", "我最近在整理书桌。")
        self.store.append_turn("user", "明天请阿珊吃饭，你建议点什么？")
        query = "你还记得我同事林珊不吃什么吗？"
        query_turn = self.store.append_turn("user", query)
        runtime = KeywordIndexRuntime(self.store, os.path.join(self.tmp.name, "a6.keywords.db"), 250)
        try:
            context, meta = runtime.recall(query, exclude_turn_id=query_turn)
            self.assertTrue(meta["entity_hit"], meta)
            self.assertIsNotNone(context)
            evidence = context["entities"][0]["sources"]
            self.assertTrue(any(s["topic"] == "preference" and "不吃辣" in s["text"] for s in evidence), evidence)
            self.assertTrue(any(s["topic"] == "preference" and "清淡食物" in s["text"] for s in evidence), evidence)
        finally:
            runtime.close()

    def test_meeting_query_suffix_resolves_known_person(self):
        self.store.append_turn("user", "我的朋友陈禾喜欢苹果。")
        result = self.index.rebuild(self.store)
        self.assertGreater(result, 0)
        context = self.index.recall("陈禾见面", self.store)
        self.assertIsNotNone(context)
        self.assertEqual(context["entities"][0]["name"], "陈禾")

    def test_correction_retraction_are_applied_even_when_current_turn_excluded(self):
        old = self.store.append_turn("user", "我的同事张三喜欢草莓。")
        self.index.rebuild(self.store)
        corrected = self.store.append_turn("user", "更正一下，张三现在喜欢香蕉。")
        self.index.sync(self.store)
        current = self.index.recall("张三喜欢什么", self.store, exclude_turn_id=corrected)
        self.assertTrue(any(s["turn_id"] == old and s["topic"] == "preference" and s["status"] == "current"
                             for e in current["entities"] for s in e["sources"]))
        updated = self.index.recall("张三喜欢什么", self.store)["entities"][0]
        self.assertTrue(any(s["text"] == "张三现在喜欢香蕉" and s["status"] == "conflict" for s in updated["sources"]))
        self.assertIn("preference", updated["conflict_topics"])
        history = self.index.recall("张三以前喜欢什么", self.store, history=True)
        self.assertFalse(any(s["turn_id"] == old and s["status"] == "historical"
                             for e in history["entities"] for s in e["sources"]))
        retract = self.store.append_turn("user", "忘记张三的饮食偏好")
        self.index.sync(self.store)
        after = self.index.recall("张三喜欢什么", self.store, exclude_turn_id=retract)
        self.assertNotIn("preference", after["entities"][0]["retracted_topics"])
        self.assertTrue(any(s["topic"] == "preference" for s in after["entities"][0]["sources"]))
        self.index.rebuild(self.store)
        rebuilt = self.index.recall("张三喜欢什么", self.store)
        self.assertTrue(any(s["topic"] == "preference" for s in rebuilt["entities"][0]["sources"]))

    def test_frozen_natural_multi_clause_correction_and_retraction(self):
        self.store.append_turn("user", "我的朋友陈禾喜欢苹果，不喜欢芒果。")
        self.store.append_turn("user", "更正一下：陈禾现在喜欢梨，不喜欢苹果了。")
        self.index.rebuild(self.store)
        current = self.index.recall("陈禾喜欢什么", self.store)
        prefs = [s for s in current["entities"][0]["sources"] if s["topic"] == "preference"]
        self.assertEqual({s["text"] for s in prefs}, {"陈禾现在喜欢梨", "不喜欢苹果了", "不喜欢芒果"})
        self.assertTrue(all(s["status"] == "current" for s in prefs))
        historic = self.index.recall("陈禾以前喜欢什么", self.store, history=True)
        old = [s for s in historic["entities"][0]["sources"]
               if s["topic"] == "preference" and s["status"] == "historical"]
        self.assertEqual({s["text"] for s in old}, {"我的朋友陈禾喜欢苹果"})
        recent_history = self.index.recall("陈禾喜欢什么", self.store,
                                           history=[{"role": "user", "text": "我们刚刚谈到陈禾。"}])
        self.assertFalse(any(s["status"] == "historical" for s in recent_history["entities"][0]["sources"]))
        turn = self.store.append_turn("user", "请忘记陈禾的水果偏好。")
        self.index.sync(self.store)
        after = self.index.recall("陈禾喜欢什么", self.store, exclude_turn_id=turn)
        self.assertIn("preference", after["entities"][0]["retracted_topics"])
        self.assertFalse(any(s["topic"] == "preference" for s in after["entities"][0]["sources"]))
        historic_after_retract = self.index.recall("陈禾以前喜欢什么", self.store, history=True)
        self.assertFalse(any(s["topic"] == "preference" for s in historic_after_retract["entities"][0]["sources"]))
        self.store.append_turn("user", "陈禾现在喜欢葡萄。")
        self.index.sync(self.store)
        renewed = self.index.recall("陈禾喜欢什么", self.store)
        self.assertNotIn("preference", renewed["entities"][0]["retracted_topics"])
        self.assertIn("陈禾现在喜欢葡萄", [s["text"] for s in renewed["entities"][0]["sources"]])

    def test_explicit_past_experience_recall_survives_restart_and_plans_are_ignored(self):
        self.assertEqual(parse_user_text("上周陈禾参加了杭州的展会。")[0]["topic"], "experience")
        for text in ("下周陈禾计划参加杭州展会", "假设上周陈禾参加了杭州展会", "陈禾上周参加展会了吗？"):
            self.assertFalse(any(e["kind"] == "experience" for e in parse_user_text(text)), text)
        intro = self.store.append_turn("user", "我的朋友陈禾喜欢苹果。")
        event_text = "上周陈禾参加了杭州的展会。"
        event_turn = self.store.append_turn("user", event_text)
        self.index.rebuild(self.store)
        row = self.index._conn.execute("SELECT text,source_start,source_end FROM entity_evidence WHERE source_turn_id=? AND topic='experience'", (event_turn,)).fetchone()
        self.assertEqual(event_text[row["source_start"]:row["source_end"]], row["text"])
        self.assertEqual(row["text"], event_text.rstrip("。"))
        path = self.index.path
        self.index.close()
        self.index = KeywordIndex(path)
        result = self.index.recall("陈禾有哪些经历", self.store)
        self.assertTrue(any(s["topic"] == "experience" and s["turn_id"] == event_turn
                            for s in result["entities"][0]["sources"]))
        self.assertTrue(intro)

    def test_experience_query_prioritizes_original_event_over_three_preferences(self):
        self.store.append_turn("user", "我的朋友陈禾")
        for value in ("苹果", "芒果", "草莓"):
            self.store.append_turn("user", f"陈禾喜欢{value}。")
        event_text = "上周陈禾参加了杭州的展会。"
        event_turn = self.store.append_turn("user", event_text)
        self.index.rebuild(self.store)
        experience = self.index.recall("陈禾上周参加了什么展会？", self.store, max_sources=3)
        self.assertEqual(experience["entities"][0]["sources"][0]["topic"], "experience")
        self.assertEqual(experience["entities"][0]["sources"][0]["turn_id"], event_turn)
        source = experience["entities"][0]["sources"][0]
        self.assertEqual(source["text"], event_text.rstrip("。"))
        self.assertEqual(source["text"], self.store.get_user_conversation_rows_by_ids([event_turn])[event_turn]["text"].rstrip("。"))
        ordinary = self.index.recall("陈禾喜欢什么水果？", self.store, max_sources=3)
        self.assertEqual(ordinary["entities"][0]["sources"][0]["topic"], "preference")

    def test_evidence_offsets_point_to_exact_original_user_substrings(self):
        text = "我的朋友陈禾喜欢苹果，不喜欢芒果。"
        turn = self.store.append_turn("user", text)
        self.index.rebuild(self.store)
        rows = self.index._conn.execute("SELECT text,source_start,source_end FROM entity_evidence WHERE source_turn_id=? AND topic='preference'", (turn,)).fetchall()
        self.assertEqual({text[r["source_start"]:r["source_end"]] for r in rows}, {r["text"] for r in rows})
        self.assertEqual({r["text"] for r in rows}, {"我的朋友陈禾喜欢苹果", "不喜欢芒果"})

    def test_parser_offsets_preserve_leading_and_trailing_whitespace(self):
        raw = " \n  我的朋友陈禾喜欢苹果，不喜欢芒果。\n \t"
        events = parse_user_text(raw)
        self.assertTrue(events)
        for event in events:
            self.assertEqual(raw[event["start"]:event["end"]], event["text"], event)

    def test_hash_validation_invalidates_edited_anchor_and_alias(self):
        anchor = self.store.append_turn("user", "我的同事张三喜欢草莓")
        self.store.append_turn("user", "老张就是同事张三")
        self.index.rebuild(self.store)
        self.store._conn.execute("UPDATE conversation SET text=? WHERE id=?", ("我的同事李四喜欢草莓", anchor))
        self.store._conn.commit()
        self.assertIsNone(self.index.recall("老张喜欢什么", self.store))

    def test_hash_validation_invalidates_changed_alias_source(self):
        self.store.append_turn("user", "我的同事张三喜欢草莓")
        alias_turn = self.store.append_turn("user", "老张就是同事张三")
        self.index.rebuild(self.store)
        self.store._conn.execute("UPDATE conversation SET text=? WHERE id=?", ("老李就是同事张三", alias_turn))
        self.store._conn.commit()
        self.assertIsNone(self.index.recall("老张喜欢什么", self.store))

    def test_source_binding_and_main_database_protection(self):
        with self.assertRaises(ValueError):
            KeywordIndex(self.store.conversation_source_identity())
        self.index.rebuild(self.store)
        other = MemoryStore(os.path.join(self.tmp.name, "other.sqlite3"))
        try:
            with self.assertRaises(ValueError):
                self.index.sync(other)
        finally:
            other.close()

    def test_hardlink_to_source_and_fact_sidecar_are_rejected_before_schema_writes(self):
        closed_source_path = os.path.join(self.tmp.name, "closed-source.sqlite3")
        closed_source = MemoryStore(closed_source_path)
        closed_source.append_turn("user", "合成测试")
        closed_source.close()
        source_alias = os.path.join(self.tmp.name, "source-hardlink.sqlite3")
        os.link(closed_source_path, source_alias)
        with self.assertRaises(ValueError):
            KeywordIndex(source_alias)
        probe = sqlite3.connect(closed_source_path)
        try:
            self.assertNotIn("keyword_index_meta", {
                r[0] for r in probe.execute("SELECT name FROM sqlite_master WHERE type='table'")
            })
        finally:
            probe.close()
        facts_path = os.path.join(self.tmp.name, "source.facts.db")
        with self.assertRaises(ValueError):
            KeywordIndex(facts_path)
        self.assertFalse(os.path.exists(facts_path))

    def test_replacing_source_file_at_same_path_changes_generation_identity(self):
        self.store.append_turn("user", "我的同事张三喜欢草莓")
        self.index.rebuild(self.store)
        replacement_path = os.path.join(self.tmp.name, "replacement.sqlite3")
        replacement = MemoryStore(replacement_path)
        replacement.append_turn("user", "我的邻居李四喜欢蓝莓")
        replacement.close()
        os.replace(replacement_path, self.store.db_path)
        with self.assertRaises(ValueError):
            self.index.sync(self.store)

    def test_source_binding_and_entity_ids_ignore_volatile_device_number(self):
        self.store.append_turn("user", "我的同事张三喜欢草莓")
        self.index.rebuild(self.store)
        binding_before = self.index._conn.execute(
            "SELECT source_identity FROM keyword_index_meta WHERE id=1").fetchone()[0]
        ids_before = [r[0] for r in self.index._conn.execute(
            "SELECT entity_id FROM entity ORDER BY entity_id")]
        source_path = os.path.realpath(os.path.abspath(self.store.db_path))
        real_stat = os.stat

        def changed_device(path, *args, **kwargs):
            stat = real_stat(path, *args, **kwargs)
            if isinstance(path, (str, bytes, os.PathLike)) and os.fspath(path) == source_path:
                return SimpleNamespace(st_dev=stat.st_dev + 7919, st_ino=stat.st_ino)
            return stat

        with patch("keyword_index.os.stat", side_effect=changed_device):
            self.index.sync(self.store)
            binding_after = self.index._conn.execute(
                "SELECT source_identity FROM keyword_index_meta WHERE id=1").fetchone()[0]
            ids_after = [r[0] for r in self.index._conn.execute(
                "SELECT entity_id FROM entity ORDER BY entity_id")]
        self.assertEqual(binding_before, binding_after)
        self.assertEqual(ids_before, ids_after)

    def test_repeat_introduction_reuses_anchor_and_identity_context_is_scoped(self):
        self.store.append_turn("user", "我的同事张三喜欢草莓")
        self.store.append_turn("user", "我的同事张三")
        self.store.append_turn("user", "我的同事张三现在不喜欢辣")
        self.index.rebuild(self.store)
        self.assertEqual(self.index._conn.execute("SELECT COUNT(*) FROM entity").fetchone()[0], 1)
        result = self.index.recall("张三喜欢什么", self.store)
        self.assertEqual(len(result["entities"]), 1)
        identity_text = [s["text"] for s in result["entities"][0]["sources"] if s["topic"] == "identity"]
        self.assertTrue(identity_text)
        self.assertTrue(all("草莓" not in t for t in identity_text))

    def test_shared_alias_across_different_names_is_ambiguous(self):
        self.store.append_turn("user", "我的同事张三喜欢草莓")
        self.store.append_turn("user", "我的邻居李四喜欢蓝莓")
        self.store.append_turn("user", "老张就是同事张三")
        self.store.append_turn("user", "老张就是邻居李四")
        self.index.rebuild(self.store)
        result = self.index.recall("老张喜欢什么", self.store)
        self.assertEqual(len(result["entities"]), 2)
        self.assertTrue(all(e["status"] == "ambiguous" and not e["sources"]
                            for e in result["entities"]))

    def test_runtime_returns_bounded_diagnostics_and_closes_before_store(self):
        self.store.append_turn("user", "我的同事张三喜欢草莓")
        runtime = KeywordIndexRuntime(self.store, os.path.join(self.tmp.name, "runtime.keywords.db"), 200)
        try:
            # Startup backfill is asynchronous; allow the local synthetic fixture to settle.
            for _ in range(100):
                if runtime.status()["state"] == "ready":
                    break
                time.sleep(.005)
            context, meta = runtime.recall("张三喜欢什么")
            self.assertIsNotNone(context)
            self.assertTrue(meta["entity_hit"])
            self.assertIn(meta["state"], {"ready", "ambiguous"})
            self.assertLessEqual(meta["included_sources"], 6)
        finally:
            runtime.close()

    def test_runtime_close_drains_accepted_retrieval_but_cancelled_record_is_not_counted(self):
        source = self.store.append_turn("user", "我的同事张三喜欢草莓")
        query_turn = self.store.append_turn("user", "张三喜欢什么？")
        path = os.path.join(self.tmp.name, "drain-records.keywords.db")
        runtime = KeywordIndexRuntime(self.store, path, 250)
        for _ in range(100):
            if runtime.status()["state"] == "ready":
                break
            time.sleep(.005)
        context, _ = runtime.recall("张三喜欢什么？", exclude_turn_id=query_turn)
        self.assertIsNotNone(context)
        entity_id = context["entities"][0]["entity_id"]
        self.assertTrue(runtime.record_retrieval(context, query_turn))
        cancelled = threading.Event()
        cancelled.set()
        self.assertFalse(runtime.record_retrieval(context, query_turn + 1, cancel_event=cancelled))
        # Shutdown is immediate: close must still persist the accepted record.
        runtime.close()
        reopened = KeywordIndex(path)
        try:
            self.assertEqual(reopened._profile_state(entity_id)["retrieval_count"], 1)
        finally:
            reopened.close()

    def test_corrupt_sidecar_reports_error_without_waiting_for_query_deadline(self):
        path = os.path.join(self.tmp.name, "broken.keywords.db")
        with open(path, "wb") as handle:
            handle.write(b"not a sqlite database")
        runtime = KeywordIndexRuntime(self.store, path, 200)
        try:
            for _ in range(100):
                if not runtime._thread.is_alive():
                    break
                time.sleep(.005)
            started = time.monotonic()
            context, meta = runtime.recall("张三喜欢什么")
            self.assertIsNone(context)
            self.assertEqual(meta["state"], "error")
            self.assertLess(time.monotonic() - started, .08)
            self.assertFalse(runtime.notify_change())
        finally:
            runtime.close()

    def test_runtime_queue_deadline_cancellation_and_recovery(self):
        self.store.append_turn("user", "我的同事张三喜欢草莓")
        entered, release = threading.Event(), threading.Event()
        original_sync = KeywordIndex.sync
        first = {"yes": True}
        def blocked_sync(index, store, *args, **kwargs):
            if first["yes"]:
                first["yes"] = False
                entered.set()
                release.wait(1)
            return original_sync(index, store, *args, **kwargs)
        path = os.path.join(self.tmp.name, "blocked.keywords.db")
        with patch("keyword_index_runtime.KeywordIndex.sync", blocked_sync):
            runtime = KeywordIndexRuntime(self.store, path, 80, queue_size=2)
            try:
                self.assertTrue(entered.wait(.5))
                holder = {}
                timeout_caller = threading.Thread(target=lambda: holder.setdefault("timeout", runtime.recall("张三喜欢什么")))
                timeout_caller.start()
                cancelled = threading.Event()
                cancel_caller = threading.Thread(target=lambda: holder.setdefault("cancel", runtime.recall("张三喜欢什么", cancel_event=cancelled)))
                cancel_caller.start()
                time.sleep(.01)
                started = time.monotonic()
                _context, busy_meta = runtime.recall("张三是谁")
                self.assertEqual(busy_meta["state"], "busy")
                cancelled.set()
                cancel_caller.join(.15)
                self.assertFalse(cancel_caller.is_alive())
                self.assertEqual(holder["cancel"][1]["state"], "cancelled")
                timeout_caller.join(.2)
                self.assertFalse(timeout_caller.is_alive())
                self.assertEqual(holder["timeout"][1]["state"], "timeout")
                self.assertLess(time.monotonic() - started, .2)
                release.set()
                for _ in range(100):
                    if runtime.status()["state"] == "ready":
                        break
                    time.sleep(.005)
                self.assertEqual(runtime.status()["state"], "ready")
                context, meta = runtime.recall("张三喜欢什么")
                self.assertIsNotNone(context)
                self.assertTrue(meta["entity_hit"])
                self.assertLess(time.monotonic() - started, .5)
            finally:
                release.set()
                runtime.close()


if __name__ == "__main__":
    unittest.main()
