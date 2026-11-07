"""Tests for ui_server: the pure ApiRouter (no sockets) + a real HTTP pass
against make_server(port=0) for static files / traversal / concurrency.

Store is a real MemoryStore in a TemporaryDirectory; pipeline and agent are
fakes.  No network beyond 127.0.0.1.
"""

from __future__ import annotations

import http.client
import dataclasses
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.request
from unittest import mock

import action_model
import run_robot
import ui_server
from pipeline import ProcessResult
from ui_server import (
    DEFAULT_AUTO_SHUTDOWN_ON_CLOSE,
    DEFAULT_CLOSE_GRACE_SEC,
    DEFAULT_HEARTBEAT_TIMEOUT_SEC,
    ApiRouter,
    ShutdownState,
    ShutdownWatchdog,
    make_server,
    build_ctx,
    shutdown_decision,
    shutdown_settings,
)
from memory_store import MemoryStore


def wave_spec() -> dict:
    return {
        "name": "wave",
        "duration_ms": 500,
        "keyframes": [
            {"t": 0, "joints": {"head_lift": 90}},
            {"t": 500, "joints": {"head_lift": 140}},
        ],
    }


SAMPLE_RESULT = ProcessResult(
    input_text="你好",
    hit=True,
    route_path="greeting/hello",
    memory_id=42,
    reply_text="你好呀，我是小a",
    action=wave_spec(),
    used_agent=False,
    need_agent=False,
    fallback_used=False,
    package={"type": "reply.package", "proto": 1, "text": "你好呀，我是小a"},
    trace=[{"level": 1, "parent": "", "choice": "greeting", "confidence": 0.9, "probabilities": {"greeting": 0.9}}],
    route_reason="命中记忆「问好」",
    latency_ms=26,
)


class FakeIdleCoordinator:
    def __init__(self):
        self.checks = 0

    def request_check(self):
        self.checks += 1

    def status(self):
        return {"threshold": 50, "pending_count": 0, "due": False}


class FakePipeline:
    def __init__(self, error: Exception | None = None, idle_result=None) -> None:
        self.error = error
        self.idle_result = idle_result
        self.process_calls: list[dict] = []
        self.idle_calls: list[dict] = []

    def process(self, text, *, history=None, force_agent=False):
        self.process_calls.append({"text": text, "history": history, "force_agent": force_agent})
        if self.error is not None:
            raise self.error
        return SAMPLE_RESULT

    def maybe_run_idle(self, now=None):
        self.idle_calls.append({"now": now})
        return self.idle_result

    def stats(self):
        return {
            "index_nodes": 3, "memories": 5, "hits": 9, "agent_jobs": 1,
            "processed": 9, "last_idle_ts": "2026-01-01T08:00:00",
        }


class FakeAgent:
    def __init__(self) -> None:
        self.organize_calls: list[dict] = []

    def organize(self, trigger: str = "idle"):
        self.organize_calls.append({"trigger": trigger})
        return {"summary": "合并 1 条重复记忆", "changes": [{"op": "delete_memory", "target": "memory:2"}]}


def body_bytes(payload) -> bytes:
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


class RouterTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = MemoryStore(os.path.join(self._tmp.name, "memory.db"))
        self.pipeline = FakePipeline()
        self.agent = FakeAgent()
        self.router = ApiRouter()
        self.ctx = {
            "pipeline": self.pipeline,
            "store": self.store,
            "agent": self.agent,
            "laya_health": {"ok": True, "loaded": ["english", "multilingual"]},
            "builtins": action_model.builtin_actions(),
            "idle_every_rounds": 50,
            "idle_coordinator": FakeIdleCoordinator(),
        }

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def handle(self, method, path, query=None, body=None):
        return self.router.handle(method, path, query or {}, body, self.ctx)

    def seed_memory(self, action=None) -> int:
        # ensure_path 幂等，会把父节点 greeting 一并建出；直接 create_index 会因父节点不存在而（正确地）抛 ValueError
        self.store.ensure_path(["greeting", "hello"], description="说你好")
        return self.store.create_memory("greeting/hello", "问好", reply_text="你好呀", action=action)


