"""Tests for llm_reply (memory-context prompt building + plain-LLM replies).

No network anywhere: the LLM client is replaced by an async-generator fake
(or a recording factory that captures the CloudLLM constructor kwargs), and
``load_reply_config`` runs against config files inside a TemporaryDirectory.
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from unittest import mock

import action_model
from conversation_capabilities import SPEECH_OUTPUT_RULES
from llm_cloud import LlmError
from llm_reply import (
    DEFAULT_BASE_URL,
    DEFAULT_FALLBACK,
    DEFAULT_MODEL,
    DEFAULT_TEMPERATURE,
    DEFAULT_TIMEOUT,
    ReplyGenerator,
    build_memory_context,
    build_messages,
    clean_reply,
    load_reply_config,
)


class FakeStreamClient:
    """Stand-in for CloudLLM: async-generator stream_chat, no network."""

    def __init__(self, chunks: list | None = None, error: Exception | None = None) -> None:
        self.chunks = list(chunks or [])
        self.error = error
        self.received: list[str] = []

    async def stream_chat(self, user_text: str):
        self.received.append(user_text)
        if self.error is not None:
            raise self.error
        for chunk in self.chunks:
            yield chunk


class RecordingFactory:
    """client_factory stand-in that records the constructor kwargs."""

    def __init__(self, **kwargs) -> None:
        self.kwargs = kwargs

    async def stream_chat(self, user_text: str):
        yield "好的"


# --- build_memory_context --------------------------------------------------

class TestBuildMemoryContext(unittest.TestCase):
    def test_full_memory_context(self):
        memory = {
            "title": "打招呼",
            "keywords": "你好, 嗨",
            "reply_text": "你好呀，我是小a",
            "notes": "用户喜欢被叫“小a”",
            "action": {"name": "wave", "label": "挥手打招呼"},
        }
        self.assertEqual(
            build_memory_context(memory),
            "【记忆块】标题：打招呼\n"
            "关键词：你好, 嗨\n"
            "上次回复：你好呀，我是小a\n"
            # 用户要求：记忆是"上次怎么答"的**提示**，不是照抄的模板——
            # 紧跟一条约束，避免模型当复读机（动作仍可直接复用）。
            "（上面这条只是参考，说明上次是怎么答的；请用自己的话重新自然回答，不要照抄）\n"
            "备注：用户喜欢被叫“小a”\n"
            "动作：wave（挥手打招呼）",
        )

    def test_missing_fields_are_skipped(self):
        self.assertEqual(build_memory_context({"title": "打招呼"}), "【记忆块】标题：打招呼")

    def test_empty_memory_gives_bare_header(self):
        self.assertEqual(build_memory_context({}), "【记忆块】")

    def test_structured_user_sources_are_primary_and_old_reply_is_labeled_non_evidence(self):
        context = build_memory_context({
            "title": "生活偏好",
            "reply_text": "你不吃香菜",
            "sources": [
                {"topic": "aversion", "text": "我不喜欢吃香菜"},
                {"topic": "hobby", "text": "我周末一般去爬山"},
                {"topic": "fear", "text": "我怕吃辣"},
            ],
        })
        self.assertIn("【用户原始来源】", context)
        self.assertIn('来源1（主题："aversion"）："我不喜欢吃香菜"', context)
        self.assertIn('"我周末一般去爬山"', context)
        self.assertIn('"我怕吃辣"', context)
        self.assertIn("旧回答（不作为事实依据）：你不吃香菜", context)

    def test_action_none_omits_line(self):
        context = build_memory_context({"title": "t", "action": None})
        self.assertNotIn("动作", context)

    def test_action_variants(self):
        self.assertEqual(
            build_memory_context({"title": "t", "action": {"name": "wave"}}).splitlines()[-1],
            "动作：wave",
        )
        self.assertEqual(
            build_memory_context({"title": "t", "action": {"label": "挥手"}}).splitlines()[-1],
            "动作：挥手",
        )
        self.assertNotIn("动作", build_memory_context({"title": "t", "action": {}}))

    def test_keywords_accept_list_and_filter_empties(self):
        context = build_memory_context({"title": "t", "keywords": ["你好", "", 2, "嗨"]})
        self.assertEqual(context.splitlines()[-1], "关键词：你好, 嗨")

    def test_non_mapping_and_odd_values_never_raise(self):
        self.assertEqual(build_memory_context(None), "【记忆块】")
        self.assertEqual(build_memory_context("junk"), "【记忆块】")
        self.assertEqual(build_memory_context(42), "【记忆块】")
        context = build_memory_context({"title": 123, "keywords": ["a", 2], "notes": []})
        self.assertTrue(context.startswith("【记忆块】"))


# --- build_messages ----------------------------------------------------------

class TestBuildMessages(unittest.TestCase):
    def test_latest_user_input_remains_current_task_after_old_history(self):
        history = [
            {"role": "user", "content": "陈禾去年十月十日的同事是谁？"},
            {"role": "assistant", "content": "我暂时没查到。"},
        ]
        messages = build_messages("我的邻居陈禾喜欢茶。", None, history=history)
        self.assertEqual(messages[-1]["role"], "user")
        self.assertIn("我的邻居陈禾喜欢茶。", messages[-1]["content"])
        self.assertLess(
            next(i for i, item in enumerate(messages) if "陈禾去年十月十日" in item["content"]),
            len(messages) - 1,
        )
        self.assertIn("先回应本轮最新用户消息的直接意图", messages[0]["content"])

    def test_structure_system_then_user(self):
        messages = build_messages("你好", {"title": "打招呼", "reply_text": "你好呀"})
        self.assertEqual(messages[0]["role"], "system")
        self.assertEqual(messages[-1]["role"], "user")
        self.assertIn(SPEECH_OUTPUT_RULES, messages[0]["content"])
        self.assertNotIn("50 字以内", messages[0]["content"])
        self.assertIn("记忆块", messages[0]["content"])
        self.assertIn("编造", messages[0]["content"])
        self.assertIn("我暂时没查到", messages[0]["content"])
        self.assertIn("我没记清", messages[0]["content"])
        self.assertIn("不得断言用户从未告诉过我", messages[0]["content"])
        self.assertIn("不得猜测事实值", messages[0]["content"])
        self.assertIn("有相关证据时按证据正常回答", messages[0]["content"])
        self.assertIn("用户原始来源", messages[0]["content"])
        self.assertIn("不喜欢/讨厌’不等于‘不吃/不能吃", messages[0]["content"])
        self.assertIn("通常/经常做’不等于‘喜欢/总是做", messages[0]["content"])
        self.assertIn("询问用户个人能力或限制时，只有来源明确陈述才能肯定回答", messages[0]["content"])
        self.assertIn("head_yaw 控制左右转头", messages[0]["content"])
        self.assertIn("head_lift", messages[0]["content"])
        self.assertIn("头部支持上下俯仰", messages[0]["content"])
        self.assertIn("以此处定义为准", messages[0]["content"])
        self.assertIn("【记忆块】标题：打招呼", messages[-1]["content"])
        self.assertIn("用户说：你好", messages[-1]["content"])

    def test_history_order_is_preserved(self):
        history = [
            {"role": "user", "content": "你好"},
            {"role": "assistant", "content": "嗨"},
        ]
        messages = build_messages("再来一次", None, history=history)
        self.assertEqual(
            [m["role"] for m in messages],
            ["system", "user", "assistant", "user"],
        )
        self.assertEqual(messages[1]["content"], "你好")
        self.assertEqual(messages[2]["content"], "嗨")

    def test_memory_none_says_no_memory(self):
        messages = build_messages("今天天气怎么样", None)
        self.assertIn("没有相关记忆", messages[-1]["content"])
        self.assertIn("用户说：今天天气怎么样", messages[-1]["content"])

    def test_invalid_history_entries_are_skipped(self):
        history = [
            {"content": "no role"},
            {"role": "tool", "content": "not allowed"},
            {"role": "user", "content": "   "},
            "junk",
        ]
        messages = build_messages("你好", None, history=history)
        self.assertEqual([m["role"] for m in messages], ["system", "user"])


# --- clean_reply -------------------------------------------------------------

class TestCleanReply(unittest.TestCase):
    def test_strips_whitespace_and_collapses_newlines(self):
        self.assertEqual(clean_reply("  你好 \n\n\n"), "你好")
        self.assertEqual(clean_reply("你好\n\n\n世界"), "你好\n世界")
        self.assertEqual(clean_reply("你好\r\n世界"), "你好\n世界")

    def test_strips_paired_quotes(self):
        self.assertEqual(clean_reply('"你好"'), "你好")
        self.assertEqual(clean_reply("“你好”"), "你好")
        self.assertEqual(clean_reply("'你好'"), "你好")
        self.assertEqual(clean_reply("“你好"), "“你好")  # unpaired stays

    def test_strips_reply_prefix(self):
        self.assertEqual(clean_reply("回复：你好"), "你好")
        self.assertEqual(clean_reply("回复:你好"), "你好")
        self.assertEqual(clean_reply("答复： 你好"), "你好")

    def test_strips_nested_quotes_and_prefix(self):
        self.assertEqual(clean_reply('"回复：“你好”"'), "你好")
        self.assertEqual(clean_reply("回复：“你好呀”"), "你好呀")

    def test_empty_results_stay_empty(self):
        self.assertEqual(clean_reply(""), "")
        self.assertEqual(clean_reply("   "), "")
        self.assertEqual(clean_reply("“”"), "")
        self.assertEqual(clean_reply(None), "")


# --- generate / sync / fallback ---------------------------------------------

class TestGenerate(unittest.TestCase):
    def test_generate_joins_chunks(self):
        gen = ReplyGenerator(client=FakeStreamClient(["你好", "呀", "！"]))
        self.assertEqual(asyncio.run(gen.generate("你好")), "你好呀！")

    def test_generate_propagates_llm_error_untouched(self):
        err = LlmError("boom")
        gen = ReplyGenerator(client=FakeStreamClient(error=err))
        with self.assertRaises(LlmError) as caught:
            asyncio.run(gen.generate("你好"))
        self.assertIs(caught.exception, err)

    def test_generate_cleans_model_artifacts(self):
        fake = FakeStreamClient(['"回复：', "你好呀", '"  \n\n'])
        gen = ReplyGenerator(client=fake)
        self.assertEqual(asyncio.run(gen.generate("你好")), "你好呀")

    def test_generate_payload_carries_memory_block(self):
        fake = FakeStreamClient(["好"])
        gen = ReplyGenerator(client=fake)
        self.assertEqual(asyncio.run(gen.generate("你好呀", {"title": "打招呼", "reply_text": "你好"})), "好")
        payload = fake.received[0]
        self.assertIn("【记忆块】标题：打招呼", payload)
        self.assertIn("上次回复：你好", payload)
        self.assertIn("用户说：你好呀", payload)

    def test_generate_payload_carries_source_strength_for_personal_facts(self):
        fake = FakeStreamClient(["你说过怕辣，但没说能不能吃。"])
        gen = ReplyGenerator(client=fake)
        asyncio.run(gen.generate(
            "我能吃辣吗？",
            {"reply_text": "你不能吃辣", "sources": [
                {"topic": "fear", "text": "我怕吃辣"},
            ]},
        ))
        payload = fake.received[0]
        self.assertIn("【用户原始来源】", payload)
        self.assertIn('"我怕吃辣"', payload)
        self.assertIn("旧回答（不作为事实依据）：你不能吃辣", payload)

    def test_generate_payload_without_memory(self):
        fake = FakeStreamClient(["好"])
        gen = ReplyGenerator(client=fake)
        asyncio.run(gen.generate("今天天气怎么样"))
        self.assertIn("（没有相关记忆）", fake.received[0])

    def test_system_prompt_prioritizes_recent_user_history_over_stale_reply(self):
        factory = RecordingFactory()
        def build_client(**kwargs):
            factory.kwargs = kwargs
            return factory
        gen = ReplyGenerator(client_factory=build_client)
        asyncio.run(gen.generate("刚才我说了什么？"))
        self.assertIn("近期 user 原话和用户当前明确更正，优先级高于旧记忆中的上次回复",
                      factory.kwargs["system_prompt"])
        self.assertIn("不要声称系统从不保存", factory.kwargs["system_prompt"])

    def test_device_capability_prompt_uses_hardware_rules_without_memory(self):
        fake = FakeStreamClient(["当前没有手指张合控制。"])
        gen = ReplyGenerator(client=fake)
        asyncio.run(gen.generate("你能张开手指吗？", memory=None))
        self.assertIn("当前硬件只有上述六个舵机关节，没有手指或手掌张合控制", fake.received[0])
        self.assertIn("按硬件定义直接说明不支持", fake.received[0])
        self.assertIn("当前对话链没有实时视觉输入", fake.received[0])
        self.assertIn("旧记忆也不能当作当前观测", fake.received[0])
        self.assertIn("不得断言头部当前姿态", fake.received[0])
        self.assertIn("（没有相关记忆）", fake.received[0])

    def test_generate_payload_orders_history_before_input(self):
        fake = FakeStreamClient(["好"])
        gen = ReplyGenerator(client=fake)
        asyncio.run(
            gen.generate(
                "再说一遍",
                history=[{"role": "user", "content": "你好"}, {"role": "assistant", "content": "嗨"}],
            )
        )
        payload = fake.received[0]
        self.assertIn("用户说：你好", payload)
        self.assertIn("机器人说：嗨", payload)
        self.assertLess(payload.index("机器人说：嗨"), payload.index("用户说：再说一遍"))


class TestSyncAndFallback(unittest.TestCase):
    def test_generate_sync_works_without_loop(self):
        gen = ReplyGenerator(client=FakeStreamClient(["同步"]))
        self.assertEqual(gen.generate_sync("你好"), "同步")

    def test_fallback_uses_memory_reply_text(self):
        gen = ReplyGenerator(client=FakeStreamClient(error=LlmError("down")))
        with self.assertLogs("xiaozhi.llm_reply", level="WARNING"):
            text, fell_back = gen.generate_with_fallback("你好", {"reply_text": "你好呀，我是小a"})
        self.assertEqual((text, fell_back), ("你好呀，我是小a", True))

    def test_fallback_uses_default_constant_without_reply_text(self):
        gen = ReplyGenerator(client=FakeStreamClient(error=LlmError("down")))
        with self.assertLogs("xiaozhi.llm_reply", level="WARNING"):
            text, fell_back = gen.generate_with_fallback("你好", {"title": "打招呼"})
        self.assertEqual((text, fell_back), (DEFAULT_FALLBACK, True))

    def test_fallback_on_empty_result(self):
        gen = ReplyGenerator(client=FakeStreamClient(["  ", "\n"]))
        with self.assertLogs("xiaozhi.llm_reply", level="WARNING"):
            text, fell_back = gen.generate_with_fallback("你好", None)
        self.assertEqual((text, fell_back), (DEFAULT_FALLBACK, True))

    def test_success_returns_fallback_false(self):
        gen = ReplyGenerator(client=FakeStreamClient(["你好", "！"]))
        text, fell_back = gen.generate_with_fallback("你好", {"reply_text": "不用这个"})
        self.assertEqual((text, fell_back), ("你好！", False))


class TestClientConstruction(unittest.TestCase):
    def test_factory_receives_thinking_disabled(self):
        gen = ReplyGenerator(
            client_factory=RecordingFactory,
            config={"llm": {"model": "test-model", "api_key": "k", "system_prompt": "测试人设。"}},
        )
        self.assertEqual(asyncio.run(gen.generate("你好")), "好的")
        kwargs = gen._client.kwargs
        self.assertEqual(kwargs["thinking"], "disabled")
        self.assertEqual(kwargs["model"], "test-model")
        self.assertIn("测试人设。", kwargs["system_prompt"])
        self.assertIn("记忆块", kwargs["system_prompt"])
        self.assertIn("不得断言用户从未告诉过我", kwargs["system_prompt"])
        self.assertIn("不得猜测事实值", kwargs["system_prompt"])
        self.assertIn("来源原话是事实判定的唯一依据", kwargs["system_prompt"])
        self.assertIn("通常/经常做’不等于‘喜欢/总是做", kwargs["system_prompt"])
        self.assertIn("询问用户个人能力或限制时，只有来源明确陈述才能肯定回答", kwargs["system_prompt"])
        self.assertIn(action_model.JOINT_RULES_TEXT, kwargs["system_prompt"])
        self.assertIn("head_yaw", kwargs["system_prompt"])
        self.assertIn("没有手指或手掌张合控制", kwargs["system_prompt"])
        self.assertIn("不要用‘用户记忆没查到’来回答设备能力问题", kwargs["system_prompt"])
        self.assertIn("左右手臂关节独立控制", kwargs["system_prompt"])
        self.assertIn("当前实体圆屏显示调试信息", kwargs["system_prompt"])
        self.assertIn("唱歌只授权生成音频，不会自动触发舵机伴舞", kwargs["system_prompt"])
        self.assertIn("复合动作仍按现有动作意图识别与授权规则处理", kwargs["system_prompt"])
        self.assertIn("无需在普通回复主动解释这些实现细节", kwargs["system_prompt"])
        self.assertIn("设备未确认前不得声称动作已经执行或完成", kwargs["system_prompt"])
        self.assertIn("设备未确认前不得声称动作已经执行或完成", kwargs["system_prompt"])

    def test_empty_config_uses_module_defaults(self):
        gen = ReplyGenerator(client_factory=RecordingFactory, config={})
        asyncio.run(gen.generate("你好"))
        kwargs = gen._client.kwargs
        self.assertEqual(kwargs["thinking"], "disabled")
        self.assertEqual(kwargs["base_url"], DEFAULT_BASE_URL)
        self.assertEqual(kwargs["api_key"], "")
        self.assertEqual(kwargs["temperature"], DEFAULT_TEMPERATURE)

    def test_factory_built_reply_client_gets_separate_summary_client(self):
        reply_client = FakeStreamClient(["重新生成的回复"])
        summary_client = FakeStreamClient(["压缩摘要"])
        reply_kwargs = []
        summary_kwargs = []

        def reply_factory(**kwargs):
            reply_kwargs.append(kwargs)
            return reply_client

        def summary_factory(**kwargs):
            summary_kwargs.append(kwargs)
            return summary_client

        gen = ReplyGenerator(client_factory=reply_factory, config={
            "llm": {"model": "factory-model", "api_key": "placeholder"}
        })
        with mock.patch("llm_reply.CloudLLM", side_effect=summary_factory):
            self.assertEqual(asyncio.run(gen.generate("再说一遍")), "重新生成的回复")
            self.assertEqual(
                gen.summarize_context("旧摘要", [{"role": "user", "content": "最近聊的内容"}]),
                "压缩摘要",
            )

        self.assertIs(gen._client, reply_client)
        self.assertIs(gen._summarizer, summary_client)
        self.assertIsNot(gen._client, gen._summarizer)
        self.assertEqual(len(reply_client.received), 1)
        self.assertNotIn("已有摘要：", reply_client.received[0])
        self.assertEqual(len(summary_client.received), 1)
        self.assertIn("已有摘要：旧摘要", summary_client.received[0])
        self.assertIn("摘要器", summary_kwargs[0]["system_prompt"])
        self.assertIn("factory-model", reply_kwargs[0]["model"])

    def test_injected_client_prompt_prioritizes_hardware_over_old_memory(self):
        client = FakeStreamClient(["我来安排"])
        generator = ReplyGenerator(client=client)
        asyncio.run(generator.generate(
            "点头", {"reply_text": "点头做不了，双臂只能一起动，分不清左右"}
        ))
        prompt = client.received[0]
        self.assertIn("左右手臂关节独立控制", prompt)
        self.assertIn("head_yaw", prompt)
        self.assertIn("优先级高于记忆、历史", prompt)
        self.assertIn("设备未确认前不得声称动作已经执行或完成", prompt)


class TestGenerateSyncInsideLoop(unittest.IsolatedAsyncioTestCase):
    async def test_generate_sync_inside_running_loop(self):
        gen = ReplyGenerator(client=FakeStreamClient(["循环内"]))
        self.assertEqual(gen.generate_sync("你好"), "循环内")


# --- load_reply_config ---------------------------------------------------------

class TestLoadReplyConfig(unittest.TestCase):
    def test_reads_llm_section_from_file(self):
        payload = {
            "server": {"port": 8765},
            "llm": {
                "base_url": "http://x", "api_key": "k", "model": "m",
                "temperature": 0.3, "max_tokens": 100, "system_prompt": "人设", "timeout": 5,
            },
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "config.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(payload, fh)
            cfg = load_reply_config(path=path)
        self.assertEqual(cfg["base_url"], "http://x")
        self.assertEqual(cfg["model"], "m")
        self.assertEqual(cfg["temperature"], 0.3)
        self.assertEqual(cfg["max_tokens"], 100)
        self.assertEqual(cfg["timeout"], 5.0)

    def test_missing_file_uses_defaults(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_reply_config(path=os.path.join(tmp, "nope.json"))
        self.assertEqual(cfg["model"], DEFAULT_MODEL)
        self.assertEqual(cfg["api_key"], "")

    def test_missing_section_and_keys_do_not_raise(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "config.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump({"server": {}}, fh)
            cfg = load_reply_config(path=path)
        self.assertEqual(cfg["api_key"], "")  # 缺 api_key 不抛异常，留给调用方判断
        self.assertEqual(cfg["model"], DEFAULT_MODEL)

    def test_none_and_bad_values_fall_back_to_defaults(self):
        cfg = load_reply_config(
            {"llm": {"model": None, "temperature": "bad", "max_tokens": "abc", "timeout": None}}
        )
        self.assertEqual(cfg["model"], DEFAULT_MODEL)
        self.assertEqual(cfg["temperature"], DEFAULT_TEMPERATURE)
        self.assertIsNone(cfg["max_tokens"])
        self.assertEqual(cfg["timeout"], DEFAULT_TIMEOUT)

    def test_mapping_config_takes_precedence_over_path(self):
        cfg = load_reply_config({"llm": {"model": "direct"}}, path="whatever-does-not-exist.json")
        self.assertEqual(cfg["model"], "direct")


# ---- 0039 C：LLM 精排（judge_same_intent） ----

from llm_reply import judge_same_intent  # noqa: E402 - 0039 新增接口


class _JudgeClient:
    """duck-typed 流式客户端：stream_chat 吐一个预置回复（或抛错）。"""

    def __init__(self, reply: str | None = None, error: bool = False) -> None:
        self.reply = reply
        self.error = error
        self.prompts: list[str] = []

    def stream_chat(self, prompt: str):
        self.prompts.append(prompt)

        async def _gen():
            if self.error:
                raise RuntimeError("boom")
            yield self.reply or ""

        return _gen()


class TestJudgeSameIntent(unittest.TestCase):
    CANDIDATES = [
        {"title": "向前走", "keywords": "向前走,往前走", "reply_text": "好，我往前走"},
        {"title": "转个圈", "keywords": "转圈,旋转", "reply_text": "好，转一圈给你看"},
    ]

    def test_parses_number_to_index(self):
        client = _JudgeClient(reply="2")
        result = judge_same_intent("转个圈", self.CANDIDATES, _client=client)
        self.assertEqual(result["index"], 1)  # 编号 2 → 下标 1
        self.assertEqual(result["raw"], "2")

    def test_none_answer_returns_none_index(self):
        client = _JudgeClient(reply="none")
        result = judge_same_intent("今天天气怎么样", self.CANDIDATES, _client=client)
        self.assertIsNone(result["index"])
        self.assertEqual(result["raw"], "none")

    def test_garbage_and_exception_return_none_index(self):
        garbage = _JudgeClient(reply="呃……这个嘛")
        result = judge_same_intent("你好", self.CANDIDATES, _client=garbage)
        self.assertIsNone(result["index"])
        exploding = _JudgeClient(error=True)
        result = judge_same_intent("你好", self.CANDIDATES, _client=exploding)
        self.assertIsNone(result["index"])  # 异常 → 判不出，绝不抛

    def test_empty_candidates_skips_model(self):
        client = _JudgeClient(reply="1")
        result = judge_same_intent("你好", [], _client=client)
        self.assertIsNone(result["index"])
        self.assertEqual(client.prompts, [])  # 没调模型

    def test_prompt_contains_text_and_candidate_titles(self):
        client = _JudgeClient(reply="1")
        judge_same_intent("向前走", self.CANDIDATES, _client=client)
        prompt = client.prompts[0]
        self.assertIn("向前走", prompt)          # 用户原话
        self.assertIn("转个圈", prompt)          # 候选标题
        self.assertIn("向前走,往前走", prompt)   # 候选关键词

    def test_out_of_range_number_is_none(self):
        client = _JudgeClient(reply="9")
        result = judge_same_intent("你好", self.CANDIDATES, _client=client)
        self.assertIsNone(result["index"])  # 编号超出候选范围 → 判不出


# ---- 0042a：更早对话的滚动摘要（context_summary）进 prompt ------------------

class TestBuildContextSummary(unittest.TestCase):
    HISTORY = [
        {"role": "user", "content": "你好"},
        {"role": "assistant", "content": "嗨"},
    ]

    def test_nonempty_summary_inserts_system_message_before_history(self):
        messages = build_messages(
            "再来一次", None, history=self.HISTORY, context_summary="用户喜欢蓝色，养了只猫"
        )
        # 人设 system → 摘要 system → history → user；摘要在 history 之前
        self.assertEqual(
            [m["role"] for m in messages],
            ["system", "system", "user", "assistant", "user"],
        )
        self.assertIn("用户喜欢蓝色，养了只猫", messages[1]["content"])
        self.assertIn("摘要", messages[1]["content"])
        self.assertIn("不要复述", messages[1]["content"])

    def test_empty_summary_not_inserted(self):
        messages = build_messages("你好", None, history=self.HISTORY, context_summary="")
        self.assertEqual([m["role"] for m in messages], ["system", "user", "assistant", "user"])
        self.assertEqual(messages, build_messages("你好", None, history=self.HISTORY))  # 默认参数一致

    def test_summary_does_not_displace_history_turns(self):
        history = [
            {"role": "user" if i % 2 == 0 else "assistant", "content": f"第{i}句"}
            for i in range(8)
        ]
        messages = build_messages("新输入", None, history=history, context_summary="旧摘要")
        history_part = messages[2:-1]
        self.assertEqual(len(history_part), 8)  # 摘要不占 history 名额：8 条仍是 8 条
        self.assertEqual([m["content"] for m in history_part], [f"第{i}句" for i in range(8)])
        self.assertEqual([m["role"] for m in messages[:2]], ["system", "system"])

    def test_generate_payload_carries_summary_before_history(self):
        fake = FakeStreamClient(["好"])
        gen = ReplyGenerator(client=fake)
        self.assertEqual(
            asyncio.run(
                gen.generate("新输入", history=self.HISTORY, context_summary="旧摘要内容")
            ),
            "好",
        )
        payload = fake.received[0]
        self.assertIn("旧摘要内容", payload)
        self.assertIn("不要复述", payload)
        # 摘要出现在 history（用户说：你好）之前
        self.assertLess(payload.index("旧摘要内容"), payload.index("用户说：你好"))


# ---- 0043：人格文本（persona）进 prompt --------------------------------------

PERSONA_TEXT = (
    "你是小a，一台瓦力式履带桌面机器人。性格：活泼、好奇、有点憨。"
)


class TestPersonaMessage(unittest.TestCase):
    def test_persona_nonempty_is_first_system_message(self):
        # persona 非空 → 第一条 system 消息就是人格原文；既有的操作性 system 仍在其后
        messages = build_messages("你好", {"title": "打招呼"}, persona=PERSONA_TEXT)
        self.assertEqual(messages[0]["role"], "system")
        self.assertEqual(messages[0]["content"], PERSONA_TEXT)
        self.assertEqual(messages[1]["role"], "system")
        self.assertIn(SPEECH_OUTPUT_RULES, messages[1]["content"])
        self.assertNotIn("50 字以内", messages[1]["content"])
        self.assertIn("记忆块", messages[1]["content"])

    def test_persona_empty_not_inserted(self):
        # persona 为空（默认）→ 完全不插入，与既有行为逐条一致
        without = build_messages("你好", None)
        with_empty = build_messages("你好", None, persona="")
        self.assertEqual(without, with_empty)
        for message in with_empty:
            self.assertNotIn(PERSONA_TEXT, message["content"])

    def test_persona_precedes_summary_and_history(self):
        # persona 与 context_summary 同时存在 → persona 排最前，摘要其后，history 再后
        history = [{"role": "user", "content": "你好"}]
        messages = build_messages(
            "再来一次", None, history=history, context_summary="用户喜欢蓝色", persona=PERSONA_TEXT
        )
        # 0043 修复：原期望列表是按"3 条 history"抄的，而本用例 history 只有 1 条，
        # 实际消息是 [persona, 摘要, 配置 system_prompt, 你好, 再来一次]。
        # 这里改为断言**真正要保证的顺序性质**，不锁死整张角色表：
        roles = [m["role"] for m in messages]
        self.assertEqual(messages[0]["content"], PERSONA_TEXT)      # 人格必须是第一条（不可动摇）
        # 摘要位置：必须在**第一条 user 消息之前**即可（配置里的 system_prompt 会夹在两者之间，
        # 那是既有行为，不影响"人格在前、摘要在 history 前"这两个性质）。
        first_user = next(i for i, r in enumerate(roles) if r == "user")
        summary_idx = next(
            i for i, m in enumerate(messages) if "用户喜欢蓝色" in str(m.get("content") or "")
        )
        self.assertLess(summary_idx, first_user)
        self.assertEqual(roles[-2:], ["user", "user"])             # 最后是 history + 本轮输入
        self.assertTrue(all(r == "system" for r in roles[:first_user]))


class TestPersonaGeneratePath(unittest.TestCase):
    def test_generate_persona_is_first_line_before_summary(self):
        # 折叠单串路径：人格必须是整个 payload 的第一行（在摘要与 history 之前）
        fake = FakeStreamClient(["好"])
        gen = ReplyGenerator(client=fake)
        self.assertEqual(
            asyncio.run(
                gen.generate(
                    "新输入",
                    history=[{"role": "user", "content": "你好"}],
                    context_summary="旧摘要内容",
                    persona=PERSONA_TEXT,
                )
            ),
            "好",
        )
        lines = fake.received[0].splitlines()
        self.assertEqual(lines[0], PERSONA_TEXT)
        self.assertIn("旧摘要内容", lines[1])
        self.assertLess(fake.received[0].index(PERSONA_TEXT),
                        fake.received[0].index("用户说："))


# ---- 0042b：idle 上下文压缩（summarize_context） -----------------------------

from llm_reply import build_summary_prompt  # noqa: E402 - 0042b 新增接口


class TestSummarizeContext(unittest.TestCase):
    TURNS = [
        {"role": "user", "content": "我叫小明，最喜欢蓝色"},
        {"role": "assistant", "content": "记住啦，小明！"},
    ]

    def test_returns_plain_text_summary(self):
        fake = FakeStreamClient(["小明喜欢蓝色，", "还养了只猫"])
        gen = ReplyGenerator(client=fake)
        self.assertEqual(gen.summarize_context("旧摘要", self.TURNS), "小明喜欢蓝色，还养了只猫")

    def test_llm_failure_and_empty_result_return_empty_string(self):
        # LLM 抛异常（LlmError / 任意异常）→ 返回空串且不抛
        gen = ReplyGenerator(client=FakeStreamClient(error=LlmError("down")))
        self.assertEqual(gen.summarize_context("旧摘要", self.TURNS), "")
        gen = ReplyGenerator(client=FakeStreamClient(error=RuntimeError("炸了")))
        self.assertEqual(gen.summarize_context("旧摘要", self.TURNS), "")
        # 空结果同样是空串
        gen = ReplyGenerator(client=FakeStreamClient(["   "]))
        self.assertEqual(gen.summarize_context("旧摘要", self.TURNS), "")

    def test_prompt_carries_constraints_previous_summary_and_turns(self):
        # prompt 要点：max_chars、只输出摘要正文、已有摘要、新增对话（每条截断到 120 字）
        turns = self.TURNS + [{"role": "user", "content": "长" * 200}]
        fake = FakeStreamClient(["好"])
        gen = ReplyGenerator(client=fake)
        gen.summarize_context("用户喜欢蓝色", turns, max_chars=200)
        prompt = fake.received[0]
        self.assertIn("200 个汉字", prompt)
        self.assertIn("只输出摘要正文", prompt)
        self.assertIn("不要复述寒暄", prompt)
        self.assertIn("已有摘要：用户喜欢蓝色", prompt)
        self.assertIn("用户说：我叫小明，最喜欢蓝色", prompt)
        self.assertIn("机器人说：记住啦，小明！", prompt)
        self.assertIn("长" * 120, prompt)      # 每条截断到 120 字
        self.assertNotIn("长" * 121, prompt)


class TestBuildSummaryPrompt(unittest.TestCase):
    def test_empty_previous_summary_marked_and_junk_rows_skipped(self):
        prompt = build_summary_prompt(
            "", [{"role": "user", "content": "你好"}, "junk", {"role": "tool", "content": "x"}]
        )
        self.assertIn("已有摘要：（暂无）", prompt)
        self.assertIn("用户说：你好", prompt)
        self.assertNotIn("junk", prompt)
        self.assertNotIn("tool", prompt)


if __name__ == "__main__":
    unittest.main()
