"""Tests for pipeline (route -> reply/agent -> device package + hit_log).

No network / no real Laya / no real LLM: laya, reply and agent are fakes; the
store is a real MemoryStore in a TemporaryDirectory; the clock is injectable.
"""

from __future__ import annotations

import os
import sqlite3
import tempfile
import threading
import time
import unittest
from datetime import datetime
from unittest import mock

from action_model import validate_action
from agent_brain import normalize_idle_interval
from laya_client import LayaError, RouteResult
from pipeline import ProcessingPipeline
from protocol import ALL_TYPES, TYPE_REPLY_PACKAGE
from memory_store import MemoryStore, DEFAULT_PERSONA


def wave_spec() -> dict:
    return {
        "name": "wave",
        "duration_ms": 500,
        "keyframes": [
            {"t": 0, "joints": {"head_lift": 90}},
            {"t": 500, "joints": {"head_lift": 140}},
        ],
    }


def make_memory(mid: int = 42, need_agent: int = 0, action: dict | None = None) -> dict:
    return {
        "id": mid,
        "index_path": "greeting/hello",
        "title": "问好",
        "keywords": "你好",
        "reply_text": "你好呀",
        "action": action,
        "need_agent": need_agent,
        "notes": "",
        "hit_count": 0,
        "created_at": "2026-01-01T00:00:00",
        "updated_at": "2026-01-01T00:00:00",
    }


def hit_route(memory: dict | None = None, need_agent: bool = False, trace: list | None = None) -> RouteResult:
    return RouteResult(
        hit=True,
        path="greeting/hello",
        memory=memory if memory is not None else make_memory(),
        confidence=0.9,
        need_agent=need_agent,
        trace=trace or [],
        reason="命中记忆「问好」",
    )


def miss_route(need_agent: bool = False, trace: list | None = None,
               kind: str = "", kind_p1: float = 0.0) -> RouteResult:
    return RouteResult(
        hit=False,
        path=None,
        memory=None,
        confidence=0.2,
        need_agent=need_agent,
        trace=trace or [],
        reason="索引为空",
        kind=kind,
        kind_p1=kind_p1,
    )


AGENT_RESULT = {
    "reply_text": "我来学",
    "action": None,
    "memory_id": 7,
    "index_path": "new/node",
    "summary": "造了记忆",
    "steps": 1,
    "steps_exhausted": False,
    "changes": [],
    "job_id": 1,
}


class FakeLaya:
    def __init__(self, route_result=None, error: Exception | None = None) -> None:
        self.route_result = route_result
        self.error = error
        self.calls: list[dict] = []

    def route_text(self, text, store, config=None):
        self.calls.append({"text": text, "store": store, "config": config})
        if self.error is not None:
            raise self.error
        return self.route_result


class FakeReply:
    def __init__(self, text: str = "好的呀", fell_back: bool = False) -> None:
        self.text = text
        self.fell_back = fell_back
        self.calls: list[dict] = []

    # 0042a：pipeline 现在总是传 context_summary，假件必须收下并记录（默认 "" 不影响既有断言）
    # 0043：pipeline 现在总是传 persona，同理收下并记录（夹具形参调整，不是断言改动）
    def generate_with_fallback(self, user_text, memory=None, *, history=None, context_summary="",
                               persona=""):
        self.calls.append({"user_text": user_text, "memory": memory, "history": history,
                           "context_summary": context_summary, "persona": persona})
        return (self.text, self.fell_back)


_DEFAULT = object()


class FakeAgent:
    def __init__(self, result=_DEFAULT) -> None:
        # result=None 显式表示"agent 返回 None"（测缺字段容错）；不传用默认结果。
        self.result = dict(AGENT_RESULT) if result is _DEFAULT else result
        self.miss_calls: list[dict] = []
        self.organize_calls: list[dict] = []

    def handle_miss(self, user_text, *, history=None):
        self.miss_calls.append({"user_text": user_text, "history": history})
        return self.result

    def organize(self, trigger: str = "idle"):
        self.organize_calls.append({"trigger": trigger})
        return {"summary": "整理完成", "changes": [{"op": "update_memory", "target": "memory:1"}]}


class PipelineTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = MemoryStore(os.path.join(self._tmp.name, "memory.db"))

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def pipeline(self, *, laya=None, reply=None, agent=None, persona_llm=None, config=None,
                 clock=None) -> ProcessingPipeline:
        return ProcessingPipeline(
            self.store,
            laya=laya if laya is not None else FakeLaya(route_result=miss_route()),
            reply=reply if reply is not None else FakeReply(),
            agent=agent if agent is not None else FakeAgent(),
            persona_llm=persona_llm,
            config=config if config is not None else {},
            clock=clock,
        )


class TestProcessPaths(PipelineTestCase):
    def test_hit_uses_reply_with_the_hit_memory(self):
        memory = make_memory()
        route = RouteResult(hit=True, path="greeting/hello", memory=memory, confidence=0.9,
                            need_agent=False, trace=[], reason="命中")
        reply = FakeReply(text="你好呀，我是小a")
        agent = FakeAgent()
        result = self.pipeline(laya=FakeLaya(route_result=route), reply=reply, agent=agent).process("你好")
        self.assertTrue(result.hit)
        self.assertEqual(result.route_path, "greeting/hello")
        self.assertEqual(result.memory_id, 42)
        self.assertEqual(result.reply_text, "你好呀，我是小a")
        self.assertFalse(result.used_agent)
        self.assertFalse(result.fallback_used)
        self.assertEqual(reply.calls[0]["memory"], memory)  # 命中的那条记忆原样传给 reply
        self.assertEqual(agent.miss_calls, [])

    def test_miss_calls_agent(self):
        reply = FakeReply()
        agent = FakeAgent()
        result = self.pipeline(laya=FakeLaya(route_result=miss_route()), reply=reply, agent=agent).process("讲个笑话")
        self.assertFalse(result.hit)
        self.assertTrue(result.used_agent)
        self.assertEqual(result.reply_text, "我来学")
        self.assertEqual(result.memory_id, 7)
        self.assertEqual(result.route_path, "new/node")
        self.assertEqual(len(agent.miss_calls), 1)
        self.assertEqual(reply.calls, [])

    def test_memory_need_agent_flag_routes_to_agent(self):
        route = RouteResult(hit=True, path="greeting/hello", memory=make_memory(need_agent=1),
                            confidence=0.9, need_agent=False, trace=[], reason="命中")
        reply = FakeReply()
        agent = FakeAgent()
        result = self.pipeline(laya=FakeLaya(route_result=route), reply=reply, agent=agent).process("你好")
        self.assertTrue(result.used_agent)
        self.assertTrue(result.need_agent)
        self.assertEqual(len(agent.miss_calls), 1)
        self.assertEqual(reply.calls, [])

    def test_force_agent_flag_routes_to_agent(self):
        reply = FakeReply()
        agent = FakeAgent()
        result = self.pipeline(laya=FakeLaya(route_result=hit_route()), reply=reply, agent=agent).process(
            "你好", force_agent=True
        )
        self.assertTrue(result.used_agent)
        self.assertTrue(result.need_agent)
        self.assertEqual(len(agent.miss_calls), 1)
        self.assertEqual(reply.calls, [])

    def test_route_need_agent_flag_routes_to_agent(self):
        route = RouteResult(hit=True, path="greeting/hello", memory=make_memory(), confidence=0.9,
                            need_agent=True, trace=[], reason="命中但疑似超出记忆")
        agent = FakeAgent()
        result = self.pipeline(laya=FakeLaya(route_result=route), agent=agent).process("你好")
        self.assertTrue(result.used_agent)
        self.assertTrue(result.need_agent)
        self.assertEqual(len(agent.miss_calls), 1)

    def test_laya_error_policy_agent_default(self):
        agent = FakeAgent()
        reply = FakeReply()
        result = self.pipeline(
            laya=FakeLaya(error=LayaError("refused")), reply=reply, agent=agent, config={}
        ).process("你好")
        self.assertFalse(result.hit)
        self.assertEqual(result.route_reason, "laya_unavailable")
        self.assertTrue(result.used_agent)
        self.assertEqual(len(agent.miss_calls), 1)
        self.assertEqual(reply.calls, [])
        self.assertEqual(self.store.recent_hits()[0]["outcome"], "laya_unavailable")

    def test_laya_error_policy_reply(self):
        reply = FakeReply(text="凑合答")
        agent = FakeAgent()
        result = self.pipeline(
            laya=FakeLaya(error=LayaError("refused")),
            reply=reply,
            agent=agent,
            config={"laya": {"unavailable_policy": "reply"}},
        ).process("你好")
        self.assertEqual(result.route_reason, "laya_unavailable")
        self.assertFalse(result.used_agent)
        self.assertEqual(result.reply_text, "凑合答")
        self.assertEqual(len(reply.calls), 1)
        self.assertIsNone(reply.calls[0]["memory"])
        self.assertEqual(agent.miss_calls, [])

    def test_process_never_raises_on_garbage(self):
        agent = FakeAgent(result={})  # agent 返回缺字段
        pipeline = self.pipeline(laya=FakeLaya(route_result=hit_route()), agent=agent)
        for text in ("", None, "正常输入"):
            result = pipeline.process(text)
            self.assertIsInstance(result.reply_text, str)
            self.assertIsInstance(result.package, dict)
        # agent 返回非 dict、命中记忆为 None 也不抛
        pipeline = self.pipeline(
            laya=FakeLaya(route_result=RouteResult(hit=True, path="p", memory=None, confidence=0.9,
                                                   need_agent=False, trace=[], reason="x")),
            agent=FakeAgent(result=None),
        )
        result = pipeline.process("你好")
        self.assertFalse(result.used_agent)
        self.assertEqual(result.reply_text, "好的呀")

    def test_no_laya_client_still_degrades_to_agent(self):
        # laya=None 时 pipeline 会按配置自建客户端；索引为空 → 走 MISS 分支交给 agent，绝不抛。
        # （0022 起「你好」这类确定性寒暄在空索引也改走 LLM，故这里用非寒暄文本验证 agent 降级。）
        agent = FakeAgent()
        result = self.pipeline(laya=None, agent=agent).process("讲个笑话")
        self.assertTrue(result.used_agent)
        self.assertEqual(len(agent.miss_calls), 1)
        self.assertFalse(result.hit)
        self.assertTrue(result.route_reason)