class TestApiEndpoints(RouterTestCase):
    def test_api_state_structure(self):
        status, payload = self.handle("GET", "/api/state")
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["stats"]["processed"], 9)
        self.assertTrue(payload["laya"]["ok"])
        self.assertEqual(payload["agent"]["idle_every_rounds"], 50)
        self.assertEqual(payload["agent"]["idle_pending_rounds"], 0)
        self.assertEqual(payload["counts"]["memories"], 5)
        self.assertGreater(payload["builtin_actions"], 0)

    def test_api_state_laya_health_callable(self):
        self.ctx["laya_health"] = lambda: {"ok": False, "error": "refused"}
        status, payload = self.handle("GET", "/api/state")
        self.assertEqual(status, 200)
        self.assertFalse(payload["laya"]["ok"])

    def test_api_input_calls_pipeline(self):
        status, payload = self.handle("POST", "/api/input", body=body_bytes({"text": "你好"}))
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        result = payload["result"]
        self.assertEqual(result["reply_text"], "你好呀，我是小a")
        self.assertEqual(result["memory_id"], 42)
        self.assertEqual(result["latency_ms"], 26)
        self.assertTrue(result["hit"])
        self.assertEqual(result["package"]["type"], "reply.package")
        self.assertEqual(self.pipeline.process_calls[0]["text"], "你好")
        self.assertIsNone(self.pipeline.process_calls[0]["history"])

    def test_entity_context_and_keyword_metrics_survive_ui_serialization(self):
        entity_context = {"version": 1, "entities": [{"name": "张三", "status": "resolved",
                         "sources": [{"turn_id": 7, "text": "同事张三喜欢草莓", "status": "current"}]}]}
        keyword_metrics = {"state": "ready", "entity_hit": True, "included_sources": 1,
                           "omitted_sources": 0}
        result = dataclasses.replace(SAMPLE_RESULT, input_text="张三喜欢什么？", hit=False,
                  memory_id=None, entity_context=entity_context,
                  metrics={"keyword_index": keyword_metrics})
        self.pipeline.process = lambda *args, **kwargs: result
        status, payload = self.handle("POST", "/api/input", body=body_bytes({"text": "张三喜欢什么？"}))
        self.assertEqual(status, 200)
        self.assertFalse(payload["result"]["hit"], "entity hit must not rewrite primary-memory hit")
        self.assertEqual(payload["result"]["entity_context"], entity_context)
        self.assertEqual(payload["result"]["metrics"]["keyword_index"], keyword_metrics)

        serialized = ui_server._serialize_result(result)
        snapshot = ui_server._serialize_turn_snapshot({"turn_id": "t1", "status": "done",
            "result": serialized, "metrics": serialized["metrics"]})
        self.assertEqual(snapshot["result"]["entity_context"], entity_context)
        self.assertEqual(snapshot["result"]["metrics"]["keyword_index"], keyword_metrics)
        event = ui_server._serialize_sse_event({"id": 1, "type": "reply.done", "turn_id": "t1",
            "data": {"result": serialized}})
        self.assertEqual(event["data"]["result"]["entity_context"], entity_context)
        self.assertEqual(event["data"]["result"]["metrics"]["keyword_index"], keyword_metrics)

    def test_api_input_rejects_missing_or_blank_text(self):
        for body in ({}, {"text": ""}, {"text": "   "}, {"text": 123}):
            status, payload = self.handle("POST", "/api/input", body=body_bytes(body))
            self.assertEqual(status, 400, body)
            self.assertIn("error", payload)

    def test_api_input_invalid_json_400(self):
        status, payload = self.handle("POST", "/api/input", body=b"{not json")
        self.assertEqual(status, 400)
        self.assertIn("error", payload)

    def test_api_input_non_object_body_400(self):
        status, payload = self.handle("POST", "/api/input", body=b"[1,2]")
        self.assertEqual(status, 400)
        self.assertIn("error", payload)

    def test_api_input_pipeline_error_500_without_traceback(self):
        self.pipeline.error = RuntimeError("boom")
        status, payload = self.handle("POST", "/api/input", body=body_bytes({"text": "你好"}))
        self.assertEqual(status, 500)
        self.assertFalse(payload["ok"])
        self.assertIn("error", payload)
        self.assertNotIn("Traceback", json.dumps(payload, ensure_ascii=False))

    def test_api_memory_tree(self):
        self.seed_memory()
        status, payload = self.handle("GET", "/api/memory/tree")
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        top = payload["tree"]["children"][0]
        self.assertEqual(top["path"], "greeting")
        self.assertEqual(top["children"][0]["path"], "greeting/hello")

    def test_api_memory_search(self):
        self.seed_memory()
        status, payload = self.handle("GET", "/api/memory/search", query={"q": "问好"})
        self.assertEqual(status, 200)
        self.assertEqual(len(payload["memories"]), 1)
        status, _ = self.handle("GET", "/api/memory/search")
        self.assertEqual(status, 400)

    def test_api_memory_search_limit_parsed(self):
        self.store.create_index("greeting", "greeting", "打招呼类")
        for i in range(3):
            self.store.create_memory("greeting", f"问好{i}")
        status, payload = self.handle("GET", "/api/memory/search", query={"q": "问好", "limit": "2"})
        self.assertEqual(status, 200)
        self.assertEqual(len(payload["memories"]), 2)

    def test_api_memory_detail_deserializes_action(self):
        mid = self.seed_memory(action=wave_spec())
        status, payload = self.handle("GET", f"/api/memory/{mid}")
        self.assertEqual(status, 200)
        self.assertEqual(payload["memory"]["title"], "问好")
        self.assertEqual(payload["memory"]["action"]["name"], "wave")  # action_json 已反序列化

    def test_api_memory_detail_unknown_404(self):
        status, payload = self.handle("GET", "/api/memory/999")
        self.assertEqual(status, 404)
        self.assertIn("error", payload)

    def test_api_memory_bad_id_404(self):
        status, _ = self.handle("GET", "/api/memory/abc")
        self.assertEqual(status, 404)

    def test_api_memory_node_endpoint(self):
        self.seed_memory()
        self.store.create_memory("greeting/hello", "道别", reply_text="再见")
        status, payload = self.handle("GET", "/api/memory/node", query={"path": "greeting/hello"})
        self.assertEqual(status, 200)
        self.assertEqual(len(payload["memories"]), 2)

    def test_api_agent_organize_uses_manual_trigger(self):
        status, payload = self.handle("POST", "/api/agent/organize")
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["summary"], "合并 1 条重复记忆")
        self.assertEqual(self.agent.organize_calls, [{"trigger": "manual"}])
        self.assertEqual(payload["changes"][0]["op"], "delete_memory")

    def test_api_agent_jobs(self):
        job_id = self.store.start_agent_job("idle")
        self.store.finish_agent_job(job_id, "done", "整理完成", "")
        status, payload = self.handle("GET", "/api/agent/jobs", query={"limit": "5"})
        self.assertEqual(status, 200)
        self.assertEqual(payload["jobs"][0]["id"], job_id)
        self.assertEqual(payload["jobs"][0]["status"], "done")

    def test_api_action_builtins(self):
        status, payload = self.handle("GET", "/api/action/builtins")
        self.assertEqual(status, 200)
        self.assertIn("wave", payload["actions"])
        self.assertIn("label", payload["actions"]["wave"])

    def test_api_idle_tick_queues_explicit_check(self):
        status, payload = self.handle("POST", "/api/idle/tick")
        self.assertEqual(status, 200)
        self.assertTrue(payload["queued"])
        self.assertEqual(self.ctx["idle_coordinator"].checks, 1)
        self.assertEqual(self.pipeline.idle_calls, [])


