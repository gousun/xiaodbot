"""Isolated tests for the native, one-search foreground reply path."""

from __future__ import annotations

import json
import os
import tempfile
import unittest

from laya_client import RouteResult
from memory_store import MemoryStore
from pipeline import ProcessingPipeline
from web_search import NativeSearchReply, SEARCH_TOOL_NAME


def _call(query: str, *, extra: dict | None = None) -> dict:
    args = {"query": query, **(extra or {})}
    return {"id": "call-1", "type": "function", "function": {
        "name": SEARCH_TOOL_NAME, "arguments": json.dumps(args, ensure_ascii=False)}}


class SequenceClient:
    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []
        self.max_tokens = 200

    def complete(self, messages, tools=None, deadline=None, cancel_event=None):
        self.calls.append({"messages": messages, "tools": tools,
                           "deadline": deadline, "cancel_event": cancel_event})
        return self.replies.pop(0)


def make_reply(client, search_func=None):
    config = {"web_search": {"enabled": True, "count": 3, "timeout": 2},
              "llm": {"provider": "deepseek", "base_url": "https://api.deepseek.com",
                      "api_key": "test-config-key-123456", "model": "deepseek-chat"}}
    instance = NativeSearchReply(config, client_factory=lambda **kwargs: client,
                                 search_func=search_func)
    return instance


class NativeSearchReplyTests(unittest.TestCase):
    def test_stable_question_skips_search_and_omits_private_history(self):
        client = SequenceClient([{"content": "水在标准大气压下约100摄氏度沸腾。", "tool_calls": []}])
        reply = make_reply(client)
        text, metrics = reply.generate(
            "水为什么会沸腾？",
            history=[{"role": "user", "content": "我的电话是13812345678"}],
        )
        self.assertIn("沸腾", text)
        self.assertEqual(metrics["search_status"], "not_needed")
        self.assertEqual(len(client.calls), 1)
        self.assertEqual(client.calls[0]["tools"][0]["function"]["name"], SEARCH_TOOL_NAME)
        self.assertNotIn("13812345678", json.dumps(client.calls[0]["messages"], ensure_ascii=False))

    def test_volatile_question_without_tool_selection_is_truthfully_unresolved(self):
        client = SequenceClient([{"content": "美国现任总统是某某。", "tool_calls": []}])
        text, metrics = make_reply(client).generate("现任美国总统是谁")
        self.assertIn("没有完成联网核实", text)
        self.assertEqual(metrics["search_status"], "search_not_selected")
        self.assertEqual(len(client.calls), 1)

    def test_local_clock_model_reply_is_not_discarded_as_volatile(self):
        client = SequenceClient([{"content": "现在是11点50分。", "tool_calls": []}])
        text, metrics = make_reply(client).generate("现在几点了？")
        self.assertEqual(text, "现在是11点50分。")
        self.assertEqual(metrics["search_status"], "not_needed")
        self.assertEqual(len(client.calls), 1)

    def test_selected_tool_searches_once_then_final_answer_has_evidence(self):
        searched = []
        def fake_search(query, **kwargs):
            searched.append((query, kwargs))
            return {"ok": True, "results": [{"title": "官方资料", "url": "https://example.com/doc",
                                                "summary": "DeepSeek提供工具搜索接口。", "date": "2026-10-20"}]}
        client = SequenceClient([
            {"content": None, "tool_calls": [_call("DeepSeek Search API 最新调用方式")]},
            {"content": "官方资料介绍了工具搜索接口。", "tool_calls": []},
        ])
        reply = make_reply(client, fake_search)
        text, metrics = reply.generate("联网查一下DeepSeek Search API最新调用方式")
        self.assertIn("工具搜索接口", text)
        self.assertEqual(len(searched), 1)
        self.assertEqual(len(client.calls), 2)
        self.assertIsNone(client.calls[1]["tools"])
        self.assertEqual(client.max_tokens, 200)
        self.assertEqual(metrics["search_status"], "success")
        self.assertEqual(metrics["sources"][0]["url"], "https://example.com/doc")

    def test_search_failure_or_empty_results_stops_without_old_model_answer(self):
        for result, expected in (
            ({"ok": False, "error": "timeout", "results": []}, "timeout"),
            ({"ok": True, "results": []}, "no_results"),
        ):
            with self.subTest(expected=expected):
                client = SequenceClient([{"content": None, "tool_calls": [_call("当前汇率")] }])
                reply = make_reply(client, lambda *_args, **_kwargs: result)
                text, metrics = reply.generate("美元人民币当前汇率")
                self.assertIn("无法核实", text)
                self.assertEqual(metrics["search_status"], expected)
                self.assertEqual(len(client.calls), 1)

    def test_unknown_tool_is_never_executed(self):
        client = SequenceClient([{"content": None, "tool_calls": [
            {"id": "x", "function": {"name": "remember", "arguments": "{}"}}]}])
        searched = []
        text, metrics = make_reply(client, lambda *a, **k: searched.append((a, k))).generate("最新新闻")
        self.assertIn("没能完成联网核实", text)
        self.assertEqual(metrics["search_status"], "invalid_tool")
        self.assertEqual(searched, [])


