from __future__ import annotations

import unittest
import os
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import memory_context
from llm_cloud import LlmError
from llm_reply import ReplyGenerator, build_messages
from pipeline import _normalize_config
import pipeline
from memory_store import MemoryStore
from agent_brain import AgentBrain
from laya_client import LayaError


def entity_context(*, name="张三", qualifier="同事", text="我的同事张三喜欢草莓。", turn_id=10):
    return {"version": 1, "entities": [{
        "entity_id": "person-1", "name": name, "qualifier": qualifier,
        "matched_terms": [name], "status": "resolved",
        "sources": [{"turn_id": turn_id, "memory_id": None, "topic": "food_preference",
                     "text": text, "timestamp": "2026-01-01", "status": "current"}],
        "retracted_topics": [], "conflict_topics": [], "candidates": [],
    }]}


class _FailingClient:
    async def stream_chat(self, prompt):
        raise LlmError("offline")
        yield ""


class _CapturingReplyClient:
    def __init__(self):
        self.prompts = []

    async def stream_chat(self, prompt):
        self.prompts.append(prompt)
        yield "陈禾的同事是李华。"


class KeywordMemoryContextTest(unittest.TestCase):
    def test_primary_subject_veto_is_narrow_and_never_answers_the_query(self):
        candidate = {
            "notes": "用户明确要求记住：陈禾不再喜欢苹果，改喜欢橙子",
            "reply_text": "陈禾喜欢橙子。",
        }
        self.assertTrue(memory_context.primary_candidate_subject_mismatch(
            "王五喜欢什么？", candidate, keyword_index_ready_miss=True))
        self.assertTrue(memory_context.primary_candidate_subject_mismatch(
            "大象喜欢什么？", candidate, keyword_index_ready_miss=True))
        self.assertFalse(memory_context.primary_candidate_subject_mismatch(
            "王五喜欢什么？", candidate, keyword_index_ready_miss=False))
        self.assertFalse(memory_context.primary_candidate_subject_mismatch(
            "陈禾喜欢什么？", candidate, keyword_index_ready_miss=True))
        self.assertFalse(memory_context.primary_candidate_subject_mismatch(
            "我喜欢什么？", candidate, keyword_index_ready_miss=True))
        self.assertFalse(memory_context.primary_candidate_subject_mismatch(
            "他喜欢什么？", candidate, keyword_index_ready_miss=True))
        empty_notes_candidate = {
            "notes": "",
            "title": "陈禾水果口味偏好",
            "reply_text": "好，我记下啦：陈禾现在喜欢橙子，不再喜欢苹果～",
        }
        self.assertTrue(memory_context.primary_candidate_subject_mismatch(
            "王五喜欢什么？", empty_notes_candidate, keyword_index_ready_miss=True))

    def test_pipeline_subject_veto_clears_only_generation_history_on_ready_miss(self):
        from tests.test_pipeline import FakeAgent, FakeLaya, FakeReply, miss_route

        with tempfile.TemporaryDirectory() as temp_dir:
            store = MemoryStore(os.path.join(temp_dir, "conversation.db"))
            store.ensure_path(["personal"])
            store.create_memory(
                "personal", "陈禾水果口味偏好", keywords="喜欢橙子",
                reply_text="好，我记下啦：陈禾现在喜欢橙子，不再喜欢苹果～",
                notes="")
            reply = FakeReply("这个问题目前没有可确认的记录。")
            laya = FakeLaya(route_result=miss_route())
            processor = pipeline.ProcessingPipeline(
                store, laya=laya, reply=reply, agent=FakeAgent(),
                config={"memory": {"keyword_index_enabled": True,
                                   "keyword_index_path": os.path.join(temp_dir, "keywords.db"),
                                   "semantic_recall_enabled": False},
                        "pipeline": {"action_templates_enabled": False, "reply_first": True}})
            try:
                deadline = time.monotonic() + 3
                while time.monotonic() < deadline:
                    if processor._keyword_index.status().get("state") == "ready":
                        break
                    time.sleep(.01)
                self.assertEqual(processor._keyword_index.status().get("state"), "ready")
                with mock.patch.object(processor, "_ensure_context_summary",
                                       return_value="陈禾喜欢橙子。"):
                    result = processor.process(
                        "王五喜欢什么？", history=[{"role": "assistant", "content": "陈禾喜欢橙子。"}])
                self.assertEqual(result.reply_text, "这个问题目前没有可确认的记录。")
                self.assertNotIn("确定性匹配", result.route_reason)
                self.assertEqual(reply.calls[-1]["history"], [])
                self.assertEqual(reply.calls[-1]["context_summary"], "")
                self.assertNotIn("陈禾喜欢橙子", str(reply.calls[-1]["memory"]))
                self.assertNotIn("陈禾喜欢橙子", str(result.entity_context))

                cached = store.get_memory(1)
                processor._config["memory"]["semantic_recall_enabled"] = True
                with mock.patch.object(store, "match_memory_exact", return_value=None), \
                     mock.patch.object(processor, "_skip_semantic_for_speed", return_value=False), \
                     mock.patch.object(processor, "_semantic_recall",
                                       return_value=(cached, "语义匹配")) as semantic_recall:
                    semantic = processor.process("王五喜欢什么？")
                semantic_recall.assert_called_once()
                self.assertNotIn("语义匹配", semantic.route_reason)
                self.assertEqual(reply.calls[-1]["history"], [])

                from laya_client import RouteResult
                processor._laya.route_result = RouteResult(
                    hit=True, path="personal",
                    memory={"id": 2, "title": "口味偏好", "reply_text": "他更喜欢橙子。",
                            "sources": []},
                    confidence=.99, need_agent=False)
                laya_calls_before = len(laya.calls)
                with mock.patch.object(processor, "_skip_semantic_for_speed", return_value=False), \
                     mock.patch.object(processor, "_semantic_recall", return_value=(None, "")) as semantic_miss:
                    routed = processor.process("王五喜欢什么？")
                semantic_miss.assert_called_once()
                self.assertGreater(len(laya.calls), laya_calls_before)
                self.assertNotIn("确定性匹配", routed.route_reason)
                self.assertIsNone(reply.calls[-1]["memory"])
                self.assertEqual(reply.calls[-1]["history"], [])
            finally:
                processor.close()
                store.close()

    def test_device_speech_capability_is_speech_and_explicit_singing_still_uses_lyrics(self):
        from tests.test_pipeline import FakeAgent, FakeLaya, FakeReply, miss_route

        class _NoLaya(FakeLaya):
            def route_text(self, text, source_store, config=None):
                raise AssertionError("device speech capability bypasses Laya")

        with tempfile.TemporaryDirectory() as temp_dir:
            store = MemoryStore(os.path.join(temp_dir, "conversation.db"))
            capability_reply = FakeReply()
            capability = pipeline.ProcessingPipeline(
                store, laya=_NoLaya(route_result=miss_route()), reply=capability_reply,
                agent=FakeAgent(),
                config={"memory": {"keyword_index_enabled": False,
                                   "fact_index_enabled": False,
                                   "semantic_recall_enabled": True},
                        "pipeline": {"action_templates_enabled": False}})
            try:
                result = capability.process("你没有嘴怎么说话？")
                self.assertEqual(result.reply_text, "我通过扬声器说话。")
                self.assertEqual(result.speech_mode, "speech")
                singing_capability = capability.process("你会唱歌吗？")
                self.assertEqual(singing_capability.reply_text, "可以，我能通过扬声器唱歌。")
                self.assertEqual(singing_capability.speech_mode, "speech")
                self.assertEqual(capability_reply.calls, [])
            finally:
                capability.close()

            lyrics = FakeReply("夜风轻轻吹过窗台")
            singing = pipeline.ProcessingPipeline(
                store, laya=FakeLaya(route_result=miss_route()), reply=lyrics, agent=FakeAgent(),
                config={"memory": {"keyword_index_enabled": False,
                                   "fact_index_enabled": False},
                        "pipeline": {"action_templates_enabled": False, "reply_first": True}})
            try:
                result = singing.process("请你唱一段")
                self.assertEqual(result.speech_mode, "singing")
                self.assertEqual(lyrics.calls[-1]["speech_mode"], "singing")
            finally:
                singing.close()
                store.close()

    def test_pipeline_answers_hardware_capability_before_laya_or_reply(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            store = MemoryStore(os.path.join(temp_dir, "conversation.db"))

            class _NoLaya:
                calls = 0

                def route_text(self, text, source_store, config=None):
                    self.calls += 1
                    raise AssertionError("hardware capability path must bypass Laya")

            class _NoReply:
                calls = 0

                def generate_with_fallback(self, *args, **kwargs):
                    self.calls += 1
                    raise AssertionError("hardware capability path must bypass the reply model")

            laya, reply = _NoLaya(), _NoReply()
            processor = pipeline.ProcessingPipeline(
                store, laya=laya, reply=reply,
                config={"memory": {"keyword_index_enabled": False,
                                   "fact_index_enabled": False,
                                   "semantic_recall_enabled": True,
                                   "exact_match_enabled": True},
                        "pipeline": {"reply_first_skip_semantic_judge": False}})
            try:
                with mock.patch.object(processor, "_semantic_recall",
                                       side_effect=AssertionError("capability path must bypass semantic recall")):
                    result = processor.process("头部能左右转动吗？")
                self.assertEqual(result.reply_text, "能，头部支持左右转动，也能上下俯仰。")
                self.assertEqual(result.route_reason, "hardware_capability_question")
                self.assertEqual(laya.calls, 0)
                self.assertEqual(reply.calls, 0)
                self.assertEqual(result.speech_mode, "speech")
            finally:
                processor.close()

    def test_real_worker_pipeline_clarifies_homonym_before_facts_and_accepts_qualified_name(self):
        from laya_client import RouteResult
        from tests.test_pipeline import FakeAgent

        with tempfile.TemporaryDirectory() as temp_dir:
            store = MemoryStore(os.path.join(temp_dir, "conversation.db"))
            store.append_turn("user", "我的同事陈禾喜欢咖啡。")
            store.append_turn("user", "我的邻居陈禾喜欢茶。")

            class _PreferenceClient:
                def __init__(self):
                    self.prompts = []

                async def stream_chat(self, prompt):
                    self.prompts.append(prompt)
                    yield "你说的是同事陈禾，他喜欢咖啡。"

            client = _PreferenceClient()

            class _Laya:
                def route_text(self, text, source_store, config=None):
                    return RouteResult(hit=False, path=None, memory=None, confidence=0.0, need_agent=False)

            processor = pipeline.ProcessingPipeline(
                store, laya=_Laya(), reply=ReplyGenerator(client=client), agent=FakeAgent(),
                config={"memory": {"keyword_index_enabled": True,
                                   "keyword_index_path": os.path.join(temp_dir, "keywords.db"),
                                   "keyword_context_max_chars": 1800},
                        "llm": {"retry_backoff_sec": 0},
                        "pipeline": {"action_templates_enabled": False, "reply_first": True}})
            try:
                deadline = time.monotonic() + 3
                while time.monotonic() < deadline:
                    if processor._keyword_index.status().get("state") == "ready":
                        break
                    time.sleep(.01)
                self.assertEqual(processor._keyword_index.status().get("state"), "ready")

                ambiguous = processor.process("陈禾喜欢什么？")
                self.assertIn("同事陈禾", ambiguous.reply_text)
                self.assertIn("邻居陈禾", ambiguous.reply_text)
                self.assertNotIn("咖啡", ambiguous.reply_text)
                self.assertNotIn("茶", ambiguous.reply_text)
                self.assertEqual(ambiguous.metrics["keyword_index"]["state"], "ambiguous")
                self.assertEqual(client.prompts, [])
                self.assertIsNone(ambiguous.action)

                qualified = processor.process("同事陈禾喜欢什么？")
                self.assertEqual(qualified.reply_text, "你说的是同事陈禾，他喜欢咖啡。")
                self.assertTrue(client.prompts)
                self.assertIn("我的同事陈禾喜欢咖啡。", client.prompts[-1])
                self.assertNotIn("我的邻居陈禾喜欢茶。", str(qualified.entity_context))
            finally:
                processor.close()
                store.close()

    def test_real_worker_pipeline_does_not_replay_retracted_relationship_from_history(self):
        from laya_client import RouteResult
        from tests.test_pipeline import FakeAgent, FakeReply

        with tempfile.TemporaryDirectory() as temp_dir:
            store = MemoryStore(os.path.join(temp_dir, "conversation.db"))
            for statement in (
                "我的同事陈禾。",
                "我的朋友李华。",
                "陈禾的同事是李华。",
                "陈禾和李华已经不再是同事。",
                "陈禾的同事不是李华。",
            ):
                store.append_turn("user", statement)

            class _Laya:
                def route_text(self, text, source_store, config=None):
                    return RouteResult(hit=False, path=None, memory=None, confidence=0.0, need_agent=False)

            reply = FakeReply()
            processor = pipeline.ProcessingPipeline(
                store, laya=_Laya(), reply=reply, agent=FakeAgent(),
                config={"memory": {"keyword_index_enabled": True,
                                   "keyword_index_path": os.path.join(temp_dir, "keywords.db")},
                        "pipeline": {"action_templates_enabled": False}})
            try:
                deadline = time.monotonic() + 3
                while time.monotonic() < deadline:
                    if processor._keyword_index.status().get("state") == "ready":
                        break
                    time.sleep(.01)
                self.assertEqual(processor._keyword_index.status().get("state"), "ready")
                result = processor.process("陈禾现在的同事是谁？")
                self.assertEqual(result.route_reason, "person_relationship_retracted")
                self.assertIn("更正", result.reply_text)
                self.assertNotIn("李华", result.reply_text)
                self.assertEqual(reply.calls, [])
                self.assertFalse(result.used_agent)
            finally:
                processor.close()
                store.close()

    def test_real_worker_pipeline_answers_only_verified_historical_relationship_window(self):
        from laya_client import RouteResult
        from tests.test_pipeline import FakeAgent, FakeReply

        def _prepare_store(path, statements):
            store = MemoryStore(path)
            for statement, timestamp in statements:
                turn_id = store.append_turn("user", statement)
                with store._lock:
                    store._conn.execute("UPDATE conversation SET ts=? WHERE id=?",
                                        (timestamp, turn_id))
                    store._conn.commit()
            return store

        class _LayaMiss:
            def route_text(self, text, source_store, config=None):
                return RouteResult(hit=False, path=None, memory=None, confidence=0.0, need_agent=False)

        with tempfile.TemporaryDirectory() as temp_dir:
            statements = [
                ("我的同事陈禾。", "2026-09-01T08:00:00"),
                ("我的朋友李华。", "2026-09-01T08:05:00"),
                ("陈禾的同事是李华。", "2026-10-01T08:00:00"),
                ("陈禾和李华不再是同事。", "2026-10-19T08:00:00"),
            ]
            store = _prepare_store(os.path.join(temp_dir, "historical.db"), statements)
            reply, agent = FakeReply("模型不应处理这条结构化历史关系"), FakeAgent()
            processor = pipeline.ProcessingPipeline(
                store, laya=_LayaMiss(), reply=reply, agent=agent,
                config={"memory": {"keyword_index_enabled": True,
                                   "keyword_index_path": os.path.join(temp_dir, "historical.keywords.db"),
                                   "semantic_recall_enabled": False, "exact_match_enabled": False},
                        "pipeline": {"action_templates_enabled": False}})
            try:
                deadline = time.monotonic() + 4
                while time.monotonic() < deadline:
                    if processor._keyword_index.status().get("state") in {"ready", "miss"}:
                        break
                    time.sleep(.01)
                result = processor.process("陈禾2026年10月10日的同事是谁？")
                self.assertEqual(result.route_reason, "historical_relationship_evidence")
                self.assertEqual(result.reply_text,
                                 "按已有记录，陈禾在2026年10月10日的同事是李华；这段关系后来已经结束。")
                self.assertEqual(reply.calls, [])
                self.assertEqual(agent.miss_calls, [])
            finally:
                processor.close()
                store.close()

            retracted_store = _prepare_store(
                os.path.join(temp_dir, "retracted.db"),
                [("我的同事陈禾。", "2026-09-01T08:00:00"),
                 ("我的朋友李华。", "2026-09-01T08:05:00"),
                 ("陈禾的同事是李华。", "2026-10-01T08:00:00"),
                 ("陈禾和李华从来不是同事。", "2026-10-19T08:00:00")])
            retracted_reply, retracted_agent = FakeReply(), FakeAgent()
            retracted = pipeline.ProcessingPipeline(
                retracted_store, laya=_LayaMiss(), reply=retracted_reply, agent=retracted_agent,
                config={"memory": {"keyword_index_enabled": True,
                                   "keyword_index_path": os.path.join(temp_dir, "retracted.keywords.db"),
                                   "semantic_recall_enabled": False, "exact_match_enabled": False},
                        "pipeline": {"action_templates_enabled": False}})
            try:
                deadline = time.monotonic() + 4
                while time.monotonic() < deadline:
                    if retracted._keyword_index.status().get("state") in {"ready", "miss"}:
                        break
                    time.sleep(.01)
                blocked = retracted.process("陈禾2026年10月10日的同事是谁？")
                self.assertEqual(blocked.route_reason, "person_relationship_retracted")
                self.assertNotIn("李华", blocked.reply_text)
                self.assertEqual(retracted_reply.calls, [])
                self.assertEqual(retracted_agent.miss_calls, [])
            finally:
                retracted.close()
                retracted_store.close()

    def test_failed_or_refused_singing_request_uses_speech_mode(self):
        from laya_client import RouteResult
        from tests.test_pipeline import FakeAgent, FakeLaya, FakeReply, miss_route

        with tempfile.TemporaryDirectory() as temp_dir:
            store = MemoryStore(os.path.join(temp_dir, "memory.db"))
            failing = pipeline.ProcessingPipeline(
                store, laya=FakeLaya(route_result=RouteResult(
                    hit=True, path="song", memory={"id": 1, "title": "歌曲", "keywords": "唱歌",
                    "reply_text": "可以唱歌", "sources": []}, confidence=.99, need_agent=False)),
                reply=ReplyGenerator(client=_FailingClient()), agent=FakeAgent(),
                config={"llm": {"retry_backoff_sec": 0},
                        "pipeline": {"action_templates_enabled": False}})
            try:
                failed = failing.process("请给我唱一首原创歌")
                self.assertTrue(failed.fallback_used)
                self.assertEqual(failed.speech_mode, "speech")
            finally:
                failing.close()

            refused_reply = FakeReply()
            refused = pipeline.ProcessingPipeline(
                store, laya=FakeLaya(route_result=miss_route()), reply=refused_reply,
                agent=FakeAgent(), config={"pipeline": {"action_templates_enabled": False}})
            try:
                result = refused.process("给我唱歌并张开手指")
                self.assertEqual(result.speech_mode, "speech")
                self.assertEqual(refused_reply.calls, [])
                self.assertEqual(result.metrics["action_plan"]["status"], "refused")
            finally:
                refused.close()
                store.close()

    def test_real_worker_pipeline_reply_keeps_relationship_evidence_and_counts_visible_row(self):
        from keyword_index import KeywordIndex
        from laya_client import RouteResult

        with tempfile.TemporaryDirectory() as temp_dir:
            store = MemoryStore(os.path.join(temp_dir, "conversation.db"))
            store.append_turn("user", "我的朋友陈禾喜欢苹果。")
            store.append_turn("user", "我的同事李华喜欢咖啡。")
            relation_turn = store.append_turn("user", "陈禾的同事是李华。")
            client = _CapturingReplyClient()
            relation_memory = {"id": 99, "title": "关系来源", "reply_text": "",
                               "sources": [{"turn_id": relation_turn, "topic": "relationship",
                                            "text": "陈禾的同事是李华。"}]}

            class _Laya:
                def route_text(self, text, source_store, config=None):
                    return RouteResult(hit=True, path="test/relation", memory=relation_memory,
                                       confidence=0.99, need_agent=False)

            processor = pipeline.ProcessingPipeline(
                store, laya=_Laya(), reply=ReplyGenerator(client=client),
                config={"memory": {"keyword_index_enabled": True,
                                   "keyword_index_path": os.path.join(temp_dir, "keywords.db"),
                                   "keyword_context_max_chars": 1800},
                        "llm": {"retry_backoff_sec": 0},
                        "person_profile": {"enabled": True, "every_retrievals": 10}})
            try:
                result = processor.process("陈禾的同事是谁？")
                self.assertEqual(result.reply_text, "陈禾的同事是李华。")
                self.assertTrue(client.prompts)
                prompt = client.prompts[-1]
                self.assertIn("关系来源", prompt)
                self.assertIn("陈禾的同事是李华。", prompt)
                self.assertIn('"source_type":"person_relation"', prompt)
                self.assertRegex(prompt, r'"channels":\[[^\]]*"relationship"')
                self.assertIn('"evidence_id":', prompt)
                self.assertIn(f'"turn_id":{relation_turn}', prompt)
                self.assertEqual(result.metrics["keyword_index"]["included_relationships"], 1)
            finally:
                processor.close()

            index = KeywordIndex(os.path.join(temp_dir, "keywords.db"))
            try:
                recall = index.recall("陈禾的同事是谁？", store)
                # The runtime recorder receives only the context that the model saw;
                # the relation evidence is eligible for the same source verification.
                rel = recall["entities"][0]["relationships"][0]
                self.assertTrue(rel["evidence_id"])
                self.assertEqual(rel["source_turn_id"], relation_turn)
                person_id = recall["entities"][0]["entity_id"]
                self.assertEqual(index._profile_state(person_id)["retrieval_count"], 1)
            finally:
                index.close()
                store.close()

    def test_keyword_switch_is_strict_false_and_ranges_are_clamped(self):
        disabled = _normalize_config({"memory": {"keyword_index_enabled": "true"}})["memory"]
        self.assertIs(disabled["keyword_index_enabled"], False)
        bounded = _normalize_config({"memory": {
            "keyword_index_enabled": True,
            "keyword_index_query_timeout_ms": 900,
            "keyword_index_queue_size": 0,
            "keyword_index_max_entities": 99,
            "keyword_index_max_sources": 0,
            "keyword_context_max_chars": 9000,
        }})["memory"]
        self.assertEqual((bounded["keyword_index_query_timeout_ms"], bounded["keyword_index_queue_size"],
                          bounded["keyword_index_max_entities"], bounded["keyword_index_max_sources"],
                          bounded["keyword_context_max_chars"]), (250, 1, 3, 1, 2400))

    def test_disabled_switch_never_constructs_worker_and_enabled_uses_independent_path(self):
        class FakeRuntime:
            calls = []

            def __init__(self, store, path, **kwargs):
                self.calls.append((store, path, kwargs))
                self.closed = False

            def close(self, timeout=5):
                self.closed = True

        with tempfile.TemporaryDirectory() as temp_dir:
            store = MemoryStore(os.path.join(temp_dir, "memory.db"))
            try:
                with mock.patch.object(pipeline, "KeywordIndexRuntime", FakeRuntime):
                    disabled = pipeline.ProcessingPipeline(
                        store, config={"memory": {"keyword_index_enabled": "true"}})
                    self.assertIsNone(disabled._keyword_index)
                    self.assertEqual(FakeRuntime.calls, [])
                    enabled = pipeline.ProcessingPipeline(
                        store, config={"memory": {"keyword_index_enabled": True}})
                    self.assertTrue(FakeRuntime.calls[-1][1].endswith("memory.db.keywords.db"))
                    runtime = enabled._keyword_index
                    enabled.close()
                    self.assertTrue(runtime.closed)
            finally:
                store.close()

    def test_keyword_runtime_refuses_source_and_fact_index_path_alias_before_constructor(self):
        class FakeFactRuntime:
            calls = []

            def __init__(self, store, path, **kwargs):
                self.calls.append(path)
                self.path = path

            def close(self, timeout=5):
                pass

        class FakeKeywordRuntime:
            calls = []

            def __init__(self, store, path, **kwargs):
                self.calls.append(path)

        with tempfile.TemporaryDirectory() as temp_dir:
            store_path = os.path.join(temp_dir, "memory.sqlite3")
            store = MemoryStore(store_path)
            shared_empty_path = os.path.join(temp_dir, "custom-facts.sqlite3")
            try:
                with (mock.patch.object(pipeline, "FactIndexRuntime", FakeFactRuntime),
                      mock.patch.object(pipeline, "KeywordIndexRuntime", FakeKeywordRuntime)):
                    processor = pipeline.ProcessingPipeline(
                        store, config={"memory": {
                            "fact_index_enabled": True,
                            "fact_index_path": shared_empty_path,
                            "keyword_index_enabled": True,
                            "keyword_index_path": shared_empty_path,
                        }})
                    self.assertEqual(FakeFactRuntime.calls, [shared_empty_path])
                    self.assertEqual(FakeKeywordRuntime.calls, [])
                    self.assertIsNone(processor._keyword_index)
                    self.assertFalse(os.path.exists(shared_empty_path))
                    processor.close()

                FakeKeywordRuntime.calls.clear()
                default_facts_path = os.path.realpath(store_path) + ".facts.db"
                with mock.patch.object(pipeline, "KeywordIndexRuntime", FakeKeywordRuntime):
                    processor = pipeline.ProcessingPipeline(
                        store, config={"memory": {
                            "fact_index_enabled": False,
                            "fact_index_path": None,
                            "keyword_index_enabled": True,
                            "keyword_index_path": default_facts_path,
                        }})
                    self.assertEqual(FakeKeywordRuntime.calls, [])
                    self.assertIsNone(processor._keyword_index)
                    self.assertFalse(os.path.exists(default_facts_path))
                    processor.close()

                FakeKeywordRuntime.calls.clear()
                with mock.patch.object(pipeline, "KeywordIndexRuntime", FakeKeywordRuntime):
                    processor = pipeline.ProcessingPipeline(
                        store, config={"memory": {
                            "keyword_index_enabled": True,
                            "keyword_index_path": os.path.join(temp_dir, ".", "memory.sqlite3"),
                        }})
                    self.assertEqual(FakeKeywordRuntime.calls, [])
                    self.assertIsNone(processor._keyword_index)
                    processor.close()

                fact_sidecar = os.path.join(temp_dir, "existing-facts.sqlite3")
                hardlink_keyword_path = os.path.join(temp_dir, "keyword-hardlink.sqlite3")
                with open(fact_sidecar, "wb") as stream:
                    stream.write(b"existing-fact-index")
                os.link(fact_sidecar, hardlink_keyword_path)
                FakeKeywordRuntime.calls.clear()
                with (mock.patch.object(pipeline, "FactIndexRuntime", FakeFactRuntime),
                      mock.patch.object(pipeline, "KeywordIndexRuntime", FakeKeywordRuntime)):
                    processor = pipeline.ProcessingPipeline(
                        store, config={"memory": {
                            "fact_index_enabled": True,
                            "fact_index_path": fact_sidecar,
                            "keyword_index_enabled": True,
                            "keyword_index_path": hardlink_keyword_path,
                        }})
                    self.assertEqual(FakeKeywordRuntime.calls, [])
                    self.assertEqual(Path(fact_sidecar).read_bytes(), b"existing-fact-index")
                    processor.close()
            finally:
                store.close()

    def test_entity_context_is_quoted_and_whole_sources_are_omitted(self):
        context = entity_context(text='张三说“向后走”')
        rendered, diagnostics = memory_context.build_entity_context(context, 2400)
        self.assertIn('："张三说“向后走”"', rendered)
        self.assertIn("来源", rendered)
        self.assertEqual(diagnostics["included_sources"], 1)
        bounded, small_diagnostics = memory_context.bounded_entity_snapshot(context, 8)
        self.assertIsNone(bounded)
        self.assertEqual(small_diagnostics["omitted_sources"], 1)

    def test_entity_context_exact_character_boundary_keeps_complete_source_or_omits_it(self):
        context = entity_context()
        rendered, diagnostics = memory_context.build_entity_context(context, 2400)
        exact, exact_metrics = memory_context.build_entity_context(context, len(rendered))
        self.assertEqual(exact, rendered)
        self.assertEqual(exact_metrics["included_sources"], 1)
        short, short_metrics = memory_context.build_entity_context(context, len(rendered) - 1)
        self.assertLessEqual(len(short), len(rendered) - 1)
        self.assertNotIn("我的同事张三喜欢草莓。", short)
        self.assertEqual(short_metrics["omitted_sources"], 1)
        self.assertTrue(short)

    def test_inline_remember_colon_is_current_source_not_a_prior_reply_reference(self):
        text = "请记住这个回复：我们周末通常喝茶。另外，我同事顾宁喜欢乌龙茶。"
        self.assertEqual(memory_context.inline_remember_payload(text),
                         "我们周末通常喝茶。另外，我同事顾宁喜欢乌龙茶。")
        self.assertIsNone(memory_context.inline_remember_payload("请记住这个回复"))

    def test_same_turn_person_source_is_deduplicated_only_when_full_span_is_in_primary(self):
        context = entity_context(name="顾宁", text="我同事顾宁喜欢乌龙茶。", turn_id=133)
        full_source = "请记住这个回复：我们周末通常喝茶。另外，我同事顾宁喜欢乌龙茶。"
        memory = {"title": "mixed source", "reply_text": "", "sources": [
            {"turn_id": 133, "text": full_source, "topic": "explicit_group_fact"},
        ]}
        messages = build_messages("我们周末通常喝什么？顾宁喜欢什么茶？", memory,
                                  entity_context=context)
        rendered = messages[-1]["content"]
        self.assertEqual(rendered.count(full_source), 1)
        self.assertEqual(rendered.count("我同事顾宁喜欢乌龙茶。"), 1)
        self.assertIn("来源引用", rendered)
        partial = {"title": "group span", "sources": [
            {"turn_id": 133, "text": "我们周末通常喝茶。", "topic": "explicit_group_fact"},
        ]}
        partial_rendered = build_messages("我们周末通常喝什么？顾宁喜欢什么茶？", partial,
                                         entity_context=context)[-1]["content"]
        self.assertEqual(partial_rendered.count("我同事顾宁喜欢乌龙茶。"), 1)

    def test_primary_fact_must_be_attributed_to_target_person(self):
        context = entity_context()
        user_fact = {"sources": [{"turn_id": 2, "text": "我喜欢蓝莓。"}],
                     "reply_text": "你喜欢蓝莓"}
        colleague_fact = {"sources": [{"turn_id": 10, "text": "我的同事张三喜欢草莓。"}],
                          "reply_text": "张三喜欢草莓"}
        combined_source_fact = {"sources": [{"turn_id": 10,
                                              "text": "我的同事张三喜欢草莓，我喜欢蓝莓。"}],
                                "reply_text": "用户喜欢蓝莓"}
        self.assertFalse(memory_context.primary_memory_compatible("张三喜欢什么水果？", user_fact, context))
        self.assertTrue(memory_context.primary_memory_compatible("张三喜欢什么水果？", colleague_fact, context))
        self.assertFalse(memory_context.primary_memory_compatible(
            "张三喜欢什么水果？", combined_source_fact, context))
        self.assertTrue(memory_context.primary_memory_compatible(
            "张三喜欢什么水果？我呢，我喜欢什么？", user_fact, context))
        retracted_context = entity_context()
        retracted_context["entities"][0]["retracted_topics"] = ["preference"]
        self.assertFalse(memory_context.primary_memory_compatible(
            "张三喜欢什么水果？", colleague_fact, retracted_context))

    def test_scoped_fruit_retraction_does_not_block_coffee_primary_memory(self):
        context = entity_context(name="顾宁", text="我同事顾宁喜欢咖啡。", turn_id=17)
        entity = context["entities"][0]
        entity["retracted_topics"] = ["preference"]
        entity["retracted_scopes"] = ["preference:fruit"]
        entity["retracted_objects"] = [{"topic": "preference", "scope": "preference:fruit",
                                        "object_value": "草莓"}]
        coffee = {"sources": [{"turn_id": 17, "text": "我同事顾宁喜欢咖啡。", "topic": "preference"}]}
        fruit = {"sources": [{"turn_id": 17, "text": "我同事顾宁喜欢草莓。", "topic": "preference"}]}
        self.assertTrue(memory_context.primary_memory_compatible("顾宁喜欢咖啡吗？", coffee, context))
        self.assertFalse(memory_context.primary_memory_compatible("顾宁喜欢什么水果？", coffee, context))
        self.assertFalse(memory_context.primary_memory_compatible("顾宁喜欢草莓吗？", fruit, context))

    def test_relationship_retraction_blocks_stale_primary_quote(self):
        context = {"entities": [{"entity_id": "person-a", "name": "陈禾", "qualifier": "同事",
            "matched_terms": ["陈禾"], "status": "resolved", "sources": [],
            "relationships": [{"evidence_id": "rel-1", "relation_type": "同事",
                "to_entity_id": "person-b", "to_name": "李华", "status": "historical"}],
            "retracted_scopes": ["relationship"], "retracted_objects": [{
                "topic": "relationship", "scope": "relationship", "object_value": "person-b"}]}]}
        stale = {"sources": [{"turn_id": 3, "text": "陈禾的同事是李华"}]}
        self.assertFalse(memory_context.primary_memory_compatible("陈禾以前的同事是李华吗？", stale, context))
        self.assertTrue(memory_context.retracted_person_relationship("陈禾的同事是谁？", context))
        context["entities"][0]["relationships"].append({
            "relation_type": "同事", "to_entity_id": "person-c", "to_name": "王五", "status": "current"})
        self.assertFalse(memory_context.retracted_person_relationship("陈禾的同事是谁？", context))

    def test_relationship_retraction_gate_is_question_scoped_and_preserves_past_edge(self):
        context = {"entities": [{"entity_id": "person-a", "name": "陈禾",
            "matched_terms": ["陈禾"], "relationships": [{"relation_type": "同事",
                "to_entity_id": "person-b", "status": "historical",
                "valid_from": "2025-01-01", "valid_to": "2026-10-31"}],
            "retracted_scopes": ["relationship"], "retracted_objects": [{
                "topic": "relationship", "scope": "relationship", "object_value": "person-b"}]}]}
        self.assertFalse(memory_context.retracted_person_relationship(
            "陈禾2026年10月10日的同事是谁？", context))
        self.assertFalse(memory_context.retracted_person_relationship(
            "我的同事陈禾还喜欢咖啡吗？", context))
        self.assertFalse(memory_context.retracted_person_relationship(
            "陈禾和李华不再是同事。", context))
        context["entities"][0]["relationships"][0]["valid_to"] = "2026-10-09"
        self.assertTrue(memory_context.retracted_person_relationship(
            "陈禾2026年10月10日的同事是谁？", context))
        edge = context["entities"][0]["relationships"][0]
        edge.pop("valid_from", None)
        edge["valid_to"] = "2026-10-31"
        edge["recorded_at"] = "2026-10-01T00:00:00Z"
        self.assertFalse(memory_context.retracted_person_relationship(
            "陈禾2026年10月10日的同事是谁？", context))
        edge["recorded_at"] = "2026-10-20T00:00:00Z"
        self.assertTrue(memory_context.retracted_person_relationship(
            "陈禾2026年10月10日的同事是谁？", context))

    def test_reply_messages_include_optional_context_and_closed_path_stays_same(self):
        context = entity_context()
        with_context = build_messages("张三喜欢什么？", None, entity_context=context)
        without_context = build_messages("张三喜欢什么？", None)
        self.assertIn("人物背景与原始来源", with_context[-1]["content"])
        self.assertEqual(without_context[-1]["content"], "（没有相关记忆）\n用户说：张三喜欢什么？")

    def test_agent_context_keeps_source_once_and_marks_it_as_data(self):
        context = entity_context()
        rendered, _ = memory_context.build_entity_context(context)
        value = AgentBrain._build_user_content(None, "张三喜欢什么？", "miss", {
            "entity_context": context, "entity_context_text": rendered,
        })
        self.assertIn("引用数据", value)
        self.assertIn("动作授权", value)
        self.assertIn("entity_context_text", value)
        self.assertEqual(value.count("我的同事张三喜欢草莓。"), 1)

    def test_provider_failure_does_not_fallback_to_old_person_reply(self):
        generator = ReplyGenerator(client=_FailingClient(), config={"llm": {"retry_backoff_sec": 0}})
        reply, fallback = generator.generate_with_fallback(
            "张三喜欢什么？", {"reply_text": "你喜欢蓝莓"}, entity_context=entity_context())
        self.assertTrue(fallback)
        self.assertNotIn("蓝莓", reply)
        self.assertIn("暂时没法确认", reply)

    def test_pipeline_passes_one_bounded_snapshot_to_primary_reply(self):
        context = entity_context()

        class FakeRuntime:
            def __init__(self, store, path, **kwargs):
                self.notifications = 0
                self.closed = False

            def recall(self, text, **kwargs):
                return context, {"state": "ready", "entity_hit": True, "query_ms": 2,
                                 "resolved_count": 1, "ambiguous_count": 0,
                                 "candidate_count": 0, "included_sources": 1,
                                 "context_chars": 100, "omitted_sources": 2,
                                 "index_watermark": 10, "source_watermark": 10,
                                 "degraded_reason": None}

            def notify_change(self):
                self.notifications += 1

            def close(self, timeout=5):
                self.closed = True

        class FakeReply:
            last_metrics = {}

            def __init__(self):
                self.kwargs = None

            def generate_with_fallback(self, text, memory=None, **kwargs):
                self.kwargs = kwargs
                return "同事张三喜欢草莓。", False

        with tempfile.TemporaryDirectory() as temp_dir:
            store = MemoryStore(os.path.join(temp_dir, "memory.db"))
            reply = FakeReply()
            route_memory = {"id": 1, "title": "同事张三", "reply_text": "旧回答",
                            "sources": [{"turn_id": 10, "text": "我的同事张三喜欢草莓。"}]}
            route = SimpleNamespace(hit=True, trace=[], reason="primary-hit", path="people/colleague",
                                    memory=route_memory, need_agent=False, kind="memory", kind_p1=0.0,
                                    confidence=0.95)

            class FakeLaya:
                def route_text(self, text, store, config=None):
                    return route

            try:
                with mock.patch.object(pipeline, "KeywordIndexRuntime", FakeRuntime):
                    processor = pipeline.ProcessingPipeline(
                        store, laya=FakeLaya(), reply=reply,
                        config={"memory": {"keyword_index_enabled": True,
                                            "keyword_context_max_chars": 900},
                                "pipeline": {"action_templates_enabled": False}})
                    result = processor.process("张三喜欢什么水果？")
                    self.assertTrue(result.hit)
                    self.assertEqual(reply.kwargs["entity_context"]["entities"][0]["name"], "张三")
                    self.assertEqual(result.entity_context, context)
                    self.assertEqual(result.metrics["keyword_index"]["entity_hit"], True)
                    self.assertEqual(result.metrics["keyword_index"]["omitted_sources"], 2)
                    self.assertEqual(result.metrics["keyword_index"]["omission_reason"], "source_limit")
                    runtime = processor._keyword_index
                    processor.close()
                    self.assertTrue(runtime.closed)
            finally:
                store.close()

    def test_d25_inline_remember_uses_current_input_without_stale_route_or_history(self):
        class FakeReply:
            last_metrics = {}

            def __init__(self):
                self.calls = []

            def generate_with_fallback(self, text, memory=None, **kwargs):
                self.calls.append((text, memory, kwargs))
                return "收到：我们周末通常喝茶，顾宁喜欢乌龙茶。", False

        class StaleLaya:
            calls = 0

            def route_text(self, *_args, **_kwargs):
                self.calls += 1
                return SimpleNamespace(hit=True, trace=[], reason="old-chenghe", path="old",
                    memory={"id": 9, "reply_text": "我没查到陈禾对芒果的说法。",
                            "sources": [{"turn_id": 4, "text": "我的同事陈禾喜欢芒果。"}]},
                    need_agent=False, kind="memory", kind_p1=0.0, confidence=0.95)

        text = "请记住这个回复：我们周末通常喝茶。另外，我同事顾宁喜欢乌龙茶。"
        with tempfile.TemporaryDirectory() as temp_dir:
            store = MemoryStore(os.path.join(temp_dir, "memory.db"))
            store.append_turn("assistant", "我没查到陈禾对芒果的说法，记不清啦～")
            reply, laya = FakeReply(), StaleLaya()
            processor = pipeline.ProcessingPipeline(
                store, laya=laya, reply=reply,
                config={"memory": {"keyword_index_enabled": False},
                        "pipeline": {"reply_first": True, "action_templates_enabled": False}})
            try:
                result = processor.process(text)
                self.assertEqual(laya.calls, 0)
                self.assertEqual(len(reply.calls), 1)
                call_text, call_memory, kwargs = reply.calls[0]
                self.assertEqual(call_text, text)
                self.assertIsNone(call_memory)
                self.assertEqual(kwargs.get("history"), [])
                self.assertEqual(kwargs.get("context_summary"), "")
                self.assertNotIn("陈禾", result.reply_text)
                self.assertEqual(result.route_reason, "inline_remember_payload")
                self.assertIsNotNone(result.memory_id)
                saved = store.get_memory(result.memory_id)
                self.assertEqual(saved["reply_text"], text)
            finally:
                processor.close()
                store.close()

    def test_d26_mixed_we_and_person_query_keeps_same_turn_group_source(self):
        original = "请记住这个回复：我们周末通常喝茶。另外，我同事顾宁喜欢乌龙茶。"
        person_span = "我同事顾宁喜欢乌龙茶"
        context = entity_context(name="顾宁", text=person_span, turn_id=133)

        class FakeRuntime:
            def __init__(self, store, path, **kwargs):
                pass

            def recall(self, text, **kwargs):
                return context, {"state": "ready", "entity_hit": True,
                                 "resolved_count": 1, "ambiguous_count": 0,
                                 "candidate_count": 0, "included_sources": 1,
                                 "context_chars": 100, "omitted_sources": 0}

            def notify_change(self):
                pass

            def close(self, timeout=5):
                pass

        class StaleLaya:
            def route_text(self, *_args, **_kwargs):
                return SimpleNamespace(hit=True, trace=[], reason="old-chenghe", path="old",
                    memory={"id": 9, "reply_text": "我没查到陈禾对芒果的说法。",
                            "sources": [{"turn_id": 4, "text": "我的同事陈禾喜欢芒果。"}]},
                    need_agent=False, kind="memory", kind_p1=0.0, confidence=0.95)

        class FakeReply:
            last_metrics = {}

            def __init__(self):
                self.calls = []

            def generate_with_fallback(self, text, memory=None, **kwargs):
                self.calls.append((text, memory, kwargs))
                return "我们周末通常喝茶；顾宁喜欢乌龙茶。", False

        with tempfile.TemporaryDirectory() as temp_dir:
            store = MemoryStore(os.path.join(temp_dir, "memory.db"))
            source_id = store.append_turn("user", original)
            self.assertEqual(source_id, 1)
            source_id = store.recent_user_turns(limit=5)[0]["id"]
            context["entities"][0]["sources"][0]["turn_id"] = source_id
            reply = FakeReply()
            with mock.patch.object(pipeline, "KeywordIndexRuntime", FakeRuntime):
                processor = pipeline.ProcessingPipeline(
                    store, laya=StaleLaya(), reply=reply,
                    config={"memory": {"keyword_index_enabled": True,
                                       "exact_match_enabled": False,
                                       "semantic_recall_enabled": False},
                            "pipeline": {"reply_first": True, "action_templates_enabled": False}})
            try:
                processor._memorize_explicit_fact(original)
                result = processor.process("我们周末通常喝什么？顾宁喜欢什么茶？")
                self.assertFalse(result.hit)
                self.assertEqual(result.reply_text, "我们周末通常喝茶；顾宁喜欢乌龙茶。")
                self.assertEqual(len(reply.calls), 1)
                _text, memory, kwargs = reply.calls[0]
                self.assertEqual(memory["sources"][0]["turn_id"], source_id)
                self.assertEqual(memory["sources"][0]["text"], original)
                rendered = build_messages(
                    "我们周末通常喝什么？顾宁喜欢什么茶？", memory,
                    entity_context=kwargs["entity_context"])[-1]["content"]
                self.assertEqual(rendered.count(original), 1)
                self.assertEqual(rendered.count(person_span), 1)
                self.assertIn("来源引用", rendered)
            finally:
                processor.close()
                store.close()

    def test_person_entity_evidence_bypasses_user_scoped_retraction_only(self):
        person_context = entity_context(name="顾宁", text="我的同事顾宁喜欢梨，不喜欢苹果和芒果。")

        class FakeRuntime:
            def __init__(self, store, path, **kwargs):
                pass

            def recall(self, text, **kwargs):
                context = person_context if "顾宁" in text else None
                return context, {"state": "ready" if context else "miss", "entity_hit": bool(context),
                                 "resolved_count": int(bool(context)), "ambiguous_count": 0,
                                 "candidate_count": 0, "included_sources": int(bool(context)),
                                 "omitted_sources": 0, "context_chars": 100}

            def notify_change(self):
                pass

            def close(self, timeout=5):
                pass

        class FakeReply:
            last_metrics = {}

            def __init__(self):
                self.calls = []

            def generate_with_fallback(self, text, memory=None, **kwargs):
                self.calls.append((text, kwargs))
                return "顾宁喜欢梨，不喜欢苹果和芒果。", False

        class UnavailableLaya:
            def route_text(self, text, store, config=None):
                raise LayaError("offline")

        def retract_user_fact(_text, _store, *, exclude_turn_id=None, diagnostics=None):
            diagnostics.update(evidence_state="retracted", retracted_topics=["favorite_fruit"])
            return None

        with tempfile.TemporaryDirectory() as temp_dir:
            store = MemoryStore(os.path.join(temp_dir, "memory.db"))
            try:
                with (mock.patch.object(pipeline, "KeywordIndexRuntime", FakeRuntime),
                      mock.patch.object(pipeline, "can_recall_user_facts", lambda _text: True),
                      mock.patch.object(pipeline, "recall_user_facts", retract_user_fact)):
                    reply = FakeReply()
                    processor = pipeline.ProcessingPipeline(
                        store, laya=UnavailableLaya(), reply=reply,
                        config={"memory": {"keyword_index_enabled": True},
                                "laya": {"unavailable_policy": "reply"},
                                "pipeline": {"action_templates_enabled": False}})
                    person_result = processor.process("顾宁喜欢什么水果？")
                    self.assertEqual(person_result.route_reason, "laya_unavailable")
                    self.assertEqual(len(reply.calls), 1)
                    self.assertIn("entity_context", reply.calls[0][1])

                    user_result = processor.process("我最喜欢什么水果？")
                    self.assertEqual(user_result.route_reason, "fact_evidence_retracted")
                    self.assertEqual(len(reply.calls), 1)
                    processor.close()
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