class TestRouterErrors(RouterTestCase):
    def test_unknown_path_404(self):
        status, payload = self.handle("GET", "/api/nope")
        self.assertEqual(status, 404)
        self.assertIn("error", payload)

    def test_wrong_method_405(self):
        for method, path in (("GET", "/api/input"), ("POST", "/api/state"), ("POST", "/api/memory/tree")):
            status, payload = self.handle(method, path)
            self.assertEqual(status, 405, (method, path))
            self.assertIn("not allowed", payload["error"])

    def test_post_to_memory_detail_405(self):
        status, payload = self.handle("POST", "/api/memory/5")
        self.assertEqual(status, 405)


def http_request(port: int, method: str, path: str, body: bytes | None = None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        headers = {"Content-Type": "application/json"} if body is not None else {}
        conn.request(method, path, body=body, headers=headers)
        resp = conn.getresponse()
        return resp.status, resp.read(), resp.getheader("Content-Type")
    finally:
        conn.close()


class SocketTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        store = MemoryStore(os.path.join(cls._tmp.name, "memory.db"))
        ctx = {
            "pipeline": FakePipeline(),
            "store": store,
            "agent": FakeAgent(),
            "laya_health": {"ok": True},
            "builtins": action_model.builtin_actions(),
            "idle_every_rounds": 50,
            "idle_coordinator": FakeIdleCoordinator(),
        }
        cls.server = make_server("127.0.0.1", 0, ctx)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)
        cls.server.ctx["store"].close()
        cls._tmp.cleanup()

    def test_state_and_index_via_http(self):
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/api/state", timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            data = json.loads(resp.read())
        self.assertTrue(data["ok"])
        self.assertIn("stats", data)
        status, raw, content_type = http_request(self.port, "GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("text/html", content_type)
        self.assertIn(b"robot.js", raw)  # 根路径拿到的是 index.html

    def test_static_js_served_and_missing_file_404(self):
        status, raw, content_type = http_request(self.port, "GET", "/robot.js")
        self.assertEqual(status, 200)
        self.assertIn("javascript", content_type)
        self.assertIn(b"sampleAction", raw)
        status, _, _ = http_request(self.port, "GET", "/no-such-file.css")
        self.assertEqual(status, 404)

    def test_static_traversal_blocked(self):
        for path in ("/../config.json", "/%2e%2e/config.json", "/web/../config.json"):
            status, raw, _ = http_request(self.port, "GET", path)
            self.assertEqual(status, 404, path)
            self.assertIn(b'"ok": false', raw)

    def test_concurrent_requests_both_succeed(self):
        results: dict[int, int] = {}
        barrier = threading.Barrier(2)

        def worker(index: int) -> None:
            barrier.wait()
            status, _, _ = http_request(self.port, "GET", "/api/state")
            results[index] = status

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
        self.assertEqual(results, {0: 200, 1: 200})

    def test_post_json_via_http(self):
        status, raw, _ = http_request(self.port, "POST", "/api/input", body=body_bytes({"text": "你好"}))
        self.assertEqual(status, 200)
        payload = json.loads(raw)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["result"]["reply_text"], "你好呀，我是小a")


# ---- 0013：设置面板配置读写（GET/POST /api/config，打码 + 白名单 + 原子写） ----

REAL_KEY = "sk-0123456789abcdef"


class ConfigTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.config_path = os.path.join(self._tmp.name, "config.json")
        self.router = ApiRouter()
        self.ctx = {"config_path": self.config_path}

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def write_config(self, payload) -> None:
        with open(self.config_path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False)

    def read_config(self) -> dict:
        with open(self.config_path, "r", encoding="utf-8") as fh:
            return json.load(fh)

    def handle(self, method, path, body=None, query=None):
        return self.router.handle(method, path, query or {}, body, self.ctx)

    def default_config(self) -> dict:
        return {
            "llm": {"base_url": "https://ark.example", "api_key": REAL_KEY, "model": "m-1"},
            "asr": {"api_key": "shortkey"},
            "custom": {"keep": 1, "api_key": "sk-hidden-value-xyz"},
        }


class TestConfigGet(ConfigTestCase):
    def test_get_masks_long_key(self):
        self.write_config(self.default_config())
        status, payload = self.handle("GET", "/api/config")
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["config"]["llm"]["api_key"], "sk-0…cdef")
        self.assertNotIn(REAL_KEY, json.dumps(payload, ensure_ascii=False))  # 真 key 绝不外泄

    def test_get_masks_short_key_fully(self):
        self.write_config(self.default_config())
        _, payload = self.handle("GET", "/api/config")
        self.assertEqual(payload["config"]["asr"]["api_key"], "********")  # ≤8 全打码
        self.assertNotIn("shortkey", json.dumps(payload, ensure_ascii=False))

    def test_get_masks_api_key_in_unknown_sections_too(self):
        self.write_config(self.default_config())
        _, payload = self.handle("GET", "/api/config")
        self.assertEqual(payload["config"]["custom"]["keep"], 1)      # 未知分组保留
        self.assertNotIn("sk-hidden-value-xyz", json.dumps(payload, ensure_ascii=False))

    def test_get_missing_file_returns_explicit_error(self):
        status, payload = self.handle("GET", "/api/config")
        self.assertEqual(status, 500)
        self.assertIn("配置读取失败", payload["error"])