class TestPackageAndLog(PipelineTestCase):
    def test_package_structure_fields(self):
        result = self.pipeline(laya=FakeLaya(route_result=hit_route())).process("你好")
        package = result.package
        self.assertEqual(package["type"], "reply.package")
        self.assertEqual(package["proto"], 1)
        self.assertEqual(package["text"], "好的呀")
        self.assertIsNone(package["action"])
        self.assertEqual(package["memory_id"], 42)
        self.assertIsInstance(package["ts"], float)
        self.assertEqual(
            package["tts"],
            {"format": "pcm_s16le", "sample_rate": 16000, "channels": 1},
        )

    def test_package_carries_valid_action(self):
        spec = wave_spec()
        route = RouteResult(hit=True, path="greeting/hello", memory=make_memory(action=spec),
                            confidence=0.9, need_agent=False, trace=[], reason="命中")
        result = self.pipeline(laya=FakeLaya(route_result=route)).process("你好")
        self.assertEqual(result.package["action"], spec)

    def test_package_drops_invalid_action(self):
        bad = {"name": "broken", "duration_ms": 0, "keyframes": []}
        route = RouteResult(hit=True, path="greeting/hello", memory=make_memory(action=bad),
                            confidence=0.9, need_agent=False, trace=[], reason="命中")
        result = self.pipeline(laya=FakeLaya(route_result=route)).process("你好")
        self.assertIsNone(result.package["action"])
        self.assertIsNotNone(validate_action(bad))  # 确认那确实是非法 spec

    def test_hit_log_outcome_hit(self):
        self.pipeline(laya=FakeLaya(route_result=hit_route())).process("你好")
        row = self.store.recent_hits()[0]
        self.assertEqual(row["outcome"], "hit")
        self.assertEqual(row["memory_id"], 42)
        self.assertEqual(row["route_path"], "greeting/hello")
        self.assertEqual(row["confidence"], 0.9)

    def test_hit_log_outcome_miss(self):
        self.pipeline(laya=FakeLaya(route_result=miss_route())).process("讲个笑话")
        row = self.store.recent_hits()[0]
        self.assertEqual(row["outcome"], "miss")

    def test_hit_log_outcome_agent_created(self):
        route = RouteResult(hit=True, path="greeting/hello", memory=make_memory(need_agent=1),
                            confidence=0.9, need_agent=False, trace=[], reason="命中")
        self.pipeline(laya=FakeLaya(route_result=route)).process("你好")
        self.assertEqual(self.store.recent_hits()[0]["outcome"], "agent_created")

    def test_trace_passthrough(self):
        trace = [{"level": 1, "parent": "", "choice": "greeting", "confidence": 0.9, "probabilities": {}}]
        result = self.pipeline(laya=FakeLaya(route_result=hit_route(trace=trace))).process("你好")
        self.assertEqual(result.trace, trace)

    def test_history_passthrough(self):
        history = [{"role": "user", "content": "在吗"}]
        reply = FakeReply()
        self.pipeline(laya=FakeLaya(route_result=hit_route()), reply=reply).process("你好", history=history)
        self.assertEqual(reply.calls[0]["history"], history)

    def test_latency_ms_recorded_with_injected_clock(self):
        values = iter([1000.0, 1002.5])
        result = self.pipeline(
            laya=FakeLaya(route_result=hit_route()), clock=lambda: next(values)
        ).process("你好")
        self.assertEqual(result.latency_ms, 2500)
        self.assertEqual(result.package["ts"], 1002.5)


class TestIdle(PipelineTestCase):
    def seed_memory(self, action: dict | None = None) -> int:
        self.store.create_index("greeting", "greeting", "问候类")  # 父节点必须先建，否则 create_index 正确地抛 ValueError
        self.store.create_index("greeting/hello", "hello", "说你好")
        return self.store.create_memory("greeting/hello", "问好", reply_text="你好呀", action=action)

    def test_maybe_run_idle_interval_boundaries(self):
        agent = FakeAgent()
        pipeline = self.pipeline(agent=agent)
        self.assertIsNone(pipeline.stats()["last_idle_ts"])
        self.assertIsNotNone(pipeline.maybe_run_idle(now=1000.0))  # 从未跑过 → 跑
        self.assertIsNone(pipeline.maybe_run_idle(now=1005.0))  # 5s < 600s → 不跑
        self.assertIsNotNone(pipeline.maybe_run_idle(now=1600.0))  # 600s >= 600s → 跑
        self.assertEqual(len(agent.organize_calls), 2)
        self.assertEqual(agent.organize_calls[0]["trigger"], "idle")
        self.assertIsNotNone(pipeline.stats()["last_idle_ts"])

    def test_maybe_run_idle_uses_clock_when_now_omitted(self):
        values = iter([1000.0, 2000.0])
        agent = FakeAgent()
        pipeline = self.pipeline(agent=agent, clock=lambda: next(values))
        pipeline.maybe_run_idle()
        pipeline.maybe_run_idle()
        self.assertEqual(len(agent.organize_calls), 2)  # 1000s >= 600s

    def test_stats_fields(self):
        agent = FakeAgent()
        pipeline = self.pipeline(agent=agent)
        pipeline.process("第一条")
        pipeline.process("第二条")
        stats = pipeline.stats()
        self.assertEqual(stats["processed"], 2)
        self.assertEqual(stats["hits"], 2)
        self.assertIn("index_nodes", stats)
        self.assertIn("memories", stats)
        self.assertIn("agent_jobs", stats)
        self.assertIsNone(stats["last_idle_ts"])


class TestProtocol(unittest.TestCase):
    def test_reply_package_type_registered(self):
        self.assertEqual(TYPE_REPLY_PACKAGE, "reply.package")
        self.assertIn(TYPE_REPLY_PACKAGE, ALL_TYPES)


# ---- 0012b：表情接进链路（expression 字段 / package / conversation / history） ----

def happy_spec() -> dict:
    return {"name": "happy", "label": "开心",
            "eyes": {"openness": 0.65, "width": 1.0, "squint": 0.35, "shape": "arc_up"},
            "mouth": {"curve": 0.9, "open": 0.2}, "color": "#7CE0FF", "ttl_ms": 2500}


def sad_spec() -> dict:
    return {"name": "sad", "label": "难过",
            "eyes": {"openness": 0.45, "width": 0.9, "squint": -0.2, "shape": "arc_down"},
            "mouth": {"curve": -0.7, "open": 0.1}, "color": "#7CB8FF", "ttl_ms": 3000}


