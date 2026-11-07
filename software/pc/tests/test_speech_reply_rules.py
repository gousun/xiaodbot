"""Focused checks that speech formatting rules reach reply and persona prompts."""

from __future__ import annotations

import asyncio
import unittest
from unittest import mock

import pipeline
from conversation_capabilities import SPEECH_OUTPUT_RULES
from llm_reply import ReplyGenerator, build_messages


class RecordingClient:
    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.payload = ""

    async def stream_chat(self, payload):
        self.payload = payload
        yield "回答"


class SpeechReplyRulesTests(unittest.TestCase):
    def test_build_messages_keeps_custom_persona_and_adds_speech_rules(self):
        messages = build_messages("解释一下", None, persona="旧人格：回答尽量短，不超过 50 字。")
        self.assertEqual(messages[0]["content"], "旧人格：回答尽量短，不超过 50 字。")
        rendered = "\n".join(item["content"] for item in messages)
        self.assertIn(SPEECH_OUTPUT_RULES, rendered)
        self.assertIn("用户本轮明确指定的回答长短和格式优先", rendered)
        self.assertIn("只覆盖旧人格或配置中遗留的固定短答", rendered)

    def test_configured_direct_client_gets_rules_even_with_old_short_prompt(self):
        captured = {}

        def factory(**kwargs):
            captured.update(kwargs)
            return RecordingClient(**kwargs)

        generator = ReplyGenerator(
            config={"llm": {"system_prompt": "回答简短，通常 50 字以内。"}},
            client_factory=factory,
        )
        asyncio.run(generator.generate("解释一下", None))
        self.assertIn("50 字以内", captured["system_prompt"])
        self.assertIn(SPEECH_OUTPUT_RULES, captured["system_prompt"])

    def test_persona_evolution_prompt_replaces_fixed_shortness_rule(self):
        obj = pipeline.ProcessingPipeline.__new__(pipeline.ProcessingPipeline)
        obj._store = mock.Mock()
        obj._store.list_memories.return_value = []
        prompt = obj._build_persona_evolve_prompt("旧人格：回答不超过 50 字。")
        self.assertIn(SPEECH_OUTPUT_RULES, prompt)
        self.assertIn("保持原意", prompt)
        self.assertNotIn("通常不超过 50 字", prompt)


if __name__ == "__main__":
    unittest.main()