class TestConfigPost(ConfigTestCase):
    def test_post_partial_update_whitelist_only(self):
        self.write_config(self.default_config())
        status, payload = self.handle(
            "POST", "/api/config", body=body_bytes({"llm": {"model": "new-model", "temperature": 0.3}})
        )
        self.assertEqual(status, 200)
        cfg = self.read_config()
        self.assertEqual(cfg["llm"]["model"], "new-model")
        self.assertEqual(cfg["llm"]["temperature"], 0.3)
        self.assertEqual(cfg["llm"]["base_url"], "https://ark.example")  # 未提及的键保留
        self.assertEqual(cfg["custom"]["keep"], 1)  # 文件里的未知分组原样保留
        self.assertEqual(payload["updated"], ["llm.model", "llm.temperature"])

    def test_post_unknown_section_400(self):
        self.write_config(self.default_config())
        status, payload = self.handle("POST", "/api/config", body=body_bytes({"robot": {"x": 1}}))
        self.assertEqual(status, 400)
        self.assertIn("unknown config section", payload["error"])

    def test_post_unknown_field_400(self):
        self.write_config(self.default_config())
        status, payload = self.handle("POST", "/api/config", body=body_bytes({"llm": {"evil": 1}}))
        self.assertEqual(status, 400)
        self.assertIn("unknown config field", payload["error"])
        self.assertEqual(self.read_config()["llm"]["model"], "m-1")  # 文件未被改动

    def test_post_pipeline_chat_fast_path_is_whitelisted(self):
        cfg = self.default_config()
        cfg["pipeline"] = {"chat_fast_path": True}
        self.write_config(cfg)
        status, payload = self.handle(
            "POST", "/api/config", body=body_bytes({"pipeline": {"chat_fast_path": False}})
        )
        self.assertEqual(status, 200)
        self.assertTrue(payload["restart_required"])
        self.assertFalse(self.read_config()["pipeline"]["chat_fast_path"])

    def test_post_masked_key_keeps_original(self):
        self.write_config(self.default_config())
        status, payload = self.handle(
            "POST", "/api/config", body=body_bytes({"llm": {"api_key": "sk-0…cdef"}})
        )
        self.assertEqual(status, 200)
        self.assertEqual(payload["updated"], [])  # 打码值 = 不修改
        self.assertEqual(self.read_config()["llm"]["api_key"], REAL_KEY)  # 原 key 完好

    def test_post_real_key_overwrites(self):
        self.write_config(self.default_config())
        status, payload = self.handle(
            "POST", "/api/config", body=body_bytes({"llm": {"api_key": "sk-brand-new"}})
        )
        self.assertEqual(status, 200)
        self.assertEqual(payload["updated"], ["llm.api_key"])
        self.assertTrue(payload["restart_required"])  # 密钥类改动要重启
        self.assertEqual(self.read_config()["llm"]["api_key"], "sk-brand-new")

    def test_post_model_only_requires_restart(self):
        self.write_config(self.default_config())
        self.ctx["config"] = {"llm": {"model": "m-1"}}
        _, payload = self.handle("POST", "/api/config", body=body_bytes({"llm": {"model": "m-2"}}))
        self.assertTrue(payload["restart_required"])
        self.assertTrue(payload["saved"])
        self.assertFalse(payload["applied"])
        self.assertEqual(self.ctx["config"]["llm"]["model"], "m-1")
        self.assertEqual(self.ctx["saved_config"]["llm"]["model"], "m-2")
        class Stats:
            def stats(self): return {}
        self.ctx["pipeline"] = Stats()
        self.router._laya_health = lambda _ctx: {}
        _, state = self.handle("GET", "/api/state")
        self.assertEqual(state["runtime"]["model"], "m-1")
        self.assertEqual(state["runtime"]["configured_model"], "m-2")
        _, again = self.handle("POST", "/api/config", body=body_bytes({"llm": {"model": "m-2"}}))
        self.assertTrue(again["restart_required"])


    def test_post_atomic_no_tmp_leftover(self):
        self.write_config(self.default_config())
        self.handle("POST", "/api/config", body=body_bytes({"llm": {"model": "m-3"}}))
        self.assertFalse(os.path.exists(self.config_path + ".tmp"))
        self.assertEqual(self.read_config()["llm"]["model"], "m-3")

    def test_post_then_get_roundtrip(self):
        self.write_config(self.default_config())
        self.handle("POST", "/api/config", body=body_bytes({"llm": {"model": "m-4"}}))
        _, payload = self.handle("GET", "/api/config")
        self.assertEqual(payload["config"]["llm"]["model"], "m-4")
        self.assertEqual(payload["config"]["llm"]["api_key"], "sk-0…cdef")  # GET 仍打码

    def test_post_bad_json_400(self):
        status, payload = self.handle("POST", "/api/config", body=b"{nope")
        self.assertEqual(status, 400)
        self.assertIn("error", payload)

    def test_post_empty_body_400(self):
        status, _ = self.handle("POST", "/api/config", body=b"{}")
        self.assertEqual(status, 400)

    def test_config_wrong_method_405(self):
        status, payload = self.handle("PATCH", "/api/config")
        self.assertEqual(status, 405)


# ---- 0014：对话历史只读接口（GET /api/conversation） ----

class TestConversation(RouterTestCase):
    def test_conversation_returns_turns(self):
        self.store.append_turn("user", "你好")
        self.store.append_turn("assistant", "你好呀", memory_id=42, outcome="hit")
        status, payload = self.handle("GET", "/api/conversation")
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        turns = payload["turns"]
        self.assertEqual(len(turns), 2)
        self.assertEqual([t["role"] for t in turns], ["user", "assistant"])
        for key in ("ts", "role", "text", "memory_id", "outcome"):
            self.assertIn(key, turns[1])
        self.assertEqual(turns[1]["outcome"], "hit")

    def test_conversation_limit(self):
        for i in range(3):
            self.store.append_turn("user", f"第{i}句")
        _, payload = self.handle("GET", "/api/conversation", query={"limit": "2"})
        self.assertEqual(len(payload["turns"]), 2)
        self.assertEqual([t["text"] for t in payload["turns"]], ["第1句", "第2句"])  # 最近 2 条、正序

    def test_conversation_limit_invalid_and_oversized_fall_back(self):
        self.store.append_turn("user", "第一")
        _, payload = self.handle("GET", "/api/conversation", query={"limit": "abc"})
        self.assertEqual(len(payload["turns"]), 1)  # 非法回落默认 20
        _, payload = self.handle("GET", "/api/conversation", query={"limit": "5000"})
        self.assertEqual(len(payload["turns"]), 1)  # 超上限截到 200，行为一致

    def test_conversation_without_store_returns_empty(self):
        ctx = dict(self.ctx)
        ctx.pop("store")
        status, payload = self.router.handle("GET", "/api/conversation", {}, None, ctx)
        self.assertEqual(status, 200)  # 无 store：空数组而不是 500
        self.assertEqual(payload, {"ok": True, "turns": []})

    def test_conversation_empty_store_returns_empty(self):
        _, payload = self.handle("GET", "/api/conversation")
        self.assertEqual(payload["turns"], [])

    def test_conversation_contains_no_secret_fields(self):
        self.store.append_turn("user", "你好")
        _, payload = self.handle("GET", "/api/conversation")
        body = json.dumps(payload, ensure_ascii=False)
        self.assertNotIn("api_key", body)