class TestExpressionWiring(PipelineTestCase):
    def test_hit_carries_expression_from_memory(self):
        memory = make_memory()
        memory["expression"] = happy_spec()
        route = RouteResult(hit=True, path="greeting/hello", memory=memory, confidence=0.9,
                            need_agent=False, trace=[], reason="命中")
        result = self.pipeline(laya=FakeLaya(route_result=route)).process("你好")
        self.assertEqual(result.expression, happy_spec())
        self.assertEqual(result.package["expression"], happy_spec())

    def test_hit_without_expression_is_none(self):
        result = self.pipeline(laya=FakeLaya(route_result=hit_route())).process("你好")
        self.assertIsNone(result.expression)
        self.assertIsNone(result.package["expression"])

    def test_agent_expression_passthrough_on_miss(self):
        agent = FakeAgent(result={**AGENT_RESULT, "expression": happy_spec()})
        result = self.pipeline(laya=FakeLaya(route_result=miss_route()), agent=agent).process("讲个笑话")
        self.assertEqual(result.expression, happy_spec())
        self.assertEqual(result.package["expression"], happy_spec())

    def test_need_agent_hit_uses_agent_expression_not_memory(self):
        memory = make_memory()
        memory["expression"] = sad_spec()
        route = RouteResult(hit=True, path="greeting/hello", memory=memory, confidence=0.9,
                            need_agent=True, trace=[], reason="命中但超范围")
        agent = FakeAgent(result={**AGENT_RESULT, "expression": happy_spec()})
        result = self.pipeline(laya=FakeLaya(route_result=route), agent=agent).process("你好")
        self.assertEqual(result.expression, happy_spec())  # 用 agent 的，不回落记忆

    def test_agent_expression_none_stays_none(self):
        route = RouteResult(hit=True, path="greeting/hello", memory=make_memory(), confidence=0.9,
                            need_agent=True, trace=[], reason="命中")
        result = self.pipeline(laya=FakeLaya(route_result=route), agent=FakeAgent()).process("你好")
        self.assertIsNone(result.expression)
        self.assertIn("expression", result.package)  # 键存在，值为 null

    def test_process_writes_two_conversation_turns(self):
        self.pipeline(laya=FakeLaya(route_result=hit_route())).process("你好")
        turns = self.store.recent_turns()
        self.assertEqual([t["role"] for t in turns], ["user", "assistant"])
        self.assertEqual(turns[0]["text"], "你好")
        self.assertEqual(turns[1]["text"], "好的呀")
        self.assertEqual(turns[1]["memory_id"], 42)
        self.assertEqual(turns[1]["outcome"], "hit")

    def test_reply_history_excludes_current_user_turn(self):
        self.store.append_turn("user", "上一句")
        self.store.append_turn("assistant", "上一答")
        reply = FakeReply()
        self.pipeline(laya=FakeLaya(route_result=hit_route()), reply=reply).process("新句子")
        self.assertEqual(
            reply.calls[0]["history"],
            [{"role": "user", "content": "上一句"}, {"role": "assistant", "content": "上一答"}],
        )

    def test_history_turns_config(self):
        for i in range(4):
            self.store.append_turn("user", f"旧{i}")
        reply = FakeReply()
        self.pipeline(
            laya=FakeLaya(route_result=hit_route()), reply=reply,
            config={"llm": {"history_turns": 2}},
        ).process("新句子")
        history = reply.calls[0]["history"]
        self.assertEqual([h["content"] for h in history], ["旧2", "旧3"])

    def test_history_window_sec_config(self):
        for i in range(3):
            self.store.append_turn("user", f"旧{i}")
        import sqlite3
        raw = sqlite3.connect(self.store.db_path)
        try:
            raw.execute("UPDATE conversation SET ts = '2020-01-01T00:00:00'")
            raw.commit()
        finally:
            raw.close()
        reply = FakeReply()
        self.pipeline(
            laya=FakeLaya(route_result=hit_route()), reply=reply,
            config={"llm": {"history_window_sec": 600}},
        ).process("新句子")
        self.assertIsNone(reply.calls[0]["history"])  # 全部超出窗口 → 不带历史

    def test_explicit_history_takes_priority(self):
        self.store.append_turn("user", "库里的")
        reply = FakeReply()
        explicit = [{"role": "user", "content": "显式"}]
        self.pipeline(laya=FakeLaya(route_result=hit_route()), reply=reply).process(
            "你好", history=explicit
        )
        self.assertIs(reply.calls[0]["history"], explicit)


# ---- 0021 (R6)：idle 间隔最短下限夹取 ----

class TestNormalizeIdleInterval(unittest.TestCase):
    def test_cases(self):
        self.assertEqual(normalize_idle_interval(None), 600)      # 缺失 → 默认
        self.assertEqual(normalize_idle_interval(0), 60)          # 0 → 夹到下限
        self.assertEqual(normalize_idle_interval(-5), 60)         # 负数 → 夹到下限
        self.assertEqual(normalize_idle_interval(59), 60)         # 59 → 夹到下限
        self.assertEqual(normalize_idle_interval(60), 60)         # 恰为下限
        self.assertEqual(normalize_idle_interval(900), 900)       # 合法值原样
        self.assertEqual(normalize_idle_interval("300"), 300)     # 数字字符串
        self.assertEqual(normalize_idle_interval(300.7), 300)     # 浮点取整
        self.assertEqual(normalize_idle_interval("垃圾"), 600)    # 非数字字符串 → 默认
        self.assertEqual(normalize_idle_interval(True), 600)      # bool 视为非法


class TestIdleIntervalClamp(PipelineTestCase):
    def test_interval_below_minimum_clamped_in_maybe_run_idle(self):
        agent = FakeAgent()
        pipeline = self.pipeline(agent=agent, config={"agent": {"idle_interval_sec": 10}})
        self.assertIsNotNone(pipeline.maybe_run_idle(now=1000.0))   # 从未跑过 → 跑
        # 关键判别点：10s 后不该跑（未夹取时 10s 就会触发）
        self.assertIsNone(pipeline.maybe_run_idle(now=1010.0))
        self.assertIsNotNone(pipeline.maybe_run_idle(now=1060.0))   # 60s >= 夹取后的 60s → 跑
        self.assertEqual(len(agent.organize_calls), 2)

    def test_interval_of_59_clamps_to_60(self):
        agent = FakeAgent()
        pipeline = self.pipeline(agent=agent, config={"agent": {"idle_interval_sec": 59}})
        pipeline.maybe_run_idle(now=1000.0)
        self.assertIsNone(pipeline.maybe_run_idle(now=1059.0))      # 59s < 60s → 不跑
        self.assertIsNotNone(pipeline.maybe_run_idle(now=1060.0))   # 60s → 跑
        self.assertEqual(len(agent.organize_calls), 2)


# ---- 0027 (④)：带动作的回答都进记忆 ----

def agent_action_result() -> dict:
    return {
        "reply_text": "我来学",
        "action": wave_spec(),
        "memory_id": None,
        "index_path": "new/node",
        "summary": "造了动作",
        "steps": 1,
        "steps_exhausted": False,
        "changes": [],
        "job_id": 1,
    }


class TestActionMemorized(PipelineTestCase):
    def test_agent_action_without_memory_gets_memorized(self):
        agent = FakeAgent(result=agent_action_result())
        result = self.pipeline(
            laya=FakeLaya(route_result=miss_route()), agent=agent
        ).process("教我挥手")
        self.assertIsNotNone(result.memory_id)
        self.assertEqual(result.package["memory_id"], result.memory_id)  # package 同步回填
        self.assertEqual(self.store.recent_hits()[0]["outcome"], "action_memorized")
        memories = self.store.find_memories("action")
        self.assertEqual(len(memories), 1)
        self.assertEqual(memories[0]["action"]["name"], "wave")
        self.assertEqual(memories[0]["reply_text"], "我来学")
        self.assertEqual(memories[0]["keywords"], "")  # keywords 留空

    def test_fallback_action_index_created(self):
        agent = FakeAgent(result=agent_action_result())
        self.pipeline(laya=FakeLaya(route_result=miss_route()), agent=agent).process("教我挥手")
        self.assertIsNotNone(self.store.get_index("action"))  # 兜底索引被正确创建

    def test_memorized_memory_title_from_reply_and_findable(self):
        agent = FakeAgent(result=agent_action_result())
        self.pipeline(laya=FakeLaya(route_result=miss_route()), agent=agent).process("教我挥手")
        memories = self.store.find_memories("action")
        self.assertEqual(memories[0]["title"], "我来学")  # 回复前 20 字作标题

    def test_miss_without_action_does_not_memorize(self):
        before = self.store.stats()["memories"]
        agent = FakeAgent()  # AGENT_RESULT：action=None
        self.pipeline(laya=FakeLaya(route_result=miss_route()), agent=agent).process("讲个笑话")
        self.assertEqual(self.store.stats()["memories"], before)  # 数量不变

    def test_hit_with_new_action_updates_memory_not_create(self):
        self.store.ensure_path(["greeting", "hello"], description="说你好")
        mid = self.store.create_memory("greeting/hello", "问好", reply_text="你好呀")
        before = self.store.stats()["memories"]
        route = RouteResult(hit=True, path="greeting/hello", memory=make_memory(mid=mid, action=None),
                            confidence=0.9, need_agent=True, trace=[], reason="命中但超范围")
        agent = FakeAgent(result={**AGENT_RESULT, "action": wave_spec(), "memory_id": None})
        result = self.pipeline(laya=FakeLaya(route_result=route), agent=agent).process("你好")
        self.assertEqual(self.store.stats()["memories"], before)          # 不新建
        updated = self.store.get_memory(mid)
        self.assertEqual(updated["action"]["name"], "wave")               # action 已更新
        self.assertEqual(updated["reply_text"], "我来学")                 # reply_text 同步
        self.assertEqual(result.memory_id, mid)

    def test_hit_with_same_action_no_rewrite(self):
        self.store.ensure_path(["greeting", "hello"], description="说你好")
        mid = self.store.create_memory("greeting/hello", "问好", reply_text="你好呀", action=wave_spec())
        route = RouteResult(hit=True, path="greeting/hello", memory=make_memory(mid=mid, action=wave_spec()),
                            confidence=0.9, need_agent=False, trace=[], reason="命中")
        result = self.pipeline(laya=FakeLaya(route_result=route)).process("你好")
        self.assertEqual(result.memory_id, mid)
        self.assertEqual(self.store.recent_hits()[0]["outcome"], "hit")   # 相同动作不标记
        self.assertEqual(self.store.get_memory(mid)["action"]["name"], "wave")

    def test_memorize_failure_does_not_raise(self):
        agent = FakeAgent(result=agent_action_result())
        with mock.patch.object(self.store, "create_memory", side_effect=ValueError("boom")):
            result = self.pipeline(
                laya=FakeLaya(route_result=miss_route()), agent=agent
            ).process("教我挥手")
        self.assertIn("action_memorize_failed", result.route_reason)
        self.assertIsNone(result.memory_id)
        self.assertEqual(result.reply_text, "我来学")  # 照常返回结果，不抛

    def test_force_agent_path_also_memorizes(self):
        agent = FakeAgent(result=agent_action_result())
        result = self.pipeline(
            laya=FakeLaya(route_result=miss_route()), agent=agent
        ).process("你好", force_agent=True)
        self.assertIsNotNone(result.memory_id)
        self.assertEqual(self.store.recent_hits()[0]["outcome"], "action_memorized")