class FakeRoute:
    def __init__(self, hit=True):
        self.hit = hit
        self.calls = []

    def route_text(self, text, store, config=None):
        self.calls.append(text)
        memory = {"id": 7, "index_path": "public/old", "title": "旧缓存",
                  "keywords": "今天嘉兴天气", "reply_text": "旧缓存说晴天", "action": None,
                  "need_agent": 0, "notes": "", "hit_count": 0,
                  "created_at": "2026-01-01T00:00:00", "updated_at": "2026-01-01T00:00:00"}
        return RouteResult(hit=self.hit, path="public/old" if self.hit else None,
                           memory=memory if self.hit else None, confidence=0.9 if self.hit else 0.1,
                           need_agent=False, trace=[], reason="test route")


class BasicReply:
    def __init__(self):
        self.calls = []

    def generate_with_fallback(self, user_text, memory=None, *, history=None,
                               context_summary="", persona="", speech_mode="speech"):
        self.calls.append((user_text, memory))
        return "普通回复", False


class EntityReply(BasicReply):
    def generate_with_fallback(self, user_text, memory=None, *, history=None, context_summary="",
                               persona="", speech_mode="speech", entity_context=None):
        self.calls.append((user_text, memory, entity_context))
        return "按记录，陈禾住在杭州。", False


class FakeEntityIndex:
    def recall(self, text, **kwargs):
        return ({"entities": [{"entity_id": "entity-1", "name": "陈禾",
                               "matched_terms": ["陈禾"], "status": "resolved",
                               "sources": [{"text": "陈禾目前住在杭州。", "status": "current",
                                            "topic": "residence", "turn_id": 10}]}]},
                {"state": "ready", "entity_hit": True, "resolved_count": 1,
                 "ambiguous_count": 0, "candidate_count": 1, "included_sources": 1,
                 "included_relationships": 0, "omitted_relationships": 0,
                 "context_chars": 100, "omitted_sources": 0, "source_watermark": 10,
                 "index_watermark": 10, "degraded_reason": None})

    def notify_change(self):
        return True


class CaptureAgent:
    def __init__(self):
        self.calls = []

    def handle_miss(self, user_text, *, history=None, context=None, cancel_event=None, deadline=None):
        self.calls.append({"user_text": user_text, "context": context})
        return {"reply_text": "按记录回答", "action": None, "memory_id": None,
                "index_path": None, "summary": "", "steps": 0,
                "steps_exhausted": False, "changes": [], "job_id": None}


class FakeSearchReply:
    def __init__(self, status="success"):
        self.status = status
        self.calls = []

    def generate(self, user_text, **kwargs):
        self.calls.append((user_text, kwargs))
        return "搜索结果答复" if self.status == "success" else "无法核实", {
            "used": True, "searched": self.status == "success",
            "search_status": self.status, "sources": []}


class WebSearchPipelineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = MemoryStore(os.path.join(self.tmp.name, "memory.db"))

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def _pipeline(self, *, config, route_hit=True, search_status="success"):
        route, reply, search = FakeRoute(route_hit), BasicReply(), FakeSearchReply(search_status)
        pipeline = ProcessingPipeline(
            self.store, laya=route, reply=reply, web_search_reply=search,
            agent=object(), config=config)
        return pipeline, route, reply, search

    def test_public_turn_uses_same_turn_search_and_bypasses_old_public_hit(self):
        pipeline, _route, reply, search = self._pipeline(
            config={"pipeline": {"action_templates_enabled": False},
                    "web_search": {"enabled": True, "count": 3, "timeout": 2},
                    "local_context": {"network_location_enabled": False}})
        result = pipeline.process("今天嘉兴天气怎么样")
        self.assertEqual(result.route_reason, "web_search_reply")
        self.assertFalse(result.hit)
        self.assertEqual(result.reply_text, "搜索结果答复")
        self.assertFalse(result.fallback_used)
        self.assertEqual(len(search.calls), 1)
        self.assertEqual(reply.calls, [])
        self.assertEqual(result.metrics["web_search"]["search_status"], "success")

    def test_personal_fact_keeps_memory_route_and_does_not_search(self):
        pipeline, _route, reply, search = self._pipeline(
            config={"pipeline": {"action_templates_enabled": False},
                    "web_search": {"enabled": True},
                    "local_context": {"network_location_enabled": False}})
        result = pipeline.process("我最爱吃什么")
        self.assertTrue(result.hit)
        self.assertTrue(reply.calls, "personal-fact path should still use the existing reply/recall flow")
        self.assertIsNotNone(reply.calls[0][1], "personal-fact evidence must remain available")
        self.assertEqual(search.calls, [])

    def test_implicit_default_preserves_legacy_volatile_routing(self):
        pipeline, _route, reply, search = self._pipeline(
            config={"pipeline": {"action_templates_enabled": False},
                    "local_context": {"network_location_enabled": False}})
        result = pipeline.process("今天嘉兴天气怎么样")
        self.assertEqual(result.route_reason, "test route")
        self.assertEqual(result.reply_text, "普通回复")
        self.assertTrue(reply.calls)
        self.assertEqual(search.calls, [])

    def test_explicit_disabled_search_blocks_stale_volatile_hit(self):
        pipeline, _route, reply, search = self._pipeline(
            config={"pipeline": {"action_templates_enabled": False},
                    "web_search": {"enabled": False},
                    "local_context": {"network_location_enabled": False}})
        result = pipeline.process("今天嘉兴天气怎么样")
        self.assertEqual(result.route_reason, "web_search_unavailable")
        self.assertTrue(result.fallback_used)
        self.assertNotIn("旧缓存", result.reply_text)
        self.assertEqual(reply.calls, [])
        self.assertEqual(search.calls, [])

    def test_search_failure_is_terminal_fallback_not_successful_idle_turn(self):
        pipeline, _route, reply, search = self._pipeline(
            config={"pipeline": {"action_templates_enabled": False},
                    "web_search": {"enabled": True},
                    "local_context": {"network_location_enabled": False}},
            search_status="timeout")
        result = pipeline.process("今天嘉兴天气怎么样")
        self.assertTrue(result.fallback_used)
        self.assertEqual(result.metrics["web_search"]["search_status"], "timeout")
        self.assertEqual(result.reply_text, "无法核实")
        self.assertEqual(search.calls[0][1]["local_context"].count("网页搜索"), 0)
        self.assertEqual(reply.calls, [])

    def test_known_person_source_stays_local_even_for_explicit_search_wording(self):
        config = {"pipeline": {"action_templates_enabled": False},
                  "web_search": {"enabled": True},
                  "memory": {"keyword_index_enabled": True},
                  "local_context": {"network_location_enabled": False}}
        route, reply, search, agent = (FakeRoute(hit=True), EntityReply(),
                                       FakeSearchReply("success"), CaptureAgent())
        pipeline = ProcessingPipeline(self.store, laya=route, reply=reply,
                                      web_search_reply=search, agent=agent, config=config)
        pipeline._keyword_index = FakeEntityIndex()
        result = pipeline.process("查一下陈禾现在住哪里")
        self.assertEqual(search.calls, [])
        self.assertTrue(reply.calls or agent.calls)
        context = (reply.calls[0][2] if reply.calls else
                   agent.calls[0]["context"].get("entity_context"))
        self.assertTrue(context and context.get("entities"))
        self.assertIn("陈禾目前住在杭州。", json.dumps(context, ensure_ascii=False))

    def test_sensitive_model_query_is_blocked_before_transport(self):
        client = SequenceClient([{"content": None, "tool_calls": [_call("q7m4p9x2v6n8c3k5")]}])
        searched = []
        reply = make_reply(client, lambda *a, **k: searched.append((a, k)))
        reply.config["llm"]["api_key"] = "q7m4p9x2v6n8c3k5"
        text, metrics = reply.generate("查今天的公共新闻")
        self.assertIn("私人信息", text)
        self.assertEqual(metrics["search_status"], "sensitive_query_blocked")
        self.assertEqual(searched, [])


if __name__ == "__main__":
    unittest.main()