# ---- Round-based idle threshold configuration ----

class TestIdleRoundConfig(ConfigTestCase):
    def write_agent_config(self) -> None:
        self.write_config({"agent": {"idle_every_rounds": 50, "model": "m-1"}})

    def test_post_valid_integer_and_numeric_string(self):
        self.write_agent_config()
        status, payload = self.handle("POST", "/api/config", body=body_bytes({"agent": {"idle_every_rounds": "12"}}))
        self.assertEqual(status, 200)
        self.assertEqual(self.read_config()["agent"]["idle_every_rounds"], 12)
        self.assertTrue(payload["restart_required"])
        self.assertFalse(payload["applied"])

    def test_post_rejects_fraction_out_of_range_and_bool(self):
        self.write_agent_config()
        for value in (3.5, 0, 10001, 10 ** 400, True, None, "many"):
            status, _ = self.handle("POST", "/api/config", body=body_bytes({"agent": {"idle_every_rounds": value}}))
            self.assertEqual(status, 400, value)
        self.assertEqual(self.read_config()["agent"]["idle_every_rounds"], 50)


class TestIdleRoundState(RouterTestCase):
    def test_state_reports_active_threshold_and_watermark_count(self):
        status, payload = self.handle("GET", "/api/state")
        self.assertEqual(status, 200)
        self.assertEqual(payload["agent"]["idle_every_rounds"], 50)
        self.assertEqual(payload["agent"]["idle_pending_rounds"], 0)


# ---- 0040：待处理动作（GET /api/pending_actions + /api/state 计数） ----

class PendingPipeline(FakePipeline):
    """带待处理动作队列的假 pipeline。"""

    def __init__(self) -> None:
        super().__init__()
        self._pending: list[dict] = [{
            "text": "讲个笑话", "reply_text": "先聊着", "action": wave_spec(),
            "expression": None, "memory_id": 7, "stage": "action",
            "ts": "2026-10-05T00:00:00",
        }]

    def take_pending_actions(self) -> list[dict]:
        items, self._pending = self._pending, []
        return items

    def pending_action_count(self) -> int:
        return len(self._pending)


class TestPendingActions(RouterTestCase):
    def test_api_pending_actions_returns_and_clears(self):
        self.ctx["pipeline"] = PendingPipeline()
        status, payload = self.handle("GET", "/api/pending_actions")
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(len(payload["actions"]), 1)
        self.assertEqual(payload["actions"][0]["stage"], "action")
        self.assertEqual(payload["actions"][0]["memory_id"], 7)
        # 取走即清空：第二次为空
        status, payload = self.handle("GET", "/api/pending_actions")
        self.assertEqual(status, 200)
        self.assertEqual(payload["actions"], [])

    def test_api_state_reports_pending_count(self):
        # 旧式 pipeline（无该方法）→ 计数 0，不影响既有 state 结构
        _, payload = self.handle("GET", "/api/state")
        self.assertEqual(payload["pending_actions"], 0)
        self.ctx["pipeline"] = PendingPipeline()
        _, payload = self.handle("GET", "/api/state")
        self.assertEqual(payload["pending_actions"], 1)  # 只读计数，不取走
        _, payload = self.handle("GET", "/api/state")
        self.assertEqual(payload["pending_actions"], 1)


# ---- 0044：关闭网页自动关服务（心跳 /api/heartbeat + 关页信标 /api/close + 看门狗） ----

class TestShutdownDecision(unittest.TestCase):
    """纯函数 shutdown_decision：不关 → None，该关 → 原因字符串。"""

    def test_disabled_never_closes(self):
        # auto_shutdown_on_close=false → 什么都不做（即使心跳超时、计划已到）
        self.assertIsNone(shutdown_decision(
            now=1000.0, last_heartbeat=0.0, pending_close_at=10.0,
            enabled=False, heartbeat_timeout_sec=30.0))

    def test_never_heartbeat_never_closes(self):
        # 关键回归：从未收到任何心跳（--no-browser 无头运行 / 自动化探针）→ 永不关闭
        self.assertIsNone(shutdown_decision(
            now=100000.0, last_heartbeat=None, pending_close_at=1.0,
            enabled=True, heartbeat_timeout_sec=30.0))

    def test_pending_close_reached_fires_close_signal(self):
        rule = dict(enabled=True, heartbeat_timeout_sec=30.0)
        self.assertIsNone(shutdown_decision(now=7.999, last_heartbeat=0.0,
                                            pending_close_at=8.0, **rule))  # 宽限期内
        self.assertEqual(shutdown_decision(now=8.0, last_heartbeat=0.0,
                                           pending_close_at=8.0, **rule), "close_signal")

    def test_heartbeat_timeout_fires(self):
        rule = dict(enabled=True, heartbeat_timeout_sec=30.0, pending_close_at=None)
        self.assertIsNone(shutdown_decision(now=30.0, last_heartbeat=0.0, **rule))  # 恰到点不算超时
        self.assertEqual(shutdown_decision(now=30.5, last_heartbeat=0.0, **rule),
                         "heartbeat_timeout")

    def test_pending_takes_precedence_over_timeout(self):
        self.assertEqual(shutdown_decision(
            now=100.0, last_heartbeat=0.0, pending_close_at=8.0,
            enabled=True, heartbeat_timeout_sec=30.0), "close_signal")