# ---- 0027 (⑤)：撤销寒暄短路，MISS 一律走 agent ----

class TestMissAlwaysAgent(PipelineTestCase):
    def test_miss_greeting_goes_to_agent(self):
        reply = FakeReply()
        agent = FakeAgent()
        result = self.pipeline(
            laya=FakeLaya(route_result=miss_route()), reply=reply, agent=agent
        ).process("你好呀")
        self.assertEqual(len(agent.miss_calls), 1)
        self.assertEqual(reply.calls, [])
        self.assertTrue(result.used_agent)
        self.assertEqual(result.route_reason, "索引为空")  # 不再出现 miss_trivial_llm

    def test_miss_greeting_empty_index_goes_to_agent(self):
        # laya=None：真实客户端 + 空索引短路 MISS，也不再有 LLM 直答
        agent = FakeAgent()
        result = self.pipeline(laya=None, agent=agent).process("你好呀")
        self.assertEqual(len(agent.miss_calls), 1)
        self.assertTrue(result.used_agent)


# ---- 0033 (③)：Laya 前置分流（fail-safe，默认走 agent） ----

class TestPreRouteDivert(PipelineTestCase):
    def answer_only_miss(self, kind_p1: float = 0.9) -> RouteResult:
        return miss_route(kind="answer_only", kind_p1=kind_p1)

    def test_answer_only_goes_to_llm_not_agent(self):
        reply = FakeReply(text="今天晴天哦")
        agent = FakeAgent()
        # 0039：前置分流默认已关闭（实测不可用），本用例覆盖机制本身，故显式打开。
        result = self.pipeline(
            laya=FakeLaya(route_result=self.answer_only_miss()), reply=reply, agent=agent,
            config={"laya": {"use_preroute": True}},
        ).process("今天天气怎么样")
        self.assertEqual(agent.miss_calls, [])
        self.assertEqual(len(reply.calls), 1)
        self.assertIsNone(reply.calls[0]["memory"])
        self.assertEqual(result.route_reason, "preroute_answer_only")
        self.assertFalse(result.used_agent)

    def test_answer_only_low_prob_still_agent(self):
        agent = FakeAgent()
        result = self.pipeline(
            laya=FakeLaya(route_result=self.answer_only_miss(kind_p1=0.6)), reply=FakeReply(), agent=agent
        ).process("今天天气怎么样")
        self.assertEqual(len(agent.miss_calls), 1)  # 0.6 < 0.75 高门槛
        self.assertEqual(result.route_reason, "索引为空")

    def test_action_word_vetoes_preroute(self):
        # 关键回归：动作请求就算被 Laya 判成 answer_only 也必须走 agent（一票否决）
        reply = FakeReply()
        agent = FakeAgent()
        result = self.pipeline(
            laya=FakeLaya(route_result=self.answer_only_miss()), reply=reply, agent=agent
        ).process("帮我挥挥手")
        self.assertEqual(len(agent.miss_calls), 1)      # 走了 agent
        self.assertEqual(reply.calls, [])               # LLM 直答一次都没被调
        self.assertFalse(result.hit)
        self.assertTrue(result.used_agent)
        self.assertEqual(result.route_reason, "索引为空")

    def test_kind_action_goes_to_agent(self):
        agent = FakeAgent()
        result = self.pipeline(
            laya=FakeLaya(route_result=miss_route(kind="action", kind_p1=0.9)), reply=FakeReply(), agent=agent
        ).process("往前走")
        self.assertEqual(len(agent.miss_calls), 1)
        self.assertTrue(result.used_agent)

    def test_kind_remember_goes_to_agent(self):
        agent = FakeAgent()
        self.pipeline(
            laya=FakeLaya(route_result=miss_route(kind="remember", kind_p1=0.9)), reply=FakeReply(), agent=agent
        ).process("记住我喜欢吃苹果")
        self.assertEqual(len(agent.miss_calls), 1)

    def test_kind_other_goes_to_agent(self):
        agent = FakeAgent()
        self.pipeline(
            laya=FakeLaya(route_result=miss_route(kind="other", kind_p1=0.9)), reply=FakeReply(), agent=agent
        ).process("我们刚才聊到哪了")
        self.assertEqual(len(agent.miss_calls), 1)

    def test_use_preroute_false_always_agent(self):
        agent = FakeAgent()
        result = self.pipeline(
            laya=FakeLaya(route_result=self.answer_only_miss()), reply=FakeReply(), agent=agent,
            config={"laya": {"use_preroute": False}},
        ).process("今天天气怎么样")
        self.assertEqual(len(agent.miss_calls), 1)
        self.assertTrue(result.used_agent)

    def test_force_agent_beats_preroute(self):
        agent = FakeAgent()
        result = self.pipeline(
            laya=FakeLaya(route_result=self.answer_only_miss()), reply=FakeReply(), agent=agent
        ).process("今天天气怎么样", force_agent=True)
        self.assertEqual(len(agent.miss_calls), 1)
        self.assertTrue(result.used_agent)

    def test_laya_unavailable_still_agent_no_raise(self):
        agent = FakeAgent()
        result = self.pipeline(
            laya=FakeLaya(error=LayaError("refused")), reply=FakeReply(), agent=agent
        ).process("今天天气怎么样")
        self.assertEqual(len(agent.miss_calls), 1)
        self.assertEqual(result.route_reason, "laya_unavailable")


# ---- 0037：确定性记忆匹配优先（路由之前） ----

class TestExactMatchFirst(PipelineTestCase):
    def seed_forward_memory(self, *, action=None, expression=None) -> int:
        self.store.ensure_path("motion", description="移动指令")
        self.store.ensure_path("motion/forward", description="用户说 向前走 / 往前走 时选这个")
        return self.store.create_memory(
            "motion/forward", "向前走", reply_text="好，我往前走",
            keywords="向前走,往前走", action=action, expression=expression,
        )

    def test_exact_match_hit_skips_laya_and_agent(self):
        mid = self.seed_forward_memory()
        laya = FakeLaya(route_result=hit_route())
        agent = FakeAgent()
        result = self.pipeline(laya=laya, agent=agent).process("向前走")
        self.assertTrue(result.hit)
        self.assertFalse(result.used_agent)
        self.assertEqual(laya.calls, [])          # Laya 未被调用
        self.assertEqual(agent.miss_calls, [])    # agent 未被调用
        self.assertIn("确定性匹配", result.route_reason)
        self.assertEqual(result.memory_id, mid)
        self.assertEqual(result.package["memory_id"], mid)

    def test_exact_match_synonym_input_also_hits(self):
        self.seed_forward_memory()
        laya = FakeLaya(route_result=hit_route())
        result = self.pipeline(laya=laya).process("往前走")  # keyword 命中
        self.assertTrue(result.hit)
        self.assertEqual(laya.calls, [])
        self.assertIn("确定性匹配", result.route_reason)

    def test_unrelated_input_still_goes_to_laya(self):
        self.seed_forward_memory()
        laya = FakeLaya(route_result=miss_route())
        agent = FakeAgent()
        result = self.pipeline(laya=laya, agent=agent).process("讲个笑话")
        self.assertEqual(len(laya.calls), 1)      # 未命中 → 照常调 Laya
        self.assertEqual(len(agent.miss_calls), 1)
        self.assertFalse(result.hit)

    def test_exact_match_uses_memory_action_and_expression(self):
        spec = wave_spec()
        mid = self.seed_forward_memory(action=spec, expression=happy_spec())
        result = self.pipeline(laya=FakeLaya(route_result=hit_route())).process("向前走")
        self.assertEqual(result.action, spec)             # 用记忆里的动作
        self.assertEqual(result.expression, happy_spec())  # 与表情
        self.assertEqual(result.package["action"], spec)

    def test_exact_match_touches_hit_count_and_writes_log(self):
        mid = self.seed_forward_memory()
        self.pipeline(laya=FakeLaya(route_result=hit_route())).process("向前走")
        self.assertEqual(self.store.get_memory(mid)["hit_count"], 1)  # hit_count 自增
        row = self.store.recent_hits()[0]
        self.assertEqual(row["outcome"], "hit")
        self.assertIn("确定性匹配", row["detail"])

    def test_exact_match_disabled_goes_to_laya(self):
        mid = self.seed_forward_memory()
        laya = FakeLaya(route_result=miss_route())
        agent = FakeAgent()
        result = self.pipeline(
            laya=laya, agent=agent, config={"memory": {"exact_match_enabled": False}}
        ).process("向前走")
        self.assertEqual(len(laya.calls), 1)      # 开关关闭 → 走 Laya
        self.assertEqual(len(agent.miss_calls), 1)
        self.assertFalse(result.hit)

    def test_force_agent_skips_exact_match(self):
        self.seed_forward_memory()
        laya = FakeLaya(route_result=miss_route())
        agent = FakeAgent()
        result = self.pipeline(laya=laya, agent=agent).process("向前走", force_agent=True)
        self.assertEqual(len(laya.calls), 1)      # 强制语义优先
        self.assertEqual(len(agent.miss_calls), 1)
        self.assertTrue(result.used_agent)

    def test_exact_match_needs_agent_memory_not_shortcut(self):
        # need_agent 的记忆不走确定性捷径（与 HIT 路径的 agent 语义一致）
        self.seed_forward_memory()
        mid = self.store.create_memory("motion/forward", "特殊问好", keywords="特殊问好", need_agent=1)
        laya = FakeLaya(route_result=hit_route(memory=make_memory(mid=mid, need_agent=1)))
        agent = FakeAgent()
        result = self.pipeline(laya=laya, agent=agent).process("特殊问好")
        self.assertEqual(len(laya.calls), 1)      # 未被确定性匹配抢走
        self.assertTrue(result.used_agent)


