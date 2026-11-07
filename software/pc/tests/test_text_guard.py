import asyncio
import unittest

from llm_cloud import LlmError
from llm_reply import ReplyGenerator


class _FiniteClient:
    def __init__(self, chunks, *, fail=None):
        self.chunks = chunks
        self.fail = fail
        self.completed = False

    async def stream_chat(self, prompt):
        for chunk in self.chunks:
            yield chunk
        self.completed = True
        if self.fail:
            raise self.fail


class _BlockingClient:
    def __init__(self):
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def stream_chat(self, prompt):
        yield "你之前没跟我"
        self.started.set()
        await self.release.wait()
        yield "提过这件事"


class V10TextGuardDraftTests(unittest.TestCase):
    def test_bad_personal_fact_claim_is_withheld_then_replaced(self):
        client = _FiniteClient(["这个我暂时没查到呀，", "你之前没跟我提过减肥的事～"])
        generator = ReplyGenerator(client=client)
        emitted = []
        callback_saw_completed_stream = []

        def on_delta(text):
            emitted.append(text)
            callback_saw_completed_stream.append(client.completed)

        text, fallback = generator.generate_with_fallback("我在减肥吗", on_delta=on_delta)
        self.assertFalse(fallback)
        self.assertNotIn("你之前没跟我提过", text)
        self.assertIn("暂时没查到", text)
        self.assertEqual(emitted, [text])
        self.assertEqual(callback_saw_completed_stream, [True])

    def test_pet_and_unslotted_self_fact_questions_are_guarded(self):
        for query, claim in (
            ("我的金毛叫什么", "你还没跟我说过金毛名字"),
            ("我是不是正在控糖", "你之前没告诉我控糖"),
            ("我养的仓鼠叫什么", "你还没跟我说过仓鼠名字"),
        ):
            bad = ReplyGenerator(client=_FiniteClient([claim]),
                                 config={"llm": {"retry_backoff_sec": 0}})
            text, _ = bad.generate_with_fallback(query)
            self.assertNotIn("没跟我", text)
            self.assertNotIn("没告诉我", text)
            self.assertIn("暂时没查到相关记录", text)

        good_source = "你的金毛叫合成犬名。"
        quoted_source = "记录原话是‘你之前好像还没跟我说过金毛名字’，我找到的名字是合成犬名。"
        for answer in (good_source, quoted_source):
            result, _ = ReplyGenerator(client=_FiniteClient([answer])).generate_with_fallback(
                "我的金毛叫什么"
            )
            self.assertEqual(result, answer)

        grounded_then_denial = "你的金毛叫合成犬名。你以前没告诉过我。"
        result, _ = ReplyGenerator(client=_FiniteClient([grounded_then_denial])).generate_with_fallback(
            "我的金毛叫什么"
        )
        self.assertEqual(result, "你的金毛叫合成犬名。")

    def test_quoted_comma_does_not_shift_outer_claim_detection(self):
        answer = "金毛名字是“合成犬，名字”，你从未告诉过我。"
        result, _ = ReplyGenerator(client=_FiniteClient([answer])).generate_with_fallback(
            "我的金毛叫什么"
        )
        self.assertIn("合成犬，名字", result)
        self.assertNotIn("从未告诉过我", result)
        self.assertEqual(result, "金毛名字是“合成犬，名字”")

    def test_common_unreported_negator_variants_are_filtered(self):
        for claim in (
            "你从未告诉过我控糖",
            "您未提及过控糖",
            "你尚未告诉我控糖",
            "你还未提过控糖",
            "你可能还没跟我说过控糖",
            "你似乎还没告诉我控糖",
            "你之前好像还没跟我说过控糖",
            "你以前可能没告诉过我控糖",
        ):
            result, _ = ReplyGenerator(client=_FiniteClient([claim])).generate_with_fallback(
                "我是不是正在控糖"
            )
            self.assertIn("暂时没查到相关记录", result, claim)
            self.assertNotIn("告诉我", result, claim)
            self.assertNotIn("提过", result, claim)

    def test_soft_absence_claim_is_filtered_for_missing_favorite_food(self):
        result, _ = ReplyGenerator(
            client=_FiniteClient(["我暂时没查到，你之前好像还没跟我说过你最喜欢吃什么。"]),
            config={"llm": {"retry_backoff_sec": 0}},
        ).generate_with_fallback("我最喜欢吃什么")
        self.assertEqual(result, "我暂时没查到相关记录。")

    def test_action_and_chitchat_replies_keep_incremental_streaming(self):
        for user_text, chunks, expected in (
            ("请挥手", ["好的，", "我", "挥", "手。"], "好的，我挥手。"),
            ("你喜欢什么音乐", ["我", "喜欢", "轻音乐。"], "我喜欢轻音乐。"),
        ):
            client = _FiniteClient(chunks)
            emitted = []
            text, _ = ReplyGenerator(client=client).generate_with_fallback(
                user_text, on_delta=emitted.append
            )
            self.assertEqual(text, expected)
            self.assertGreater(len(emitted), 1)

    def test_retry_fallback_is_sanitized_without_leaking_first_attempt(self):
        client = _FiniteClient(["你之前没跟我提过减肥"], fail=LlmError("synthetic failure"))
        generator = ReplyGenerator(client=client, config={"llm": {"retry_backoff_sec": 0}})
        emitted = []
        text, fallback = generator.generate_with_fallback(
            "我在减肥吗", {"reply_text": "你还没跟我说过减肥"}, on_delta=emitted.append
        )
        self.assertTrue(fallback)
        self.assertNotIn("没跟我", text)
        self.assertIn("暂时没查到", text)
        self.assertEqual(emitted, [])

    def test_async_cancellation_before_final_text_emits_no_partial_claim(self):
        async def exercise():
            client = _BlockingClient()
            generator = ReplyGenerator(client=client)
            emitted = []
            task = asyncio.create_task(generator.generate("我在减肥吗", on_delta=emitted.append))
            await client.started.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertEqual(emitted, [])

        asyncio.run(exercise())


if __name__ == "__main__":
    unittest.main()