class TestShutdownState(unittest.TestCase):
    def test_fresh_state_has_no_heartbeat_and_no_pending(self):
        state = ShutdownState()
        self.assertEqual(state.snapshot(), (None, None))
        self.assertFalse(state.shutdown_pending)

    def test_close_sets_pending_time_without_immediate_action(self):
        state = ShutdownState()
        state.record_heartbeat(now=100.0)
        pending_at = state.request_close(now=100.0, grace_sec=8.0)
        self.assertEqual(pending_at, 108.0)  # 计划在未来 → 不是立即关闭
        self.assertTrue(state.shutdown_pending)
        self.assertEqual(state.snapshot(), (100.0, 108.0))

    def test_heartbeat_cancels_pending_close(self):
        # 关键：刷新页面 = unload 信标 → 重新加载 → 心跳；心跳必须取消计划关闭
        state = ShutdownState()
        state.request_close(now=10.0, grace_sec=8.0)
        self.assertTrue(state.shutdown_pending)
        state.record_heartbeat(now=12.0)
        self.assertFalse(state.shutdown_pending)
        self.assertEqual(state.snapshot(), (12.0, None))


class TestShutdownWatchdog(unittest.TestCase):
    """假时钟 + 假 shutdown 回调：绝不真的关掉测试进程。"""

    def make_watchdog(self, state, *, now, enabled=True, heartbeat_timeout_sec=30.0):
        fired = []
        clock = {"now": float(now)}
        watchdog = ShutdownWatchdog(
            None, state, enabled=enabled, heartbeat_timeout_sec=heartbeat_timeout_sec,
            clock=lambda: clock["now"], on_shutdown=fired.append)
        return watchdog, fired, clock

    def test_grace_expiry_fires_close_signal(self):
        state = ShutdownState()
        state.record_heartbeat(now=0.0)
        state.request_close(now=0.0, grace_sec=8.0)
        watchdog, fired, clock = self.make_watchdog(state, now=5.0)
        self.assertIsNone(watchdog.check_once())  # 宽限期内不关
        self.assertEqual(fired, [])
        clock["now"] = 8.0
        self.assertEqual(watchdog.check_once(), "close_signal")
        self.assertEqual(fired, ["close_signal"])
        self.assertEqual(watchdog.reason, "close_signal")

    def test_heartbeat_during_grace_cancels_close(self):
        state = ShutdownState()
        state.record_heartbeat(now=0.0)
        state.request_close(now=0.0, grace_sec=8.0)
        watchdog, fired, clock = self.make_watchdog(state, now=0.0)
        state.record_heartbeat(now=5.0)  # 宽限期内新心跳（刷新后页面回来了）
        clock["now"] = 20.0
        self.assertIsNone(watchdog.check_once())  # 计划已被心跳取消 → 不关
        self.assertEqual(fired, [])

    def test_heartbeat_timeout_fires_without_close_beacon(self):
        # 页面崩溃/被强杀的兜底：没有 /api/close，心跳静默超时也触发关闭
        state = ShutdownState()
        state.record_heartbeat(now=0.0)
        watchdog, fired, clock = self.make_watchdog(state, now=29.0)
        self.assertIsNone(watchdog.check_once())
        clock["now"] = 31.0
        self.assertEqual(watchdog.check_once(), "heartbeat_timeout")
        self.assertEqual(fired, ["heartbeat_timeout"])

    def test_never_heartbeat_never_fires(self):
        state = ShutdownState()
        watchdog, fired, _ = self.make_watchdog(state, now=100000.0)
        self.assertIsNone(watchdog.check_once())
        self.assertEqual(fired, [])

    def test_disabled_never_fires(self):
        state = ShutdownState()
        state.record_heartbeat(now=0.0)
        state.request_close(now=0.0, grace_sec=8.0)
        watchdog, fired, _ = self.make_watchdog(state, now=100000.0, enabled=False)
        self.assertIsNone(watchdog.check_once())
        self.assertEqual(fired, [])

    def test_run_loop_fires_once_via_thread(self):
        # 真 daemon 线程 + 假时钟：run() 循环里触发一次后退出，不重复触发
        state = ShutdownState()
        state.record_heartbeat(now=0.0)
        times = iter([1.0, 50.0])
        clock = lambda: next(times, 50.0)  # noqa: E731
        fired = threading.Event()
        reasons: list[str] = []

        def on_shutdown(reason: str) -> None:
            reasons.append(reason)
            fired.set()

        watchdog = ShutdownWatchdog(None, state, enabled=True, heartbeat_timeout_sec=30.0,
                                    interval_sec=0.05, clock=clock, on_shutdown=on_shutdown)
        watchdog.start()
        try:
            self.assertTrue(fired.wait(timeout=5.0))
            self.assertEqual(reasons, ["heartbeat_timeout"])
        finally:
            watchdog.stop()
            watchdog.join(timeout=5.0)
        self.assertFalse(watchdog.is_alive())

    def test_default_shutdown_stops_real_serve_forever(self):
        # 默认关闭回调 = httpd.shutdown()：必须能真正停掉 serve_forever 且不死锁
        server = make_server("127.0.0.1", 0, {"auto_shutdown_on_close": False})
        self.addCleanup(server.server_close)
        server.watchdog.stop()  # make_server 自动起的那只：disabled 也不会触发，纯卫生
        state = ShutdownState()
        state.record_heartbeat(now=0.0)
        served = threading.Thread(target=server.serve_forever, daemon=True)
        served.start()
        watchdog = ShutdownWatchdog(server, state, enabled=True, heartbeat_timeout_sec=30.0,
                                    clock=lambda: 100.0)
        self.assertEqual(watchdog.check_once(), "heartbeat_timeout")
        served.join(timeout=5.0)
        self.assertFalse(served.is_alive())