# ---- 0039：三层召回的第 2/3 层（Laya 初筛召回 + LLM 精排） ----

class FakeSemanticLaya:
    """带 shortlist_memories 的 Laya 替身；route_text 记录调用次数。"""

    def __init__(self, shortlist=None, route_result=None) -> None:
        self._shortlist = list(shortlist or [])
        self.route_result = route_result
        self.shortlist_calls: list[dict] = []
        self.route_calls = 0

    def shortlist_memories(self, text, store, *, k=3, min_score=0.45):
        self.shortlist_calls.append({"text": text, "k": k, "min_score": min_score})
        return list(self._shortlist)

    def route_text(self, text, store, config=None):
        self.route_calls += 1
        return self.route_result


class TestSemanticRecall(PipelineTestCase):
    def semantic_memory(self) -> dict:
        # 0039 修复：原来用的是合成假记忆（id=42），库里并不存在，
        # 导致 get_memory(42) 返回 None。改为在库里建一条**真实**记忆并返回它。
        self.store.ensure_path(["motion"])
        mid = self.store.create_memory(
            "motion", "向前走", reply_text="好，我往前走", keywords="向前走,往前走",
        )
        return self.store.get_memory(mid)

    def test_high_score_hits_without_agent(self):
        memory = self.semantic_memory()
        laya = FakeSemanticLaya(
            shortlist=[{"memory": memory, "score": 0.9}],
            route_result=miss_route(),
        )
        agent = FakeAgent()
        # 0039：默认 semantic_hit_score=1.01（绝对分数不可信，强制走 LLM 精排），
        # 本用例专门覆盖「高分直接命中」这条捷径，所以显式把阈值调回 0.86。
        result = self.pipeline(
            laya=laya, agent=agent, config={"memory": {"semantic_hit_score": 0.86}},
        ).process("往前挪一点")
        self.assertTrue(result.hit)
        self.assertFalse(result.used_agent)
        self.assertEqual(agent.miss_calls, [])
        self.assertEqual(laya.route_calls, 0)  # 连 Laya 路由都没走
        self.assertEqual(result.route_reason, "语义召回直接命中")
        self.assertEqual(result.memory_id, memory["id"])  # 0039 修复：不再硬编码假 id 42

    def test_high_score_skips_llm_judge(self):
        laya = FakeSemanticLaya(
            shortlist=[{"memory": self.semantic_memory(), "score": 0.9}],
            route_result=miss_route(),
        )
        with mock.patch("pipeline.judge_same_intent") as fake_judge:
            self.pipeline(
                laya=laya, config={"memory": {"semantic_hit_score": 0.86}},
            ).process("往前挪一点")
        self.assertEqual(fake_judge.call_count, 0)  # top1 达标 → 不调 LLM 精排

    def test_low_score_llm_pick_hits(self):
        laya = FakeSemanticLaya(
            shortlist=[{"memory": self.semantic_memory(), "score": 0.6}],
            route_result=miss_route(),
        )
        agent = FakeAgent()
        with mock.patch("pipeline.judge_same_intent", return_value={"index": 0, "raw": "1"}):
            result = self.pipeline(laya=laya, agent=agent).process("往前挪一点")
        self.assertTrue(result.hit)
        self.assertEqual(result.route_reason, "LLM 精排命中")
        self.assertFalse(result.used_agent)
        self.assertEqual(agent.miss_calls, [])

    def test_llm_none_falls_through_to_agent(self):
        laya = FakeSemanticLaya(
            shortlist=[{"memory": self.semantic_memory(), "score": 0.6}],
            route_result=miss_route(),
        )
        agent = FakeAgent()
        with mock.patch("pipeline.judge_same_intent", return_value={"index": None, "raw": "none"}):
            result = self.pipeline(laya=laya, agent=agent).process("往前挪一点")
        self.assertFalse(result.hit)
        self.assertEqual(len(agent.miss_calls), 1)   # 照旧走 agent
        self.assertEqual(laya.route_calls, 1)        # Laya 路由也照常

    def test_semantic_disabled_skips_both_layers(self):
        laya = FakeSemanticLaya(
            shortlist=[{"memory": self.semantic_memory(), "score": 0.9}],
            route_result=miss_route(),
        )
        agent = FakeAgent()
        result = self.pipeline(
            laya=laya, agent=agent, config={"memory": {"semantic_recall_enabled": False}}
        ).process("往前挪一点")
        self.assertEqual(laya.shortlist_calls, [])   # 两层都不走
        self.assertEqual(len(agent.miss_calls), 1)
        self.assertFalse(result.hit)

    def test_force_agent_skips_semantic_layers(self):
        laya = FakeSemanticLaya(
            shortlist=[{"memory": self.semantic_memory(), "score": 0.9}],
            route_result=miss_route(),
        )
        agent = FakeAgent()
        result = self.pipeline(laya=laya, agent=agent).process("往前挪一点", force_agent=True)
        self.assertEqual(laya.shortlist_calls, [])
        self.assertEqual(len(agent.miss_calls), 1)
        self.assertTrue(result.used_agent)

    def test_semantic_hit_touches_count_and_writes_log(self):
        memory = self.semantic_memory()
        laya = FakeSemanticLaya(
            shortlist=[{"memory": memory, "score": 0.9}],
            route_result=miss_route(),
        )
        self.pipeline(
            laya=laya, config={"memory": {"semantic_hit_score": 0.86}},
        ).process("往前挪一点")
        self.assertEqual(self.store.get_memory(memory["id"])["hit_count"], 1)  # hit_count 自增
        row = self.store.recent_hits()[0]
        self.assertEqual(row["outcome"], "hit")
        self.assertIn("语义召回直接命中", row["detail"])


# ---- 0040：回复优先——MISS 先秒回，agent 后台补动作进待处理队列 ----

class ContextAgent(FakeAgent):
    """支持 context 形参的假 agent（对齐 0040 的 context 契约）。"""

    def handle_miss(self, user_text, *, history=None, context=None):
        self.miss_calls.append({"user_text": user_text, "history": history, "context": context})
        return self.result


class GatedAgent(FakeAgent):
    """阻塞在 gate 上：用于断言 process() 返回时后台 agent 还没被调/没跑完。"""

    def __init__(self, result=_DEFAULT, gate: threading.Event | None = None) -> None:
        super().__init__(result=result)
        self.gate = gate if gate is not None else threading.Event()

    def handle_miss(self, user_text, *, history=None, context=None):
        self.gate.wait(timeout=10)
        self.miss_calls.append({"user_text": user_text, "history": history, "context": context})
        return self.result


class ExplodingAgent(FakeAgent):
    """后台 handle_miss 必抛：验证主链路不受后台异常影响。"""

    def handle_miss(self, user_text, *, history=None, context=None):
        self.miss_calls.append({"user_text": user_text})
        raise RuntimeError("后台炸了")


