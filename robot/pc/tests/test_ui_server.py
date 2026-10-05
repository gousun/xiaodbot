"""Tests for ui_server: the pure ApiRouter (no sockets) + a real HTTP pass
against make_server(port=0) for static files / traversal / concurrency.

Store is a real MemoryStore in a TemporaryDirectory; pipeline and agent are
fakes.  No network beyond 127.0.0.1.
"""

from __future__ import annotations

import http.client
import json
import os
import tempfile
import threading
import unittest
import urllib.request

import action_model
from pipeline import ProcessResult
from ui_server import ApiRouter, make_server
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
    reply_text="你好呀，我是小 S",
    action=wave_spec(),
    used_agent=False,
    need_agent=False,
    fallback_used=False,
    package={"type": "reply.package", "proto": 1, "text": "你好呀，我是小 S"},
    trace=[{"level": 1, "parent": "", "choice": "greeting", "confidence": 0.9, "probabilities": {"greeting": 0.9}}],
    route_reason="命中记忆「问好」",
    latency_ms=26,
)


class FakePipeline:
    def __init__(self, error: Exception | None = None, idle_result=None) -> None:
        self.error = error
        self.idle_result = idle_result
        self.process_calls: list[dict] = []
        self.satisfaction_calls: list[dict] = []
        self.idle_calls: list[dict] = []

    def process(self, text, *, history=None, force_agent=False):
        self.process_calls.append({"text": text, "history": history, "force_agent": force_agent})
        if self.error is not None:
            raise self.error
        return SAMPLE_RESULT

    def record_satisfaction(self, memory_id, ok, *, feedback="", user_text=""):
        self.satisfaction_calls.append(
            {"memory_id": memory_id, "ok": ok, "feedback": feedback, "user_text": user_text}
        )
        return {"ok": True, "regenerated": not ok, "memory_id": int(memory_id)}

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
            "idle_interval_sec": 600,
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
        self.assertEqual(payload["agent"]["idle_interval_sec"], 600)
        self.assertEqual(payload["agent"]["last_idle_ts"], "2026-01-01T08:00:00")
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
        self.assertEqual(result["reply_text"], "你好呀，我是小 S")
        self.assertEqual(result["memory_id"], 42)
        self.assertEqual(result["latency_ms"], 26)
        self.assertTrue(result["hit"])
        self.assertEqual(result["package"]["type"], "reply.package")
        self.assertEqual(self.pipeline.process_calls[0]["text"], "你好")
        self.assertIsNone(self.pipeline.process_calls[0]["history"])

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

    def test_api_satisfaction_passthrough(self):
        status, payload = self.handle(
            "POST", "/api/satisfaction",
            body=body_bytes({"memory_id": 5, "ok": False, "feedback": "太僵硬"}),
        )
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["regenerated"])
        call = self.pipeline.satisfaction_calls[0]
        self.assertEqual(call["memory_id"], 5)
        self.assertFalse(call["ok"])
        self.assertEqual(call["feedback"], "太僵硬")

    def test_api_satisfaction_requires_ok_and_memory_id(self):
        status, _ = self.handle("POST", "/api/satisfaction", body=body_bytes({"memory_id": 5}))
        self.assertEqual(status, 400)
        status, _ = self.handle("POST", "/api/satisfaction", body=body_bytes({"ok": True}))
        self.assertEqual(status, 400)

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

    def test_api_idle_tick(self):
        status, payload = self.handle("POST", "/api/idle/tick")
        self.assertEqual(status, 200)
        self.assertFalse(payload["ran"])
        self.pipeline.idle_result = {"summary": "整理完成", "changes": []}
        status, payload = self.handle("POST", "/api/idle/tick")
        self.assertTrue(payload["ran"])
        self.assertEqual(payload["result"]["summary"], "整理完成")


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
            "idle_interval_sec": 600,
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
        self.assertEqual(payload["result"]["reply_text"], "你好呀，我是小 S")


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

    def test_get_missing_file_returns_empty_config(self):
        status, payload = self.handle("GET", "/api/config")
        self.assertEqual(status, 200)  # 约定：文件不存在 → 200 + 空 config（不 404）
        self.assertEqual(payload["config"], {})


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

    def test_post_model_only_restart_not_required(self):
        self.write_config(self.default_config())
        _, payload = self.handle("POST", "/api/config", body=body_bytes({"llm": {"model": "m-2"}}))
        self.assertFalse(payload["restart_required"])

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


# ---- 0021 (R6)：idle 间隔设置（夹取 + 非法值 400 + state 暴露夹取值） ----

class TestIdleIntervalConfig(ConfigTestCase):
    """POST /api/config 的 agent.idle_interval_sec：数字夹取落盘，非法 400。"""

    def write_agent_config(self) -> None:
        self.write_config({"agent": {"idle_interval_sec": 600, "model": "m-1"}})

    def test_post_below_minimum_clamped_in_file(self):
        self.write_agent_config()
        status, payload = self.handle(
            "POST", "/api/config", body=body_bytes({"agent": {"idle_interval_sec": 10}})
        )
        self.assertEqual(status, 200)
        self.assertEqual(self.read_config()["agent"]["idle_interval_sec"], 60)  # 落盘的是 60

    def test_post_float_rounded_down(self):
        self.write_agent_config()
        status, _ = self.handle(
            "POST", "/api/config", body=body_bytes({"agent": {"idle_interval_sec": 300.7}})
        )
        self.assertEqual(status, 200)
        self.assertEqual(self.read_config()["agent"]["idle_interval_sec"], 300)

    def test_post_numeric_string_accepted(self):
        self.write_agent_config()
        status, _ = self.handle(
            "POST", "/api/config", body=body_bytes({"agent": {"idle_interval_sec": "300"}})
        )
        self.assertEqual(status, 200)
        self.assertEqual(self.read_config()["agent"]["idle_interval_sec"], 300)

    def test_post_non_numeric_value_400_and_file_untouched(self):
        self.write_agent_config()
        status, payload = self.handle(
            "POST", "/api/config", body=body_bytes({"agent": {"idle_interval_sec": "每分钟"}})
        )
        self.assertEqual(status, 400)
        self.assertIn("error", payload)
        self.assertEqual(self.read_config()["agent"]["idle_interval_sec"], 600)  # 文件未被改动

    def test_post_none_value_400(self):
        self.write_agent_config()
        status, _ = self.handle(
            "POST", "/api/config", body=body_bytes({"agent": {"idle_interval_sec": None}})
        )
        self.assertEqual(status, 400)

    def test_post_bool_value_400(self):
        self.write_agent_config()
        status, _ = self.handle(
            "POST", "/api/config", body=body_bytes({"agent": {"idle_interval_sec": True}})
        )
        self.assertEqual(status, 400)


class TestIdleIntervalState(RouterTestCase):
    """GET /api/state 的 agent.idle_interval_sec 一律返回夹取后的值。"""

    def test_state_clamps_raw_value(self):
        self.ctx["idle_interval_sec"] = 10  # 模拟拿到未夹取的裸配置
        status, payload = self.handle("GET", "/api/state")
        self.assertEqual(status, 200)
        self.assertEqual(payload["agent"]["idle_interval_sec"], 60)

    def test_state_missing_value_falls_back_to_default(self):
        ctx = dict(self.ctx)
        ctx.pop("idle_interval_sec")
        status, payload = self.router.handle("GET", "/api/state", {}, None, ctx)
        self.assertEqual(status, 200)
        self.assertEqual(payload["agent"]["idle_interval_sec"], 600)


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


if __name__ == "__main__":
    unittest.main()