class TestShutdownSettings(unittest.TestCase):
    def test_defaults(self):
        self.assertEqual(shutdown_settings({}), {
            "auto_shutdown_on_close": DEFAULT_AUTO_SHUTDOWN_ON_CLOSE,
            "heartbeat_timeout_sec": DEFAULT_HEARTBEAT_TIMEOUT_SEC,
            "close_grace_sec": DEFAULT_CLOSE_GRACE_SEC,
        })
        self.assertTrue(DEFAULT_AUTO_SHUTDOWN_ON_CLOSE)
        self.assertEqual(DEFAULT_HEARTBEAT_TIMEOUT_SEC, 30.0)
        self.assertEqual(DEFAULT_CLOSE_GRACE_SEC, 8.0)

    def test_reads_ui_section_with_coercion(self):
        settings = shutdown_settings({"ui": {"auto_shutdown_on_close": "no",
                                             "heartbeat_timeout_sec": 45,
                                             "close_grace_sec": "3"}})
        self.assertFalse(settings["auto_shutdown_on_close"])
        self.assertEqual(settings["heartbeat_timeout_sec"], 45.0)
        self.assertEqual(settings["close_grace_sec"], 3.0)

    def test_junk_values_fall_back_to_defaults(self):
        settings = shutdown_settings({"ui": {"heartbeat_timeout_sec": "abc",
                                             "close_grace_sec": None,
                                             "auto_shutdown_on_close": 0}})
        self.assertEqual(settings["heartbeat_timeout_sec"], 30.0)
        self.assertEqual(settings["close_grace_sec"], 8.0)
        self.assertFalse(settings["auto_shutdown_on_close"])  # 0 → False


class HeartbeatRouterTestCase(RouterTestCase):
    """在通用 ctx 上补 0044 的 shutdown 状态与配置。"""

    def setUp(self) -> None:
        super().setUp()
        self.ctx["shutdown"] = ShutdownState()
        self.ctx["auto_shutdown_on_close"] = True
        self.ctx["heartbeat_timeout_sec"] = 30.0
        self.ctx["close_grace_sec"] = 8.0


class TestHeartbeatEndpoint(HeartbeatRouterTestCase):
    def test_heartbeat_returns_ok_and_records_time(self):
        before = time.monotonic()
        status, payload = self.handle("POST", "/api/heartbeat")
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertFalse(payload["shutdown_pending"])  # 没有计划中的关闭
        last, pending = self.ctx["shutdown"].snapshot()
        self.assertIsNone(pending)
        self.assertIsNotNone(last)  # 用 time.monotonic() 记录了时间
        self.assertGreaterEqual(last, before - 1.0)
        self.assertLess(last, time.monotonic() + 1.0)

    def test_heartbeat_reports_pending_close_and_cancels_it(self):
        shutdown = self.ctx["shutdown"]
        shutdown.request_close(now=time.monotonic(), grace_sec=8.0)
        status, payload = self.handle("POST", "/api/heartbeat")
        self.assertEqual(status, 200)
        self.assertTrue(payload["shutdown_pending"])   # 回报本次心跳前有计划关闭
        self.assertFalse(shutdown.shutdown_pending)    # 且已被心跳取消

    def test_heartbeat_missing_state_500(self):
        ctx = dict(self.ctx)
        ctx.pop("shutdown")
        status, payload = self.router.handle("POST", "/api/heartbeat", {}, None, ctx)
        self.assertEqual(status, 500)
        self.assertIn("error", payload)


class TestCloseEndpoint(HeartbeatRouterTestCase):
    def test_close_sets_planned_shutdown_not_immediate(self):
        before = time.monotonic()
        status, payload = self.handle("POST", "/api/close")
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["grace_sec"], 8.0)
        shutdown = self.ctx["shutdown"]
        self.assertTrue(shutdown.shutdown_pending)  # 只设置计划时间，没有立即关闭
        _, pending = shutdown.snapshot()
        self.assertGreater(pending, before)          # 计划在未来
        self.assertLessEqual(pending, before + 9.0)  # = now + grace_sec

    def test_close_missing_state_500(self):
        ctx = dict(self.ctx)
        ctx.pop("shutdown")
        status, payload = self.router.handle("POST", "/api/close", {}, None, ctx)
        self.assertEqual(status, 500)
        self.assertIn("error", payload)

    def test_heartbeat_and_close_wrong_method_405(self):
        status, payload = self.handle("GET", "/api/heartbeat")
        self.assertEqual(status, 405)
        status, payload = self.handle("GET", "/api/close")
        self.assertEqual(status, 405)


class TestWatchdogWithRouter(HeartbeatRouterTestCase):
    def test_pending_close_does_not_affect_normal_requests(self):
        self.handle("POST", "/api/close")
        status, payload = self.handle("GET", "/api/state")
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["stats"]["processed"], 9)
        self.handle("POST", "/api/heartbeat")  # 心跳期间 /api/state 照常
        status, payload = self.handle("GET", "/api/state")
        self.assertEqual(status, 200)


class TestMakeServerShutdownWiring(unittest.TestCase):
    def test_make_server_injects_state_and_starts_watchdog(self):
        server = make_server("127.0.0.1", 0, {})  # 空 ctx 也能工作
        try:
            self.assertIsInstance(server.ctx["shutdown"], ShutdownState)
            self.assertTrue(server.watchdog.is_alive())
        finally:
            server.watchdog.stop()
            server.server_close()

    def test_make_server_respects_disabled_flag(self):
        server = make_server("127.0.0.1", 0, {"auto_shutdown_on_close": False})
        try:
            self.assertFalse(server.watchdog._enabled)
        finally:
            server.watchdog.stop()
            server.server_close()