def wait_for(predicate, timeout: float = 5.0):
    """轮询等待后台线程产出；超时返回最后一次判定值。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.02)
    return predicate()


class TestReplyFirst(PipelineTestCase):
    def reply_first_pipeline(self, *, agent=None, reply=None, config=None, laya=None):
        base = {"pipeline": {"reply_first": True}}
        if config:
            for section, values in config.items():
                base.setdefault(section, {}).update(values)
        return self.pipeline(
            laya=laya if laya is not None else FakeLaya(route_result=miss_route()),
            reply=reply if reply is not None else FakeReply(text="先聊着"),
            agent=agent if agent is not None else ContextAgent(result={**AGENT_RESULT, "action": wave_spec()}),
            config=base,
        )

    def test_reply_first_miss_returns_stage_one_immediately(self):
        result = self.reply_first_pipeline().process("讲个笑话")
        self.assertFalse(result.hit)
        self.assertEqual(result.reply_text, "先聊着")
        self.assertIsNone(result.action)              # 阶段 1 不带动作
        self.assertIsNone(result.memory_id)
        self.assertFalse(result.used_agent)           # 本次请求没用 agent
        self.assertEqual(result.route_reason, "miss_reply_first")
        self.assertEqual(result.package["stage"], "reply")
        self.assertTrue(result.package["action_pending"])
        self.assertIsNone(result.package["action"])
        self.assertEqual(result.package["text"], "先聊着")

    def test_reply_first_agent_not_called_before_return(self):
        gate = threading.Event()
        agent = GatedAgent(result={**AGENT_RESULT, "action": wave_spec()}, gate=gate)
        pipeline = self.reply_first_pipeline(agent=agent)
        result = pipeline.process("讲个笑话")
        # 同步路径不调用 agent：返回时假 agent 仍阻塞在 gate 上，一次都没被调
        self.assertEqual(agent.miss_calls, [])
        self.assertEqual(pipeline.take_pending_actions(), [])
        gate.set()  # 放行后台任务
        self.assertTrue(wait_for(lambda: pipeline.pending_action_count() > 0),
                        "后台完成后动作应入队")
        self.assertEqual(len(agent.miss_calls), 1)
        items = pipeline.take_pending_actions()
        self.assertEqual(items[0]["memory_id"], 7)

    def test_reply_first_pending_action_taken_once(self):
        pipeline = self.reply_first_pipeline(
            config={"pipeline": {"action_wait_ms": 5000}}  # 测试注入：join 后台线程
        )
        result = pipeline.process("讲个笑话")
        items = pipeline.take_pending_actions()
        self.assertEqual(len(items), 1)
        item = items[0]
        self.assertEqual(item["text"], "讲个笑话")          # 原输入
        self.assertEqual(item["reply_text"], "先聊着")      # 已播报的回复
        self.assertEqual(item["action"]["name"], "wave")
        self.assertEqual(item["memory_id"], 7)
        self.assertEqual(item["stage"], "action")
        self.assertIsInstance(item["ts"], str)
        self.assertEqual(pipeline.take_pending_actions(), [])  # 取走后为空

    def test_reply_first_pending_item_carries_expression(self):
        agent = ContextAgent(result={**AGENT_RESULT, "action": wave_spec(),
                                     "expression": happy_spec()})
        pipeline = self.reply_first_pipeline(
            agent=agent, config={"pipeline": {"action_wait_ms": 5000}}
        )
        pipeline.process("讲个笑话")
        item = pipeline.take_pending_actions()[0]
        self.assertEqual(item["expression"], happy_spec())
        self.assertEqual(item["action"]["name"], "wave")

    def test_reply_first_background_exception_does_not_break_main_path(self):
        agent = ExplodingAgent()
        pipeline = self.reply_first_pipeline(
            agent=agent, config={"pipeline": {"action_wait_ms": 5000}}
        )
        result = pipeline.process("讲个笑话")  # 不抛：后台异常被吞
        self.assertEqual(result.route_reason, "miss_reply_first")
        self.assertEqual(pipeline.take_pending_actions(), [])
        # 状态没写坏：后续请求照常处理
        again = pipeline.process("再问一句")
        self.assertEqual(again.route_reason, "miss_reply_first")
        # 0039d 修复：stats() 没有 "processed" 这个键（测试自己写错了）。
        # 本用例的意图是"状态没写坏、两次请求都正常落库"，故按会话轮次断言。
        self.assertGreaterEqual(self.store.stats()["conversations"], 2)

    def test_reply_first_queue_limit_drops_oldest(self):
        pipeline = self.reply_first_pipeline(
            config={"pipeline": {"action_wait_ms": 5000}}
        )
        for i in range(34):  # 上限 32，34 条 → 丢最旧 2 条
            pipeline.process(f"第{i}句")
        items = pipeline.take_pending_actions()
        self.assertEqual(len(items), 32)
        self.assertEqual(items[0]["text"], "第2句")
        self.assertEqual(items[-1]["text"], "第33句")

    def test_reply_first_disabled_keeps_old_sync_behavior(self):
        reply = FakeReply(text="先聊着")
        agent = ContextAgent(result=agent_action_result())
        result = self.reply_first_pipeline(
            reply=reply, agent=agent, config={"pipeline": {"reply_first": False}}
        ).process("教我挥手")
        # 与 0040 之前完全一致：同步走 agent、动作随包返回
        self.assertTrue(result.used_agent)
        self.assertEqual(len(agent.miss_calls), 1)
        self.assertEqual(reply.calls, [])
        self.assertEqual(result.action, wave_spec())
        self.assertIsNotNone(result.memory_id)
        self.assertEqual(result.package["stage"], "reply")
        self.assertFalse(result.package["action_pending"])
        self.assertNotEqual(result.route_reason, "miss_reply_first")

    def test_reply_first_hit_path_unaffected(self):
        agent = ContextAgent()
        result = self.reply_first_pipeline(
            agent=agent, laya=FakeLaya(route_result=hit_route())
        ).process("你好")
        self.assertTrue(result.hit)
        self.assertFalse(result.used_agent)
        self.assertEqual(result.memory_id, 42)
        self.assertFalse(result.package["action_pending"])
        self.assertEqual(agent.miss_calls, [])  # HIT 从不调 agent

    def test_reply_first_force_agent_still_replies_first(self):
        agent = ContextAgent(result={**AGENT_RESULT, "action": wave_spec()})
        result = self.reply_first_pipeline(agent=agent).process("讲个笑话", force_agent=True)
        self.assertTrue(result.need_agent)
        self.assertFalse(result.used_agent)           # 仍然先回话
        self.assertEqual(result.route_reason, "miss_reply_first")
        self.assertIsNone(result.action)
        self.assertEqual(result.package["stage"], "reply")
        self.assertTrue(result.package["action_pending"])

    def test_reply_first_force_agent_disabled_goes_sync(self):
        agent = ContextAgent(result=agent_action_result())
        result = self.reply_first_pipeline(
            agent=agent, config={"pipeline": {"reply_first": False}}
        ).process("讲个笑话", force_agent=True)
        self.assertTrue(result.used_agent)            # 旧行为：同步 agent
        self.assertEqual(len(agent.miss_calls), 1)

    def test_reply_first_agent_context_carries_spoken_reply(self):
        agent = ContextAgent(result={**AGENT_RESULT, "action": wave_spec()})
        pipeline = self.reply_first_pipeline(
            agent=agent, config={"pipeline": {"action_wait_ms": 5000}}
        )
        pipeline.process("讲个笑话")
        call = agent.miss_calls[0]
        self.assertEqual(call["context"],
                         {"spoken_reply": "先聊着", "reply_first": True})
        self.assertEqual(call["user_text"], "讲个笑话")


# ---- 0042a：滚动对话摘要注入 reply ------------------------------------------

class TestContextSummaryPassing(PipelineTestCase):
    def test_reply_receives_summary_from_store(self):
        # HIT 分支：reply 收到的 context_summary 等于库里摘要
        self.store.set_context_summary("用户喜欢蓝色，养了只猫", covered_until=3)
        reply = FakeReply()
        result = self.pipeline(laya=FakeLaya(route_result=hit_route()), reply=reply).process("你好")
        self.assertTrue(result.hit)
        self.assertEqual(len(reply.calls), 1)
        self.assertEqual(reply.calls[0]["context_summary"], "用户喜欢蓝色，养了只猫")

    def test_reply_first_gets_empty_summary_when_store_empty(self):
        # 库里无摘要 → 传空串（reply_first 秒回路径同样带上）
        reply = FakeReply(text="先聊着")
        result = self.pipeline(
            laya=FakeLaya(route_result=miss_route()),
            reply=reply,
            config={"pipeline": {"reply_first": True, "action_wait_ms": 5000}},
        ).process("讲个笑话")
        self.assertEqual(result.route_reason, "miss_reply_first")
        self.assertEqual(len(reply.calls), 1)
        self.assertEqual(reply.calls[0]["context_summary"], "")


# ---- 0043：人格文本注入 + idle 自我进化 ---------------------------------------

class FakePersonaLLM:
    """0043：人格进化 LLM 替身（duck-typed 流式客户端），记录收到的 prompt。"""

    def __init__(self, chunks: list | None = None, error: Exception | None = None) -> None:
        self.chunks = list(chunks or [])
        self.error = error
        self.prompts: list[str] = []

    async def stream_chat(self, prompt: str):
        self.prompts.append(prompt)
        if self.error is not None:
            raise self.error
        for chunk in self.chunks:
            yield chunk


class TestPersona(PipelineTestCase):
    def backdate_last_turn(self, seconds_ago: float) -> None:
        """把最后一条 conversation 的 ts 回拨到 now - seconds_ago（确定性控制
        「30 分钟没对话」闸门；append_turn 本身只会写真实当前时间）。"""
        ts = datetime.fromtimestamp(time.time() - seconds_ago).isoformat(timespec="seconds")
        conn = sqlite3.connect(self.store.db_path)
        try:
            conn.execute(
                "UPDATE conversation SET ts = ? WHERE id = (SELECT MAX(id) FROM conversation)",
                (ts,),
            )
            conn.commit()
        finally:
            conn.close()

    def test_reply_receives_persona(self):
        # HIT 分支：reply 收到的人格拉 == 库里种子文本
        reply = FakeReply()
        self.pipeline(laya=FakeLaya(route_result=hit_route()), reply=reply).process("你好")
        self.assertEqual(len(reply.calls), 1)
        self.assertEqual(reply.calls[0]["persona"], DEFAULT_PERSONA)

    def test_persona_evolution_skipped_below_turn_threshold(self):
        # 0055：触发条件是"累计满 evolve_every_turns 轮"（默认 200）。
        # 这里只有 1 轮对话 → 不足阈值，不进化（LLM 一次都不调）。
        # 注意：**不再**用"只过了 29 分钟"来表达跳过——时间已不是闸门。
        self.store.append_turn("user", "刚聊过")
        llm = FakePersonaLLM(chunks=["新人格"])
        self.pipeline(agent=FakeAgent(), persona_llm=llm).maybe_run_idle(now=time.time())
        self.assertEqual(llm.prompts, [])
        self.assertEqual(self.store.get_persona()["text"], DEFAULT_PERSONA)
        self.assertEqual(self.store.get_persona()["revision"], 0)

    def test_persona_evolution_runs_after_enough_turns(self):
        # 0055：触发条件已从「30 分钟无对话」改为「累计满 N 轮对话」。
        # 这里把阈值降到 1 轮来验证进化链路本身，且 organize 照常（互不阻塞）
        self.store.ensure_path("greeting")
        self.store.create_memory("greeting", "问好", keywords="你好", reply_text="你好呀")
        self.store.append_turn("user", "很久以前聊过")
        self.backdate_last_turn(seconds_ago=31 * 60)
        llm = FakePersonaLLM(chunks=["改进后的人格"])
        agent = FakeAgent()
        self.pipeline(agent=agent, persona_llm=llm, config={"persona": {"evolve_every_turns": 1}}).maybe_run_idle(now=time.time())
        self.assertEqual(len(llm.prompts), 1)
        self.assertEqual(len(agent.organize_calls), 1)
        # prompt 里必须带现有人格、记忆摘要和防漂移硬约束
        prompt = llm.prompts[0]
        self.assertIn(DEFAULT_PERSONA, prompt)
        self.assertIn("问好", prompt)
        self.assertIn("上次回复：你好呀", prompt)
        self.assertIn("不得改动身份与外形能力", prompt)
        self.assertIn("不得声称拥有人类身体", prompt)

    def test_persona_evolution_updates_text_and_revision(self):
        self.store.append_turn("user", "很久以前聊过")
        self.backdate_last_turn(seconds_ago=31 * 60)
        llm = FakePersonaLLM(chunks=["改进后的人格"])
        self.pipeline(agent=FakeAgent(), persona_llm=llm, config={"persona": {"evolve_every_turns": 1}}).maybe_run_idle(now=time.time())
        data = self.store.get_persona()
        self.assertEqual(data["text"], "改进后的人格")
        self.assertEqual(data["revision"], 1)

    def test_persona_evolution_daily_cap_rejects_fourth_run(self):
        # 今天已改进 3 次 → 第 4 次被拒（连 LLM 都不调），文本与版本号都不变
        self.store.append_turn("user", "很久以前聊过")
        self.backdate_last_turn(seconds_ago=31 * 60)
        self.store.set_persona("v1")
        self.store.set_persona("v2")
        self.store.set_persona("v3")
        llm = FakePersonaLLM(chunks=["第 4 版"])
        self.pipeline(agent=FakeAgent(), persona_llm=llm, config={"persona": {"evolve_every_turns": 1}}).maybe_run_idle(now=time.time())
        self.assertEqual(llm.prompts, [])
        self.assertEqual(self.store.get_persona()["text"], "v3")
        self.assertEqual(self.store.get_persona()["revision"], 3)

    def test_persona_evolution_llm_failure_keeps_persona_and_main_path(self):
        # LLM 抛异常 → 人格保持原样、organize 结果照常返回、主链路继续可用
        self.store.append_turn("user", "很久以前聊过")
        self.backdate_last_turn(seconds_ago=31 * 60)
        llm = FakePersonaLLM(error=RuntimeError("进化 LLM 炸了"))
        agent = FakeAgent()
        pipeline = self.pipeline(agent=agent, persona_llm=llm)
        result = pipeline.maybe_run_idle(now=time.time())  # 不抛
        self.assertIsNotNone(result)  # organize 的结果原样返回
        self.assertEqual(len(agent.organize_calls), 1)
        self.assertEqual(self.store.get_persona()["text"], DEFAULT_PERSONA)
        self.assertEqual(self.store.get_persona()["revision"], 0)
        # 主链路照常：后续请求仍然正常出包
        again = pipeline.process("你好")
        self.assertEqual(again.package["type"], "reply.package")

    def test_persona_evolution_output_too_long_discarded(self):
        # 输出超过 persona.max_chars（默认 400）→ 丢弃，保留原文本不写库
        self.store.append_turn("user", "很久以前聊过")
        self.backdate_last_turn(seconds_ago=31 * 60)
        llm = FakePersonaLLM(chunks=["超" * 401])
        self.pipeline(agent=FakeAgent(), persona_llm=llm, config={"persona": {"evolve_every_turns": 1}}).maybe_run_idle(now=time.time())
        self.assertEqual(self.store.get_persona()["text"], DEFAULT_PERSONA)
        self.assertEqual(self.store.get_persona()["revision"], 0)


# ---- 0042b：idle 上下文压缩 ---------------------------------------------------

class CompressReply(FakeReply):
    """0042b：带 summarize_context 的 FakeReply（记录调用，返回预置摘要或抛错）。"""

    def __init__(self, text: str = "好的呀", summary: str = "合并后的摘要",
                 error: Exception | None = None) -> None:
        super().__init__(text=text)
        self.summary = summary
        self.error = error
        self.summarize_calls: list[dict] = []

    def summarize_context(self, previous_summary, turns, *, max_chars=300):
        self.summarize_calls.append(
            {"previous_summary": previous_summary, "turns": list(turns), "max_chars": max_chars}
        )
        if self.error is not None:
            raise self.error
        return self.summary


class TestIdleContextCompress(PipelineTestCase):
    def seed_turns(self, count: int) -> None:
        for i in range(1, count + 1):
            self.store.append_turn("user" if i % 2 else "assistant", f"第{i}句")

    def backdate_all_turns(self, seconds_ago: float) -> None:
        """把全部 conversation 的 ts 回拨到 now - seconds_ago（append_turn 只写真实
        当前时间；人格进化的「30 分钟没对话」闸门看最新一条，必须整体回拨）。"""
        ts = datetime.fromtimestamp(time.time() - seconds_ago).isoformat(timespec="seconds")
        conn = sqlite3.connect(self.store.db_path)
        try:
            conn.execute("UPDATE conversation SET ts = ?", (ts,))
            conn.commit()
        finally:
            conn.close()

    def test_below_min_turns_skips_llm_and_keeps_summary(self):
        # 未覆盖轮次 9 条（17 - keep_recent 8 < 10）→ 不调 summarize_context，摘要/covered_until 不动
        self.seed_turns(17)
        reply = CompressReply()
        result = self.pipeline(reply=reply).maybe_run_idle(now=time.time())
        self.assertEqual(reply.summarize_calls, [])
        data = self.store.get_context_summary()
        self.assertEqual(data["summary"], "")
        self.assertEqual(data["covered_until"], 0)
        self.assertEqual(result["context_compressed"], False)
        self.assertEqual(result["summary_revision_turns"], 0)

    def test_compress_writes_summary_and_advances_covered_until(self):
        # 未覆盖 10 条（18 - 8）→ 达到默认 min_turns：调用一次，摘要写入且 covered_until 前进
        self.seed_turns(18)
        reply = CompressReply(summary="用户聊了 18 句话")
        result = self.pipeline(reply=reply).maybe_run_idle(now=time.time())
        self.assertEqual(len(reply.summarize_calls), 1)
        self.assertEqual(len(reply.summarize_calls[0]["turns"]), 10)
        self.assertEqual(reply.summarize_calls[0]["previous_summary"], "")
        self.assertEqual(reply.summarize_calls[0]["max_chars"], 300)  # 默认配置
        data = self.store.get_context_summary()
        self.assertEqual(data["summary"], "用户聊了 18 句话")
        self.assertEqual(data["covered_until"], 10)  # 被纳入的最大轮次 id（1..10）
        self.assertEqual(result["context_compressed"], True)
        self.assertEqual(result["summary_revision_turns"], 10)

    def test_second_tick_does_not_recompress_same_batch(self):
        # covered_until 前进后 turns_before 变空 → 同一批轮次不会被重复压缩
        self.seed_turns(18)
        reply = CompressReply(summary="合并后的摘要")
        pipeline = self.pipeline(reply=reply)
        pipeline.maybe_run_idle(now=time.time())
        self.assertEqual(len(reply.summarize_calls), 1)
        second = pipeline.maybe_run_idle(now=time.time() + 700)  # 下一个 idle 周期
        self.assertEqual(len(reply.summarize_calls), 1)
        self.assertEqual(second["context_compressed"], False)
        self.assertEqual(self.store.get_context_summary()["covered_until"], 10)

    def test_empty_summary_keeps_old_and_covered_until_unchanged(self):
        # LLM 返回空白 → 摘要不变、covered_until 不动
        self.store.set_context_summary("旧摘要", covered_until=0)
        self.seed_turns(18)
        reply = CompressReply(summary="   ")
        result = self.pipeline(reply=reply).maybe_run_idle(now=time.time())
        self.assertEqual(len(reply.summarize_calls), 1)
        data = self.store.get_context_summary()
        self.assertEqual(data["summary"], "旧摘要")
        self.assertEqual(data["covered_until"], 0)
        self.assertEqual(result["context_compressed"], False)

    def test_disabled_config_skips_compression(self):
        self.seed_turns(18)
        reply = CompressReply()
        result = self.pipeline(
            reply=reply, config={"memory": {"context_summary_enabled": False}}
        ).maybe_run_idle(now=time.time())
        self.assertEqual(reply.summarize_calls, [])
        self.assertEqual(result["context_compressed"], False)
        self.assertEqual(self.store.get_context_summary()["summary"], "")

    def test_compress_failure_does_not_block_organize_or_persona(self):
        # 压缩抛异常 → 被吞掉；organize 与人格进化仍被触发，主链路照常可用
        self.seed_turns(18)
        self.backdate_all_turns(seconds_ago=31 * 60)
        reply = CompressReply(error=RuntimeError("摘要 LLM 炸了"))
        agent = FakeAgent()
        persona_llm = FakePersonaLLM(chunks=["改进后的人格"])
        pipeline = self.pipeline(agent=agent, reply=reply, persona_llm=persona_llm, config={"persona": {"evolve_every_turns": 1}})
        result = pipeline.maybe_run_idle(now=time.time())  # 不抛
        self.assertEqual(result["context_compressed"], False)
        self.assertEqual(self.store.get_context_summary()["covered_until"], 0)
        self.assertEqual(len(agent.organize_calls), 1)
        self.assertEqual(len(persona_llm.prompts), 1)
        again = pipeline.process("你好")
        self.assertEqual(again.package["type"], "reply.package")


if __name__ == "__main__":
    unittest.main()


# ---- 0052：idle 隐式事实提取 -------------------------------------------------

class ScanAgent(FakeAgent):
    """0052：带 extract_implicit_facts 的假 agent（记录调用，返回预置结果或抛错）。"""

    def __init__(self, extract_result: dict | None = None,
                 extract_error: Exception | None = None) -> None:
        super().__init__()
        self.extract_result = extract_result if extract_result is not None else {
            "created": 2, "summary": "记了 2 条", "steps": 4,
        }
        self.extract_error = extract_error
        self.extract_calls: list[list[dict]] = []

    def extract_implicit_facts(self, turns):
        self.extract_calls.append([dict(turn) for turn in turns])
        if self.extract_error is not None:
            raise self.extract_error
        return dict(self.extract_result)


class TestImplicitFactScan(PipelineTestCase):
    def seed_turns(self, count: int) -> None:
        for i in range(1, count + 1):
            self.store.append_turn("user" if i % 2 else "assistant", f"第{i}句")

    def backdate_all_turns(self, seconds_ago: float) -> None:
        ts = datetime.fromtimestamp(time.time() - seconds_ago).isoformat(timespec="seconds")
        conn = sqlite3.connect(self.store.db_path)
        try:
            conn.execute("UPDATE conversation SET ts = ?", (ts,))
            conn.commit()
        finally:
            conn.close()

    def test_below_min_turns_skips_scan_and_keeps_watermark(self):
        # 5 条 < 默认 min_turns=6 → 不调 agent、水位线不动
        self.seed_turns(5)
        agent = ScanAgent()
        result = self.pipeline(agent=agent).maybe_run_idle(now=time.time())
        self.assertEqual(agent.extract_calls, [])
        self.assertEqual(self.store.get_fact_scan()["scanned_until"], 0)
        self.assertEqual(result["implicit_facts_created"], 0)

    def test_scan_runs_once_and_advances_watermark_to_last_turn_id(self):
        self.seed_turns(6)
        agent = ScanAgent()
        result = self.pipeline(agent=agent).maybe_run_idle(now=time.time())
        self.assertEqual(len(agent.extract_calls), 1)
        self.assertEqual(len(agent.extract_calls[0]), 6)        # 全部候选都进了扫描
        self.assertEqual(agent.extract_calls[0][0]["content"], "第1句")
        self.assertEqual(self.store.get_fact_scan()["scanned_until"], 6)  # 推进到最后一条 id
        self.assertEqual(result["implicit_facts_created"], 2)

    def test_second_tick_does_not_rescan_same_batch(self):
        self.seed_turns(6)
        agent = ScanAgent()
        pipeline = self.pipeline(agent=agent)
        pipeline.maybe_run_idle(now=time.time())
        second = pipeline.maybe_run_idle(now=time.time() + 700)  # 下个 idle 周期
        self.assertEqual(len(agent.extract_calls), 1)            # 候选为空 → 不重扫
        self.assertEqual(second["implicit_facts_created"], 0)

    def test_agent_error_keeps_watermark_and_retries_next_tick(self):
        self.seed_turns(6)
        agent = ScanAgent(extract_result={"created": 0, "error": "AgentLLMError: api down"})
        pipeline = self.pipeline(agent=agent)
        pipeline.maybe_run_idle(now=time.time())
        self.assertEqual(len(agent.extract_calls), 1)
        self.assertEqual(self.store.get_fact_scan()["scanned_until"], 0)  # 水位线不动
        pipeline.maybe_run_idle(now=time.time() + 700)
        self.assertEqual(len(agent.extract_calls), 2)            # 下个周期重试同一批
        self.assertEqual(agent.extract_calls[1][0]["content"], "第1句")

    def test_scan_failure_does_not_block_organize_persona_or_compress(self):
        self.seed_turns(18)
        self.backdate_all_turns(seconds_ago=31 * 60)
        agent = ScanAgent(extract_error=RuntimeError("隐式提取炸了"))
        reply = CompressReply(summary="合并后的摘要")
        persona_llm = FakePersonaLLM(chunks=["改进后的人格"])
        pipeline = self.pipeline(agent=agent, reply=reply, persona_llm=persona_llm, config={"persona": {"evolve_every_turns": 1}})
        result = pipeline.maybe_run_idle(now=time.time())  # 不抛
        self.assertEqual(result["implicit_facts_created"], 0)
        self.assertEqual(len(agent.organize_calls), 1)           # organize 照常
        self.assertEqual(len(persona_llm.prompts), 1)            # 人格进化照常
        self.assertEqual(len(reply.summarize_calls), 1)          # 上下文压缩照常
        self.assertEqual(result["context_compressed"], True)
        again = pipeline.process("你好")                          # 主链路照常
        self.assertEqual(again.package["type"], "reply.package")

    def test_disabled_config_skips_scan(self):
        self.seed_turns(6)
        agent = ScanAgent()
        result = self.pipeline(
            agent=agent, config={"agent": {"implicit_fact_scan": False}}
        ).maybe_run_idle(now=time.time())
        self.assertEqual(agent.extract_calls, [])
        self.assertEqual(self.store.get_fact_scan()["scanned_until"], 0)
        self.assertEqual(result["implicit_facts_created"], 0)


class TestPersonaTurnTrigger(PipelineTestCase):
    """0055：人格进化触发条件已从「30 分钟无对话」改为「累计满 N 轮对话」
    （persona.evolve_every_turns，默认 200）。本类专门锁住这个语义。"""

    def test_reaches_threshold_triggers_evolution(self):
        for i in range(3):
            self.store.append_turn("user", "第%d轮" % i)
        llm = FakePersonaLLM(chunks=["改进后的人格"])
        self.pipeline(agent=FakeAgent(), persona_llm=llm,
                      config={"persona": {"evolve_every_turns": 3}}).maybe_run_idle(now=time.time())
        self.assertEqual(len(llm.prompts), 1)
        self.assertEqual(self.store.get_persona()["text"], "改进后的人格")

    def test_one_short_of_threshold_does_not_trigger(self):
        for i in range(2):
            self.store.append_turn("user", "第%d轮" % i)
        llm = FakePersonaLLM(chunks=["改进后的人格"])
        self.pipeline(agent=FakeAgent(), persona_llm=llm,
                      config={"persona": {"evolve_every_turns": 3}}).maybe_run_idle(now=time.time())
        self.assertEqual(llm.prompts, [])
        self.assertEqual(self.store.get_persona()["revision"], 0)

    def test_turns_since_last_revision_counts_from_last_run(self):
        for i in range(5):
            self.store.append_turn("user", "第%d轮" % i)
        self.assertEqual(self.store.turns_since_last_persona_revision(), 5)
        self.store.set_persona("v1")          # 记一次修订
        self.store.append_turn("user", "修订后的一轮")
        self.assertEqual(self.store.turns_since_last_persona_revision(), 1)
