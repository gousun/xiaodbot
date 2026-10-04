"""Tests for pipeline (route -> reply/agent -> device package + hit_log).

No network / no real Laya / no real LLM: laya, reply and agent are fakes; the
store is a real MemoryStore in a TemporaryDirectory; the clock is injectable.
"""

from __future__ import annotations

import os
import tempfile
import unittest

from action_model import validate_action
from agent_brain import normalize_idle_interval
from laya_client import LayaError, RouteResult
from pipeline import ProcessingPipeline, is_trivial_input
from protocol import ALL_TYPES, TYPE_REPLY_PACKAGE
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
        "satisfaction": None,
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


def miss_route(need_agent: bool = False, trace: list | None = None, trivial: bool = False) -> RouteResult:
    return RouteResult(
        hit=False,
        path=None,
        memory=None,
        confidence=0.2,
        need_agent=need_agent,
        trace=trace or [],
        reason="索引为空",
        trivial=trivial,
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

    def generate_with_fallback(self, user_text, memory=None, *, history=None):
        self.calls.append({"user_text": user_text, "memory": memory, "history": history})
        return (self.text, self.fell_back)


_DEFAULT = object()


class FakeAgent:
    def __init__(self, result=_DEFAULT) -> None:
        # result=None 显式表示"agent 返回 None"（测缺字段容错）；不传用默认结果。
        self.result = dict(AGENT_RESULT) if result is _DEFAULT else result
        self.miss_calls: list[dict] = []
        self.regenerate_calls: list[dict] = []
        self.organize_calls: list[dict] = []

    def handle_miss(self, user_text, *, history=None):
        self.miss_calls.append({"user_text": user_text, "history": history})
        return self.result

    def regenerate(self, user_text, previous_action, feedback="", *, history=None):
        self.regenerate_calls.append(
            {"user_text": user_text, "previous_action": previous_action, "feedback": feedback}
        )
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

    def pipeline(self, *, laya=None, reply=None, agent=None, config=None, clock=None) -> ProcessingPipeline:
        return ProcessingPipeline(
            self.store,
            laya=laya if laya is not None else FakeLaya(route_result=miss_route()),
            reply=reply if reply is not None else FakeReply(),
            agent=agent if agent is not None else FakeAgent(),
            config=config if config is not None else {},
            clock=clock,
        )


class TestProcessPaths(PipelineTestCase):
    def test_hit_uses_reply_with_the_hit_memory(self):
        memory = make_memory()
        route = RouteResult(hit=True, path="greeting/hello", memory=memory, confidence=0.9,
                            need_agent=False, trace=[], reason="命中")
        reply = FakeReply(text="你好呀，我是小 S")
        agent = FakeAgent()
        result = self.pipeline(laya=FakeLaya(route_result=route), reply=reply, agent=agent).process("你好")
        self.assertTrue(result.hit)
        self.assertEqual(result.route_path, "greeting/hello")
        self.assertEqual(result.memory_id, 42)
        self.assertEqual(result.reply_text, "你好呀，我是小 S")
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


class TestSatisfactionAndIdle(PipelineTestCase):
    def seed_memory(self, action: dict | None = None) -> int:
        self.store.create_index("greeting", "greeting", "问候类")  # 父节点必须先建，否则 create_index 正确地抛 ValueError
        self.store.create_index("greeting/hello", "hello", "说你好")
        return self.store.create_memory("greeting/hello", "问好", reply_text="你好呀", action=action)

    def test_record_satisfaction_ok_does_not_regenerate(self):
        agent = FakeAgent()
        mid = self.seed_memory()
        result = self.pipeline(agent=agent).record_satisfaction(mid, True)
        self.assertEqual(result, {"ok": True, "regenerated": False, "memory_id": mid})
        self.assertEqual(agent.regenerate_calls, [])
        self.assertEqual(self.store.get_memory(mid)["satisfaction"], 1)

    def test_record_satisfaction_bad_regenerates_and_saves_action(self):
        agent = FakeAgent(result={"reply_text": "换一个", "action": wave_spec(), "memory_id": None,
                                  "index_path": None, "summary": "重生成"})
        mid = self.seed_memory()
        result = self.pipeline(agent=agent).record_satisfaction(mid, False, feedback="太僵硬", user_text="挥手")
        self.assertTrue(result["regenerated"])
        self.assertEqual(result["action"], wave_spec())
        self.assertEqual(self.store.get_memory(mid)["action"], wave_spec())
        self.assertEqual(agent.regenerate_calls[0]["feedback"], "太僵硬")

    def test_record_satisfaction_unknown_memory_returns_error(self):
        agent = FakeAgent()
        result = self.pipeline(agent=agent).record_satisfaction(999, True)
        self.assertIn("error", result)
        self.assertIn("error", self.pipeline(agent=agent).record_satisfaction("abc", True))
        self.assertEqual(agent.regenerate_calls, [])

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


# ---- 0019 (R3)：MISS + trivial → 直接 LLM 直答，不唤起 agent ----

class TestTrivialLlmDivert(PipelineTestCase):
    def trivial_miss(self) -> RouteResult:
        return miss_route(trivial=True)

    def test_miss_trivial_routes_to_reply_not_agent(self):
        reply = FakeReply(text="你好呀，我是小 S")
        agent = FakeAgent()
        result = self.pipeline(
            laya=FakeLaya(route_result=self.trivial_miss()), reply=reply, agent=agent
        ).process("你好")
        self.assertEqual(agent.miss_calls, [])
        self.assertEqual(len(reply.calls), 1)
        self.assertIsNone(reply.calls[0]["memory"])  # 无记忆上下文直答
        self.assertEqual(result.route_reason, "miss_trivial_llm:greeting")  # 0022：route_reason 带规则名
        self.assertFalse(result.used_agent)
        self.assertFalse(result.hit)
        self.assertEqual(result.reply_text, "你好呀，我是小 S")

    def test_miss_non_trivial_still_uses_agent(self):
        reply = FakeReply()
        agent = FakeAgent()
        result = self.pipeline(
            laya=FakeLaya(route_result=miss_route(trivial=False)), reply=reply, agent=agent
        ).process("讲个笑话")
        self.assertEqual(len(agent.miss_calls), 1)
        self.assertEqual(reply.calls, [])
        self.assertTrue(result.used_agent)
        self.assertEqual(result.route_reason, "索引为空")

    def test_force_agent_overrides_trivial(self):
        reply = FakeReply()
        agent = FakeAgent()
        result = self.pipeline(
            laya=FakeLaya(route_result=self.trivial_miss()), reply=reply, agent=agent
        ).process("你好", force_agent=True)
        self.assertEqual(len(agent.miss_calls), 1)  # 显式强制优先于 trivial
        self.assertEqual(reply.calls, [])
        self.assertTrue(result.used_agent)
        self.assertTrue(result.need_agent)

    def test_trivial_divert_passes_history_to_reply(self):
        history = [{"role": "user", "content": "在吗"}]
        reply = FakeReply()
        self.pipeline(
            laya=FakeLaya(route_result=self.trivial_miss()), reply=reply
        ).process("你好", history=history)
        self.assertEqual(reply.calls[0]["history"], history)

    def test_trivial_divert_uses_store_history_when_none_given(self):
        self.store.append_turn("user", "上一句")
        self.store.append_turn("assistant", "上一答")
        reply = FakeReply()
        self.pipeline(laya=FakeLaya(route_result=self.trivial_miss()), reply=reply).process("你好")
        self.assertEqual(
            reply.calls[0]["history"],
            [{"role": "user", "content": "上一句"}, {"role": "assistant", "content": "上一答"}],
        )

    def test_hit_log_and_conversation_outcome_miss_trivial_llm(self):
        self.pipeline(
            laya=FakeLaya(route_result=self.trivial_miss()), reply=FakeReply()
        ).process("你好")
        self.assertEqual(self.store.recent_hits()[0]["outcome"], "miss_trivial_llm")
        self.assertEqual(self.store.recent_turns()[-1]["outcome"], "miss_trivial_llm")

    def test_trivial_divert_package_has_no_action_or_memory(self):
        result = self.pipeline(
            laya=FakeLaya(route_result=self.trivial_miss()), reply=FakeReply()
        ).process("你好")
        self.assertIsNone(result.package["action"])
        self.assertIsNone(result.package["memory_id"])


# ---- 0022 (R3 修正)：确定性寒暄判定（不依赖 Laya） ----

class TestIsTrivialInput(unittest.TestCase):
    def test_action_cues_veto(self):
        for text in ("跟我挥挥手", "往前开一点", "左转", "抬头看天"):
            self.assertEqual(is_trivial_input(text), (False, "action_cue"), text)

    def test_pure_greetings(self):
        for text in ("你好", "在吗", "早上好", "您好呀"):
            self.assertEqual(is_trivial_input(text), (True, "greeting"), text)

    def test_greeting_word_but_too_long(self):
        self.assertEqual(
            is_trivial_input("你好呀，今天天气非常好非常适合出去玩"),
            (False, "default_agent"),
        )

    def test_simple_questions(self):
        for text in ("今天天气怎么样？", "你叫什么名字？"):
            self.assertEqual(is_trivial_input(text), (True, "simple_question"), text)

    def test_question_with_memory_cue_not_trivial(self):
        self.assertEqual(is_trivial_input("你还记得我叫什么吗？"), (False, "default_agent"))

    def test_plain_statement_defaults_to_agent(self):
        self.assertEqual(is_trivial_input("今天天气不错"), (False, "default_agent"))

    def test_empty_or_blank_defaults_to_agent(self):
        self.assertEqual(is_trivial_input(""), (False, "default_agent"))
        self.assertEqual(is_trivial_input("   "), (False, "default_agent"))

    def test_english_lowered_matching(self):
        self.assertEqual(is_trivial_input("Hi"), (True, "greeting"))
        self.assertEqual(is_trivial_input("HELLO"), (True, "greeting"))


class TestTrivialDeterministicDivert(PipelineTestCase):
    def test_empty_index_greeting_goes_to_llm_not_agent(self):
        # 0019 短路问题的修复验证：空索引（不调 Laya 的 MISS）也照样按规则分流
        reply = FakeReply(text="你好呀，我在呢")
        agent = FakeAgent()
        result = self.pipeline(
            laya=FakeLaya(route_result=miss_route()), reply=reply, agent=agent
        ).process("你好呀")
        self.assertEqual(agent.miss_calls, [])
        self.assertEqual(len(reply.calls), 1)
        self.assertFalse(result.used_agent)
        self.assertEqual(result.route_reason, "miss_trivial_llm:greeting")

    def test_empty_index_action_request_goes_to_agent(self):
        reply = FakeReply()
        agent = FakeAgent()
        result = self.pipeline(
            laya=FakeLaya(route_result=miss_route()), reply=reply, agent=agent
        ).process("往前开")
        self.assertEqual(len(agent.miss_calls), 1)
        self.assertEqual(reply.calls, [])
        self.assertEqual(result.route_reason, "索引为空")

    def test_route_reason_carries_rule_name(self):
        result = self.pipeline(
            laya=FakeLaya(route_result=miss_route()), reply=FakeReply()
        ).process("在吗")
        self.assertEqual(result.route_reason, "miss_trivial_llm:greeting")
        result = self.pipeline(
            laya=FakeLaya(route_result=miss_route()), reply=FakeReply()
        ).process("今天天气怎么样？")
        self.assertEqual(result.route_reason, "miss_trivial_llm:simple_question")

    def test_force_agent_still_wins(self):
        agent = FakeAgent()
        result = self.pipeline(
            laya=FakeLaya(route_result=miss_route()), reply=FakeReply(), agent=agent
        ).process("你好", force_agent=True)
        self.assertEqual(len(agent.miss_calls), 1)
        self.assertTrue(result.used_agent)

    def test_use_laya_trivial_requires_laya_confirmation(self):
        # 二次确认开启：确定性判寒暄但 Laya 说非寒暄 → 走 agent
        agent = FakeAgent()
        self.pipeline(
            laya=FakeLaya(route_result=miss_route(trivial=False)), reply=FakeReply(), agent=agent,
            config={"laya": {"use_laya_trivial": True}},
        ).process("你好")
        self.assertEqual(len(agent.miss_calls), 1)
        # 两者都为真 → 寒暄，走 LLM
        agent2 = FakeAgent()
        result2 = self.pipeline(
            laya=FakeLaya(route_result=miss_route(trivial=True)), reply=FakeReply(), agent=agent2,
            config={"laya": {"use_laya_trivial": True}},
        ).process("你好")
        self.assertEqual(agent2.miss_calls, [])
        self.assertEqual(result2.route_reason, "miss_trivial_llm:greeting")

    def test_use_laya_trivial_default_off_deterministic_alone(self):
        # 默认关闭：route.trivial=False 也不影响确定性判定
        agent = FakeAgent()
        result = self.pipeline(
            laya=FakeLaya(route_result=miss_route(trivial=False)), reply=FakeReply(), agent=agent
        ).process("你好呀")
        self.assertEqual(agent.miss_calls, [])
        self.assertEqual(result.route_reason, "miss_trivial_llm:greeting")

    def test_hit_log_outcome_still_miss_trivial_llm(self):
        self.pipeline(laya=FakeLaya(route_result=miss_route()), reply=FakeReply()).process("你好")
        self.assertEqual(self.store.recent_hits()[0]["outcome"], "miss_trivial_llm")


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


if __name__ == "__main__":
    unittest.main()