class TestRunRobotAutoShutdown(unittest.TestCase):
    """run_robot 的 --no-auto-shutdown：参数解析 + 配置覆盖 + ctx 注入。"""

    def test_parse_args_flag(self):
        self.assertTrue(run_robot.parse_args(["--no-auto-shutdown"]).no_auto_shutdown)
        self.assertFalse(run_robot.parse_args([]).no_auto_shutdown)

    def test_override_forces_ui_flag_false(self):
        cfg = {"ui": {"port": 8080, "auto_shutdown_on_close": True}}
        run_robot.apply_auto_shutdown_override(cfg, disabled=True)
        self.assertIs(cfg["ui"]["auto_shutdown_on_close"], False)
        self.assertEqual(cfg["ui"]["port"], 8080)  # 其余键保留

    def test_override_creates_missing_ui_section(self):
        cfg: dict = {}
        run_robot.apply_auto_shutdown_override(cfg, disabled=True)
        self.assertIs(cfg["ui"]["auto_shutdown_on_close"], False)

    def test_override_disabled_leaves_config_alone(self):
        cfg = {"ui": {"auto_shutdown_on_close": True}}
        run_robot.apply_auto_shutdown_override(cfg, disabled=False)
        self.assertIs(cfg["ui"]["auto_shutdown_on_close"], True)

    def test_build_context_injects_shutdown_keys(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = MemoryStore(os.path.join(tmp.name, "memory.db"))
        self.addCleanup(store.close)
        ctx = run_robot.build_context(
            {"ui": {"auto_shutdown_on_close": False, "heartbeat_timeout_sec": 45}},
            store=store, laya=object(), reply=object(), agent=object(),
        )
        self.assertIsInstance(ctx["shutdown"], ShutdownState)
        self.assertIs(ctx["auto_shutdown_on_close"], False)
        self.assertEqual(ctx["heartbeat_timeout_sec"], 45.0)
        self.assertEqual(ctx["close_grace_sec"], DEFAULT_CLOSE_GRACE_SEC)


class TestAutoShutdownHttp(unittest.TestCase):
    """真实 HTTP 上的心跳/关页信标：禁用看门狗，测试进程绝不会被真的关掉。"""

    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        store = MemoryStore(os.path.join(cls._tmp.name, "memory.db"))
        ctx = {
            "pipeline": FakePipeline(),
            "store": store,
            "agent": FakeAgent(),
            "laya_health": {"ok": True},
            "builtins": action_model.builtin_actions(),
            "idle_every_rounds": 50,
            "auto_shutdown_on_close": False,
        }
        cls.server = make_server("127.0.0.1", 0, ctx)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.watchdog.stop()
        cls.server.server_close()
        cls.thread.join(timeout=5)
        cls.server.ctx["store"].close()
        cls._tmp.cleanup()

    def test_heartbeat_roundtrip(self):
        # 0044 修复：本类共用一台服务器，而 %c%test_close_...%c% 按字母序先跑、
        # 已经安排过一次关闭，状态会泄漏到这里（首跳 shutdown_pending 可能为 True）。
        # 该字段的文档语义是"**本次心跳之前**有没有待关闭"，所以改为断言**顺序无关**的性质：
        # 心跳必定取消待关闭 → 紧随其后的第二次心跳必然报 False。
        status, raw, _ = http_request(self.port, "POST", "/api/heartbeat")
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(raw)["ok"])
        status, raw, _ = http_request(self.port, "POST", "/api/heartbeat")
        self.assertEqual(status, 200)
        self.assertFalse(json.loads(raw)["shutdown_pending"])

    def test_close_roundtrip_and_state_still_served(self):
        status, raw, _ = http_request(self.port, "POST", "/api/close")
        self.assertEqual(status, 200)
        payload = json.loads(raw)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["grace_sec"], 8.0)
        status, raw, _ = http_request(self.port, "GET", "/api/state")
        self.assertEqual(status, 200)  # 有计划关闭也不影响正常请求
        self.assertTrue(json.loads(raw)["ok"])


class TestStandaloneRuntime(unittest.TestCase):
    def test_build_ctx_injects_one_shared_agent_without_starting_runtime(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "config.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump({"memory": {"db_path": os.path.join(td, "memory.db")}}, fh)
            fake_store = object()
            with mock.patch.object(ui_server, "MemoryStore", return_value=fake_store), \
                 mock.patch.object(ui_server, "AgentBrain") as agent_cls, \
                 mock.patch.object(ui_server, "ProcessingPipeline") as pipeline_cls:
                ctx = build_ctx(path)
            self.assertEqual(ctx["config_path"], os.path.abspath(path))
            self.assertIs(ctx["agent"], agent_cls.return_value)
            self.assertIs(pipeline_cls.call_args.kwargs["agent"], ctx["agent"])
            self.assertNotIn("runtime", ctx)

    def test_main_attaches_runtime_and_closes_before_store(self):
        class FakeServer:
            server_address = ("127.0.0.1", 8080)
            watchdog = None
            def serve_forever(self): pass
            def server_close(self): pass

        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "config.json")
            with open(path, "w", encoding="utf-8") as fh: json.dump({}, fh)
            store = MemoryStore(db_path=os.path.join(td, "main.db"))
            closed = []
            real_close = store.close
            store_closed = False
            def close_store():
                nonlocal store_closed
                closed.append("store")
                real_close()
                store_closed = True
            store.close = mock.Mock(side_effect=close_store)
            ctx = {"pipeline": object(), "store": store}
            server, runtime = FakeServer(), mock.Mock()
            runtime.close.side_effect = lambda: closed.append("runtime")
            try:
                with mock.patch.object(ui_server, "build_ctx", return_value=ctx), \
                     mock.patch.object(ui_server, "AppRuntime", return_value=runtime) as runtime_cls, \
                     mock.patch.object(ui_server, "make_server", return_value=server) as make_server_mock:
                    self.assertEqual(ui_server.main(["--config", path]), 0)
            finally:
                if not store_closed:
                    real_close()
            runtime_cls.assert_called_once_with(ctx["pipeline"])
            self.assertIs(ctx["runtime"], runtime)
            self.assertIs(make_server_mock.call_args.args[2]["runtime"], runtime)
            runtime.close.assert_called_once_with()
            store.close.assert_called_once_with()
            self.assertEqual(closed, ["runtime", "store"])

    def test_main_returns_two_for_missing_config(self):
        with tempfile.TemporaryDirectory() as td:
            self.assertEqual(ui_server.main(["--config", os.path.join(td, "missing.json")]), 2)


if __name__ == "__main__":
    unittest.main()
