from __future__ import annotations

import unittest
from datetime import date

import memory_context
import retrieval_fusion


class RetrievalFusionTests(unittest.TestCase):
    def test_historical_relationship_direct_answer_requires_one_verified_matching_edge(self):
        query_day = "2026-10-10"
        relation_text = "陈禾的同事是李华"
        row = {"source_type": "person_relation", "evidence_id": "rel-e1",
            "source_hash": "verified-hash", "source_start": 0, "source_end": len(relation_text),
            "source_turn_id": 7, "turn_id": 7, "status": "historical", "topic": "relationship",
            "from_entity_id": "p1", "entity_id": "p1", "entity_name": "陈禾",
            "to_entity_id": "p2", "to_name": "李华", "relation_type": "同事",
            "recorded_at": "2026-10-01T08:00:00", "valid_from": None,
            "valid_to": "2026-10-19", "text": relation_text}
        context = {"historical_query": True, "future_query": False,
            "query_as_of": {"from": query_day, "to": query_day},
            "entities": [{"entity_id": "p1", "name": "陈禾", "matched_terms": ["陈禾"],
                          "status": "resolved", "conflict_topics": [], "conflict_scopes": [],
                          "retracted_scopes": ["relationship"]}],
            "fused_evidence": [row]}
        answer = memory_context.historical_relationship_direct_answer(
            "陈禾2026年10月10日的同事是谁？", context, today=date(2026, 10, 19))
        self.assertEqual(answer, "按已有记录，陈禾在2026年10月10日的同事是李华；这段关系后来已经结束。")
        self.assertEqual(memory_context.historical_relationship_direct_answer(
            "陈禾2026年10月10日的同事是李华吗？", context, today=date(2026, 10, 19)),
            "按已有记录，陈禾在2026年10月10日的同事是李华；这段关系后来已经结束。")
        multi_target = {**context, "fused_evidence": [row, {
            **row, "evidence_id": "rel-e2", "source_hash": "verified-hash-2",
            "source_turn_id": 8, "turn_id": 8, "to_entity_id": "p3", "to_name": "王五"}]}
        self.assertIsNone(memory_context.historical_relationship_direct_answer(
            "陈禾2026年10月10日的同事是李华吗？", multi_target, today=date(2026, 10, 19)))

        no_source = {**context, "fused_evidence": [{key: value for key, value in row.items()
                                                    if key != "source_hash"}]}
        self.assertIsNone(memory_context.historical_relationship_direct_answer(
            "陈禾2026年10月10日的同事是谁？", no_source, today=date(2026, 10, 19)))
        before_record = {**context, "fused_evidence": [{**row, "recorded_at": "2026-10-11"}]}
        self.assertIsNone(memory_context.historical_relationship_direct_answer(
            "陈禾2026年10月10日的同事是谁？", before_record, today=date(2026, 10, 19)))
        future = {**context, "future_query": True,
                  "query_as_of": {"from": "2027-10-10", "to": "2027-10-10"}}
        self.assertIsNone(memory_context.historical_relationship_direct_answer(
            "陈禾2027年10月10日的同事是谁？", future, today=date(2026, 10, 19)))
        ambiguous = {**context, "entities": [{**context["entities"][0], "status": "ambiguous"}]}
        self.assertIsNone(memory_context.historical_relationship_direct_answer(
            "陈禾2026年10月10日的同事是谁？", ambiguous, today=date(2026, 10, 19)))
        conflict = {**context, "entities": [{**context["entities"][0],
            "conflict_objects": [{"topic": "relationship", "scope": "同事",
                                  "object_value": "李华", "relation_type": "同事"}]}]}
        self.assertIsNone(memory_context.historical_relationship_direct_answer(
            "陈禾2026年10月10日的同事是谁？", conflict, today=date(2026, 10, 19)))
        self.assertIsNone(memory_context.historical_relationship_direct_answer(
            "陈禾和李华2026年10月10日的同事是谁？", context, today=date(2026, 10, 19)))
        retracted = {**context, "fused_evidence": [],
                     "entities": [{**context["entities"][0], "retracted_scopes": ["relationship"]}]}
        self.assertIsNone(memory_context.historical_relationship_direct_answer(
            "陈禾2026年10月10日的同事是谁？", retracted, today=date(2026, 10, 19)))

    def test_primary_only_fusion_without_person_context_handles_cached_and_sourced_rows(self):
        empty, empty_diag = retrieval_fusion.build_context(
            "王五喜欢什么？", None, None,
            {"title": "陈禾水果口味偏好", "reply_text": "陈禾喜欢橙子。"})
        self.assertIsNone(empty)
        self.assertEqual(empty_diag["valid_candidates"], 0)

        sourced, sourced_diag = retrieval_fusion.build_context(
            "王五喜欢什么？", None, None,
            {"sources": [{"turn_id": 12, "topic": "preference:fruit",
                          "text": "王五喜欢橙子。", "status": "current"},
                         {"turn_id": None, "source_turn_id": 13, "topic": "preference:fruit",
                          "text": "王五也喜欢梨。", "status": "current"}]})
        self.assertIsNotNone(sourced)
        self.assertEqual({row["text"] for row in sourced["fused_evidence"]},
                         {"王五喜欢橙子。", "王五也喜欢梨。"})
        self.assertEqual(sourced_diag["candidate_counts"]["primary"], 2)

    def test_rrf_deduplicates_same_source_across_lanes_and_reports_channels(self):
        person = {"entities": [{"entity_id": "p1", "name": "张三", "qualifier": "同事",
            "status": "resolved", "sources": [
                {"evidence_id": "e1", "turn_id": 4, "text": "张三喜欢梨。", "status": "current"},
                {"evidence_id": "e2", "turn_id": 3, "text": "张三喜欢苹果。", "status": "current"},
            ]}]}
        facts = {"sources": [
            {"evidence_id": "e1", "turn_id": 4, "text": "张三喜欢梨。", "status": "current"},
            {"evidence_id": "e3", "turn_id": 2, "text": "我喜欢桃子。", "status": "current"},
        ]}
        context, diagnostics = retrieval_fusion.build_context("张三喜欢什么？", person, facts)
        self.assertEqual(diagnostics["ranking"], "rrf")
        self.assertEqual(diagnostics["deduplicated_sources"], 1)
        duplicate = next(row for row in context["fused_evidence"] if row["evidence_id"] == "e1")
        self.assertEqual(set(duplicate["channels"]), {"person", "fact"})
        rendered, metrics = memory_context.build_entity_context(context, 2400)
        self.assertIn('"ranking":"RRF"', rendered)
        self.assertEqual(metrics["included_sources"], 3)

    def test_typed_relationship_metadata_wins_same_source_dedup_and_filters_all_lanes(self):
        text = "陈禾的同事是李华"
        edge = {"evidence_id": "edge-7", "source_type": "person_relation",
            "source_hash": "hash-7", "source_turn_id": 7, "turn_id": 7,
            "source_start": 0, "source_end": len(text), "text": text,
            "topic": "relationship", "status": "historical", "relation_type": "同事",
            "from_entity_id": "p1", "from_name": "陈禾", "to_entity_id": "p2",
            "to_name": "李华", "recorded_at": "2026-10-10T08:00:00",
            "valid_from": None, "valid_to": "2026-10-19"}
        person = {"entities": [{"entity_id": "p1", "name": "陈禾", "status": "resolved",
            "sources": [{"evidence_id": "edge-7", "turn_id": 7, "topic": "relationship",
                         "text": text, "status": "current"}],
            "evidence": [{**edge, "source_type": "person", "valid_to": None}],
            "relationships": [edge]}]}
        primary = {"sources": [{"evidence_id": "edge-7", "turn_id": 7, "topic": "relationship",
                                "text": text, "status": "current", "source_hash": "hash-7",
                                "source_start": 0, "source_end": len(text)}]}

        fused, diagnostics = retrieval_fusion.build_context(
            "陈禾2026年10月15日的同事是谁？", person_context=person,
            primary_memory=primary, today=date(2026, 10, 19))
        self.assertEqual(diagnostics["candidate_counts"]["person"], 0)
        self.assertEqual(diagnostics["candidate_counts"]["relationship"], 1)
        self.assertEqual(diagnostics["candidate_counts"]["primary"], 1)
        self.assertEqual(diagnostics["fused_sources"], 1)
        row = fused["fused_evidence"][0]
        self.assertEqual(row["source_type"], "person_relation")
        self.assertEqual(row["valid_to"], "2026-10-19")
        self.assertEqual(row["valid_from"], None)
        self.assertEqual(row["recorded_at"], "2026-10-10T08:00:00")
        self.assertEqual(row["from_entity_id"], "p1")
        self.assertEqual(row["to_entity_id"], "p2")
        self.assertEqual(set(row["channels"]), {"relationship", "primary"})

        two_edges = {"entities": [{**person["entities"][0],
            "relationships": [edge, {**edge, "evidence_id": "edge-7b",
                                     "to_entity_id": "p3", "to_name": "王五"}]}]}
        ambiguous, ambiguous_diag = retrieval_fusion.build_context(
            "陈禾2026年10月15日的同事是谁？", person_context=two_edges,
            primary_memory=primary, today=date(2026, 10, 19))
        self.assertEqual(ambiguous_diag["candidate_counts"]["primary"], 0)
        self.assertEqual(ambiguous_diag["fused_sources"], 2)
        self.assertEqual({item["to_entity_id"] for item in ambiguous["fused_evidence"]}, {"p2", "p3"})

        before_record, before_diag = retrieval_fusion.build_context(
            "陈禾2026年10月5日的同事是谁？", person_context=person,
            primary_memory=primary, today=date(2026, 10, 19))
        self.assertIsNotNone(before_record)
        self.assertEqual(before_record["fused_evidence"], [])
        self.assertEqual(before_diag["valid_candidates"], 0)

    def test_invalid_and_future_evidence_are_removed_but_history_is_query_scoped(self):
        person = {"entities": [{"entity_id": "p1", "name": "林", "status": "resolved", "sources": [
            {"turn_id": 1, "text": "current fact", "status": "current", "valid_from": "2027-01-01"},
            {"turn_id": 2, "text": "old fact", "status": "historical"},
            {"turn_id": 3, "text": "revoked", "status": "retracted"},
        ]}]}
        current, current_diag = retrieval_fusion.build_context("林现在如何？", person, today=date(2026, 10, 19))
        self.assertIsNotNone(current)
        self.assertEqual(current["fused_evidence"], [])
        self.assertEqual(current_diag["valid_candidates"], 0)
        historical, _ = retrieval_fusion.build_context("林以前如何？", person, today=date(2026, 10, 19))
        self.assertEqual([row["text"] for row in historical["fused_evidence"]], ["old fact"])

    def test_explicit_as_of_filters_by_validity_and_future_plans_need_future_intent(self):
        facts = {"sources": [
            {"turn_id": 1, "text": "以前住杭州", "status": "historical",
             "valid_from": "2020-01-01", "valid_to": "2022-06-30"},
            {"turn_id": 2, "text": "现在住上海", "status": "current",
             "valid_from": "2022-07-01"},
            {"turn_id": 3, "text": "计划搬北京", "status": "current", "temporal_kind": "future_plan",
             "valid_from": "2027-01-01"},
        ]}
        past, diag = retrieval_fusion.build_context("2021年住在哪里？", fact_memory=facts)
        self.assertEqual([row["text"] for row in past["fused_evidence"]], ["以前住杭州"])
        self.assertEqual(diag["query_as_of"], {"from": "2021-01-01", "to": "2021-12-31"})
        now, _ = retrieval_fusion.build_context("现在住哪里？", fact_memory=facts,
                                                 today=date(2026, 10, 19))
        self.assertEqual([row["text"] for row in now["fused_evidence"]], ["现在住上海"])
        future, _ = retrieval_fusion.build_context("以后计划搬去哪？", fact_memory=facts,
                                                    today=date(2026, 10, 19))
        self.assertEqual([row["text"] for row in future["fused_evidence"]], ["计划搬北京"])

    def test_explicit_past_month_is_historical_and_interval_applies_to_that_month(self):
        facts = {"sources": [{"turn_id": 7, "text": "陈禾2025年1月住在北京", "status": "historical",
            "topic": "residence", "time_start": "2025-01-01", "time_end": "2025-01-31",
            "valid_from": "2025-01-01", "valid_to": "2026-07-31", "precision": "month",
            "recorded_at": "2025-01-15T12:00:00Z"}]}
        context, diag = retrieval_fusion.build_context("陈禾2025年7月住在哪里？", fact_memory=facts,
                                                         today=date(2026, 10, 19))
        self.assertTrue(diag["historical_query"])
        self.assertEqual(diag["query_as_of"], {"from": "2025-07-01", "to": "2025-07-31"})
        self.assertEqual([row["text"] for row in context["fused_evidence"]], ["陈禾2025年1月住在北京"])
        bounded, _ = memory_context.bounded_entity_snapshot(context, 2400)
        rendered, _ = memory_context.build_entity_context(bounded, 2400)
        self.assertIn('"valid_from":"2025-01-01"', rendered)
        self.assertIn('"valid_to":"2026-07-31"', rendered)
        self.assertIn('"time_start":"2025-01-01"', rendered)
        self.assertIn('"precision":"month"', rendered)
        self.assertIn("valid_from/valid_to 是事实适用的有效区间", rendered)
        self.assertIn("本次查询问2025年7月", rendered)
        self.assertIn("按已有记录，该时段适用的住址是北京", rendered)
        self.assertIn("来源记录7：陈禾2025年1月住在北京", rendered)
        self.assertIn("来源只记到月份，没记具体哪天", rendered)
        self.assertNotIn("该居住记录的有效范围是2025年1月1日", rendered)

    def test_historical_residence_interpretation_needs_full_verified_interval(self):
        incomplete = {"historical_query": True, "query_as_of": {"from": "2025-07-01", "to": "2025-07-31"},
            "entities": [], "fused_evidence": [{"source_type": "person", "topic": "residence",
                "turn_id": 8, "text": "陈禾住在北京", "valid_from": "2025-01-01",
                "valid_to": "2025-07-15", "precision": "month", "status": "historical"}]}
        rendered, _ = memory_context.build_entity_context(incomplete, 2400)
        self.assertNotIn("历史居住记录适用说明", rendered)
        incomplete["future_query"] = True
        incomplete["fused_evidence"][0]["valid_to"] = "2026-07-31"
        self.assertEqual(memory_context._historical_residence_explanations(incomplete), [])

    def test_historical_residence_interpretation_rejects_negation_conflict_and_future(self):
        base = {"historical_query": True, "query_as_of": {"from": "2025-07-01", "to": "2025-07-31"},
            "entities": [], "fused_evidence": [{"source_type": "person", "topic": "residence",
                "turn_id": 8, "text": "陈禾不住在北京", "valid_from": "2025-01-01",
                "valid_to": "2025-12-31", "precision": "month", "status": "historical"}]}
        self.assertEqual(memory_context._historical_residence_explanations(base), [])
        base["fused_evidence"] = [
            {"source_type": "person", "topic": "residence", "turn_id": 8,
             "text": "陈禾住在北京", "valid_from": "2025-01-01", "valid_to": "2025-12-31",
             "status": "historical"},
            {"source_type": "person", "topic": "residence", "turn_id": 9,
             "text": "陈禾住在上海", "valid_from": "2025-06-01", "valid_to": "2025-08-31",
             "status": "historical"},
        ]
        self.assertEqual(memory_context._historical_residence_explanations(base), [])
        base["future_query"] = True
        base["fused_evidence"].pop()
        self.assertEqual(memory_context._historical_residence_explanations(base), [])

    def test_explicit_future_date_only_allows_explicit_plans(self):
        facts = {"sources": [
            {"turn_id": 1, "text": "现在住北京", "status": "current", "topic": "residence"},
            {"turn_id": 2, "text": "计划2027年3月搬去上海", "status": "current", "topic": "plan",
             "temporal_kind": "future_plan", "valid_from": "2027-03-01"},
        ]}
        context, diag = retrieval_fusion.build_context("2027年3月住哪里？", fact_memory=facts,
                                                         today=date(2026, 10, 19))
        self.assertTrue(diag["future_query"])
        self.assertEqual([row["text"] for row in context["fused_evidence"]], ["计划2027年3月搬去上海"])

    def test_topical_relevance_suppresses_unrelated_relation_for_travel_query(self):
        person = {"entities": [{"entity_id": "p1", "name": "陈禾", "status": "resolved", "sources": [
            {"turn_id": 1, "text": "陈禾喜欢咖啡", "topic": "preference:drink", "status": "current"}],
            "relationships": [{"evidence_id": "r1", "turn_id": 2, "text": "陈禾的同事是李华",
                               "topic": "relationship", "relation_type": "同事", "status": "current"}]}]}
        context, _ = retrieval_fusion.build_context("陈禾现在已经去上海了吗？", person)
        self.assertEqual(context["fused_evidence"], [])
        relation_context, _ = retrieval_fusion.build_context("陈禾的同事是谁？", person)
        self.assertEqual([row["text"] for row in relation_context["fused_evidence"]], ["陈禾的同事是李华"])

    def test_relationship_retraction_blocks_old_person_relation_and_primary_quote(self):
        person = {"entities": [{"entity_id": "p1", "name": "陈禾", "qualifier": "同事",
            "status": "resolved", "sources": [{"evidence_id": "e-old", "turn_id": 3,
                "text": "陈禾的同事是李华", "topic": "relationship", "status": "historical"}],
            "relationships": [{"evidence_id": "e-old", "turn_id": 3, "text": "陈禾的同事是李华",
                "topic": "relationship", "relation_type": "同事", "from_entity_id": "p1",
                "to_entity_id": "p2", "to_name": "李华", "status": "historical"}],
            "retracted_scopes": ["relationship"], "retracted_objects": [
                {"topic": "relationship", "scope": "relationship", "object_value": "p2"}]}]}
        primary = {"sources": [{"turn_id": 3, "text": "陈禾的同事是李华。"}]}
        context, _ = retrieval_fusion.build_context("陈禾以前的同事是李华吗？", person,
                                                      primary_memory=primary, today=date(2026, 10, 19))
        self.assertEqual(context["fused_evidence"], [])
        self.assertEqual(context["entities"][0]["retracted_scopes"], ["relationship"])

    def test_relation_without_valid_from_uses_recorded_at_as_evidence_lower_bound(self):
        person = {"entities": [{"entity_id": "p1", "name": "陈禾", "status": "resolved",
            "sources": [], "relationships": [{"evidence_id": "r1", "turn_id": 4,
                "source_type": "person_relation", "topic": "relationship",
                "relation_type": "同事", "from_entity_id": "p1", "to_entity_id": "p2",
                "to_name": "李华", "status": "historical", "valid_from": None,
                "valid_to": "2026-10-31", "recorded_at": "2026-10-20T00:00:00Z",
                "text": "陈禾的同事是李华"}]}]}
        before, _ = retrieval_fusion.build_context(
            "陈禾2026年10月10日的同事是谁？", person, today=date(2026, 10, 19))
        self.assertEqual(before["fused_evidence"], [])
        person["entities"][0]["relationships"][0]["recorded_at"] = "2026-10-01T00:00:00Z"
        after, _ = retrieval_fusion.build_context(
            "陈禾2026年10月10日的同事是谁？", person, today=date(2026, 10, 19))
        self.assertEqual([row["text"] for row in after["fused_evidence"]], ["陈禾的同事是李华"])
        bounded, _ = memory_context.bounded_entity_snapshot(after, 2400)
        rendered, _ = memory_context.build_entity_context(bounded, 2400)
        self.assertIn("按已有记录，2026年10月10日所问时段内", rendered)
        self.assertIn("记录在2026年10月1日出现", rendered)
        self.assertIn("真实开始时间没有提供", rendered)
        self.assertIn("来源记录4：陈禾的同事是李华", rendered)

    def test_fused_renderer_tolerates_missing_or_none_channels(self):
        for channels in ("missing", None):
            row = {"source_type": "person", "turn_id": 1,
                   "text": "陈禾喜欢咖啡", "status": "current"}
            if channels != "missing":
                row["channels"] = channels
            context = {"entities": [], "fused_evidence": [row]}
            rendered, metrics = memory_context.build_entity_context(context, 2400)
            self.assertIn("陈禾喜欢咖啡", rendered)
            self.assertEqual(metrics["included_relationships"], 0)

    def test_snapshot_budget_counts_fused_sources_and_keeps_whole_rows(self):
        context, _ = retrieval_fusion.build_context("我喜欢什么？", None, {"sources": [
            {"turn_id": i, "text": f"来源{i}:" + "x" * 60, "status": "current"}
            for i in range(1, 4)
        ]})
        rendered, _ = memory_context.build_entity_context(context, 2400)
        bounded, diagnostics = memory_context.bounded_entity_snapshot(context, len(rendered) - 10)
        self.assertIsNotNone(bounded)
        self.assertLess(len(bounded["fused_evidence"]), 3)
        self.assertGreater(diagnostics["omitted_sources"], 0)
        self.assertTrue(all(len(row["text"]) > 60 for row in bounded["fused_evidence"]))

    def test_bounded_snapshot_preserves_scoped_revocations_and_relationship_envelopes(self):
        raw = {"entities": [{"entity_id": "p1", "name": "陈禾", "qualifier": "朋友",
            "status": "resolved", "sources": [], "relationships": [{
                "relation_id": "r1", "evidence_id": "e1", "source_type": "person_relation",
                "topic": "relationship", "relation_type": "同事", "from_entity_id": "p1",
                "to_entity_id": "p2", "to_name": "李华", "source_turn_id": 8, "turn_id": 8,
                "source_hash": "hash", "source_start": 0, "source_end": 8,
                "status": "current", "text": "陈禾的同事是李华"}],
            "retracted_topics": [], "retracted_scopes": ["preference:fruit"],
            "retracted_objects": [{"topic": "preference", "scope": "preference:fruit", "object_value": "草莓"}],
            "conflict_topics": [], "conflict_scopes": [], "conflict_objects": []}]}
        bounded, diagnostics = memory_context.bounded_entity_snapshot(raw, 2400)
        self.assertIsNotNone(bounded)
        entity = bounded["entities"][0]
        self.assertEqual(entity["retracted_scopes"], ["preference:fruit"])
        self.assertEqual(entity["retracted_objects"][0]["object_value"], "草莓")
        self.assertEqual(entity["relationships"][0]["evidence_id"], "e1")
        rendered, _ = memory_context.build_entity_context(bounded, 2400)
        self.assertIn("preference:fruit", rendered)
        self.assertIn("草莓", rendered)
        self.assertIn("陈禾的同事是李华", rendered)
        self.assertEqual(diagnostics["included_relationships"], 1)

    def test_person_fusion_filters_revoked_fruit_scope_but_keeps_coffee(self):
        person = {"entities": [{"entity_id": "p1", "name": "陈禾", "status": "resolved",
            "sources": [
                {"evidence_id": "fruit-old", "turn_id": 4, "text": "陈禾喜欢苹果",
                 "topic": "preference", "scope": "preference:fruit", "object_value": "苹果",
                 "status": "current"},
                {"evidence_id": "coffee", "turn_id": 5, "text": "陈禾喜欢咖啡",
                 "topic": "preference", "scope": "preference:drink", "object_value": "咖啡",
                 "status": "current"}], "relationships": [], "retracted_topics": [],
            "retracted_scopes": ["preference:fruit"], "retracted_objects": [{
                "topic": "preference", "scope": "preference:fruit", "object_value": "苹果"}]}]}
        fruit, _ = retrieval_fusion.build_context("陈禾喜欢苹果吗？", person)
        coffee, _ = retrieval_fusion.build_context("陈禾喜欢咖啡吗？", person)
        fruit_category, _ = retrieval_fusion.build_context("陈禾喜欢什么水果？", person)
        drink_category, _ = retrieval_fusion.build_context("陈禾喜欢喝什么？", person)
        self.assertEqual(fruit["fused_evidence"], [])
        self.assertEqual(fruit_category["fused_evidence"], [])
        self.assertEqual([row["text"] for row in coffee["fused_evidence"]], ["陈禾喜欢咖啡"])
        self.assertEqual([row["text"] for row in drink_category["fused_evidence"]], ["陈禾喜欢咖啡"])

    def test_retrieval_count_snapshot_only_uses_visible_current_resolved_person_rows(self):
        context, _ = retrieval_fusion.build_context("林以前住哪里？", {"entities": [
            {"entity_id": "p1", "name": "林", "status": "resolved", "sources": [
                {"evidence_id": "e1", "turn_id": 1, "text": "林以前住北京", "topic": "residence",
                 "status": "historical", "valid_from": "2020-01-01", "valid_to": "2022-01-01"},
                {"evidence_id": "e2", "turn_id": 2, "text": "林现在住上海", "topic": "residence",
                 "status": "current"}]},
            {"entity_id": "p2", "name": "林", "status": "ambiguous", "sources": [
                {"evidence_id": "e3", "turn_id": 3, "text": "不应计数", "topic": "residence", "status": "current"}]}]})
        rendered, _ = memory_context.build_entity_context(context, 2400)
        bounded, _ = memory_context.bounded_entity_snapshot(context, len(rendered))
        snapshot = memory_context.retrieval_count_snapshot(bounded)
        self.assertEqual(snapshot["entities"], [])


if __name__ == "__main__":
    unittest.main()
