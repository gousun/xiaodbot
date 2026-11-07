import unittest
from unittest.mock import patch
import asyncio
import json
import sys
from io import BytesIO

from llm_cloud import CloudLLM, LlmError, track_turn_usage
from llm_reply import ReplyGenerator


class StreamClient:
    def __init__(self, mode="normal"):
        self.max_tokens = 40
        self.mode = mode
        self.calls = 0
        self.budgets = []
    async def stream_chat(self, prompt, *, max_tokens=None):
        self.calls += 1
        self.budgets.append(max_tokens)
        if self.mode == "partial_error":
            yield "正文"
            raise LlmError("connection broke")
        if self.mode == "retry" and self.calls == 1:
            return
        if self.mode == "quoted":
            yield "“你"
            yield "好”"
            return
        yield "回复：你好"


class StreamingTests(unittest.TestCase):
    def test_only_content_deltas_are_forwarded_and_cleaned(self):
        client = StreamClient()
        generator = ReplyGenerator(client)
        chunks = []
        text, fallback = generator.generate_with_fallback("嗨", on_delta=chunks.append)
        self.assertEqual(text, "你好")
        self.assertFalse(fallback)
        self.assertEqual(chunks, ["你好"])

    def test_partial_failure_does_not_repeat_stream(self):
        client = StreamClient("partial_error")
        generator = ReplyGenerator(client)
        chunks = []
        text, fallback = generator.generate_with_fallback("嗨", on_delta=chunks.append)
        self.assertEqual(client.calls, 1)
        self.assertEqual(chunks, ["正文"])
        self.assertEqual(text, "正文")
        self.assertTrue(fallback)

    def test_streamed_body_matches_final_quote_cleanup(self):
        chunks = []
        text, fallback = ReplyGenerator(StreamClient("quoted")).generate_with_fallback(
            "嗨", on_delta=chunks.append)
        self.assertFalse(fallback)
        self.assertEqual("".join(chunks), text)
        self.assertEqual(text, "你好")

    def test_retry_budget_is_per_request(self):
        client = StreamClient("retry")
        generator = ReplyGenerator(client, config={"llm": {"retry_backoff_sec": 0}})
        text, fallback = generator.generate_with_fallback("嗨")
        self.assertEqual(text, "你好")
        self.assertFalse(fallback)
        self.assertEqual(client.budgets, [None, 1500])
        self.assertEqual(client.max_tokens, 40)


class UrllibStreamingTests(unittest.IsolatedAsyncioTestCase):
    async def test_urllib_records_usage_without_content_choice(self):
        lines = [
            b'data: {"choices":[{"delta":{"content":"hi"},"finish_reason":null}]}\n',
            b'data: {"choices":[],"usage":{"prompt_tokens":12,"completion_tokens":3,"total_tokens":15}}\n',
            b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n',
            b'data: [DONE]\n',
        ]

        class Response:
            def __enter__(self): return self
            def __exit__(self, *_): return False
            def __iter__(self): return iter(lines)

        client = CloudLLM("https://example.invalid/v1", "secret", "model")
        chunks = []
        with patch.dict(sys.modules, {"openai": None}), patch("llm_cloud.urllib.request.urlopen", return_value=Response()) as open_url:
            with track_turn_usage() as usage:
                async for chunk in client.stream_chat("hello"):
                    chunks.append(chunk)
        self.assertEqual(chunks, ["hi"])
        self.assertEqual({key: usage[key] for key in ("calls", "prompt_tokens", "completion_tokens", "total_tokens")},
                         {"calls": 1, "prompt_tokens": 12,
                          "completion_tokens": 3, "total_tokens": 15})
        self.assertEqual(usage["provider_attempts"], 1)
        self.assertEqual(usage["provider_successes"], 1)
        request = open_url.call_args.args[0]
        payload = json.loads(request.data)
        self.assertEqual(payload["stream_options"], {"include_usage": True})


if __name__ == "__main__":
    unittest.main()
