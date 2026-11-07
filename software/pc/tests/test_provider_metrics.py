import asyncio
import json
import sys
import threading
import types
import unittest
import urllib.error
from unittest.mock import patch

from agent_brain import AgentLLMClient
from llm_cloud import (CloudLLM, PROVIDER_ATTEMPTS, USAGE_TOTALS, finish_provider_attempt,
                       record_usage, reset_usage, start_provider_attempt, track_turn_usage)


class _Response:
    status = 200

    def __init__(self, data):
        self.data = data

    def __enter__(self): return self
    def __exit__(self, *_): return False
    def __iter__(self): return iter(self.data)
    def read(self): return self.data


class ProviderMetricsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        reset_usage()

    async def test_urllib_stream_deduplicates_usage_and_records_timings(self):
        usage = {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3}
        lines = [
            b'data: {"choices":[{"delta":{"content":"hi"}}]}\n',
            ("data: " + json.dumps({"choices": [], "usage": usage}) + "\n").encode(),
            ("data: " + json.dumps({"choices": [], "usage": usage}) + "\n").encode(),
            b"data: [DONE]\n",
        ]
        with patch.dict(sys.modules, {"openai": None}), patch("llm_cloud.urllib.request.urlopen", return_value=_Response(lines)):
            with track_turn_usage() as turn:
                result = [part async for part in CloudLLM("https://unit", "secret", "m").stream_chat("hello")]
        self.assertEqual(result, ["hi"])
        self.assertEqual(turn["calls"], 1)
        self.assertEqual(turn["provider_attempts"], 1)
        self.assertEqual(turn["provider_successes"], 1)
        self.assertEqual(turn["provider_usage_known"], 1)
        row = PROVIDER_ATTEMPTS[-1]
        self.assertEqual(row["transport"], "urllib")
        self.assertEqual(row["outcome"], "success")
        self.assertIsNotNone(row["response_headers_ms"])
        self.assertIsNotNone(row["first_content_ms"])
        self.assertIsNotNone(row["duration_ms"])
        self.assertNotIn("secret", repr(row))

    async def test_sdk_stream_disables_implicit_retry_and_records_unknown_usage(self):
        captured = {}

        class Stream:
            response = types.SimpleNamespace(status_code=200)
            def __aiter__(self):
                async def gen():
                    yield types.SimpleNamespace(usage=None, choices=[types.SimpleNamespace(
                        finish_reason="stop", delta=types.SimpleNamespace(content="ok"))])
                return gen()

        class Completions:
            async def create(self, **kwargs):
                captured["kwargs"] = kwargs
                return Stream()

        class Client:
            def __init__(self, **kwargs): captured["client"] = kwargs; self.chat = types.SimpleNamespace(completions=Completions())

        fake = types.ModuleType("openai")
        fake.AsyncOpenAI = Client
        with patch.dict(sys.modules, {"openai": fake}):
            with track_turn_usage() as turn:
                result = [part async for part in CloudLLM("https://unit", "key", "m").stream_chat("hello")]
        self.assertEqual(result, ["ok"])
        self.assertEqual(captured["client"]["max_retries"], 0)
        self.assertEqual(turn["provider_attempts"], 1)
        self.assertEqual(turn["provider_usage_unknown"], 1)
        self.assertIsNotNone(PROVIDER_ATTEMPTS[-1]["first_content_ms"])

    def test_agent_empty_response_retry_is_two_attempts(self):
        calls = []

        class Completions:
            attempt = 0
            def create(self, **kwargs):
                self.attempt += 1
                calls.append(kwargs)
                content = None if self.attempt == 1 else "done"
                response = types.SimpleNamespace(usage=None, _response=None,
                    choices=[types.SimpleNamespace(message=types.SimpleNamespace(content=content, tool_calls=[]))])
                return response

        class Client:
            def __init__(self, **kwargs): calls.append(("client", kwargs)); self.chat = types.SimpleNamespace(completions=Completions())

        fake = types.ModuleType("openai")
        fake.OpenAI = Client
        with patch.dict(sys.modules, {"openai": fake}):
            with track_turn_usage() as turn:
                result = AgentLLMClient("https://unit", "secret", "m").complete([])
        self.assertEqual(result["content"], "done")
        self.assertEqual(turn["provider_attempts"], 2)
        self.assertEqual(turn["provider_successes"], 2)
        self.assertEqual(calls[0][1]["max_retries"], 0)
        self.assertEqual([row["transport"] for row in list(PROVIDER_ATTEMPTS)], ["openai_sdk", "openai_sdk"])

    def test_agent_typeerror_is_local_failure(self):
        class Client:
            def __init__(self, **kwargs): pass
            class chat:
                class completions:
                    @staticmethod
                    def create(**kwargs): raise TypeError("bad local arguments")

        fake = types.ModuleType("openai")
        fake.OpenAI = Client
        with patch.dict(sys.modules, {"openai": fake}):
            with track_turn_usage() as turn:
                with self.assertRaises(Exception):
                    AgentLLMClient("https://unit", "secret", "m").complete([])
        self.assertEqual(turn["provider_attempts"], 0)
        self.assertEqual(turn["provider_local_failures"], 1)
        self.assertEqual(PROVIDER_ATTEMPTS[-1]["outcome"], "local_failure")
        self.assertIsNone(PROVIDER_ATTEMPTS[-1]["response_headers_ms"])

    def test_agent_urllib_records_headers_and_unknown_usage(self):
        payload = json.dumps({"choices": [{"message": {"role": "assistant", "content": "hello"}}]}).encode()
        with patch.dict(sys.modules, {"openai": None}), patch("agent_brain.urllib.request.urlopen", return_value=_Response(payload)):
            with track_turn_usage() as turn:
                result = AgentLLMClient("https://unit", "secret", "m")._complete_urllib([], None)
        self.assertEqual(result["content"], "hello")
        self.assertEqual(turn["provider_attempts"], 1)
        self.assertEqual(turn["provider_usage_unknown"], 1)
        self.assertEqual(PROVIDER_ATTEMPTS[-1]["transport"], "urllib")
        self.assertIsNotNone(PROVIDER_ATTEMPTS[-1]["response_headers_ms"])
        self.assertIsNotNone(PROVIDER_ATTEMPTS[-1]["first_content_ms"])

    async def test_urllib_partial_usage_then_full_and_duplicate_counts_once(self):
        usage = {"prompt_tokens": 7, "completion_tokens": 2, "total_tokens": 9}
        events = [
            {"choices": [], "usage": {}},
            {"choices": [], "usage": {"prompt_tokens": 7}},
            {"choices": [], "usage": usage},
            {"choices": [], "usage": usage},
        ]
        lines = [("data: " + json.dumps(event) + "\n").encode() for event in events]
        lines.append(b"data: [DONE]\n")
        with patch.dict(sys.modules, {"openai": None}), patch(
            "llm_cloud.urllib.request.urlopen", return_value=_Response(lines)
        ):
            with track_turn_usage() as turn:
                [part async for part in CloudLLM("https://unit", "secret", "m").stream_chat("hello")]
        self.assertEqual(turn["calls"], 1)
        self.assertEqual(turn["provider_usage_known"], 1)
        self.assertEqual(USAGE_TOTALS["prompt_tokens"], 7)
        self.assertEqual(USAGE_TOTALS["total_tokens"], 9)
        self.assertEqual(PROVIDER_ATTEMPTS[-1]["usage_state"], "known")

    async def test_sdk_partial_usage_then_full_and_duplicate_counts_once(self):
        usage = types.SimpleNamespace(prompt_tokens=4, completion_tokens=3, total_tokens=7)

        class Stream:
            response = types.SimpleNamespace(status_code=200)
            def __aiter__(self):
                async def gen():
                    partial_empty = types.SimpleNamespace(prompt_tokens=None, completion_tokens=None, total_tokens=None)
                    partial = types.SimpleNamespace(prompt_tokens=4, completion_tokens=None, total_tokens=None)
                    for item in (partial_empty, partial, usage, usage):
                        yield types.SimpleNamespace(usage=item, choices=[])
                return gen()

        class Completions:
            async def create(self, **kwargs): return Stream()

        class Client:
            def __init__(self, **kwargs): self.chat = types.SimpleNamespace(completions=Completions())

        fake = types.ModuleType("openai")
        fake.AsyncOpenAI = Client
        with patch.dict(sys.modules, {"openai": fake}):
            with track_turn_usage() as turn:
                [part async for part in CloudLLM("https://unit", "secret", "m").stream_chat("hello")]
        self.assertEqual(turn["calls"], 1)
        self.assertEqual(turn["provider_usage_known"], 1)
        self.assertEqual(USAGE_TOTALS["total_tokens"], 7)

    async def test_incomplete_usage_is_retained_without_counting_a_call(self):
        lines = [
            b'data: {"choices":[],"usage":{}}\n',
            b'data: {"choices":[],"usage":{"prompt_tokens":6}}\n',
            b"data: [DONE]\n",
        ]
        with patch.dict(sys.modules, {"openai": None}), patch(
            "llm_cloud.urllib.request.urlopen", return_value=_Response(lines)
        ):
            with track_turn_usage() as turn:
                [part async for part in CloudLLM("https://unit", "secret", "m").stream_chat("hello")]
        row = PROVIDER_ATTEMPTS[-1]
        self.assertEqual(turn["calls"], 0)
        self.assertEqual(turn["provider_usage_unknown"], 1)
        self.assertEqual(row["usage_state"], "unknown")
        self.assertEqual(row["usage_partial"], {"prompt_tokens": 6})

    async def test_cancelled_stream_is_recorded_as_failed_unknown(self):
        entered = asyncio.Event()

        class Stream:
            async def __aiter__(self):
                yield types.SimpleNamespace(usage=None, choices=[types.SimpleNamespace(
                    finish_reason=None, delta=types.SimpleNamespace(content="first"))])
                entered.set()
                await asyncio.Event().wait()

        class Completions:
            async def create(self, **kwargs): return Stream()

        class Client:
            def __init__(self, **kwargs): self.chat = types.SimpleNamespace(completions=Completions())

        fake = types.ModuleType("openai")
        fake.AsyncOpenAI = Client
        with patch.dict(sys.modules, {"openai": fake}):
            async def collect():
                async for _ in CloudLLM("https://unit", "secret", "m").stream_chat("hello"):
                    pass
            task = asyncio.create_task(collect())
            await entered.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(PROVIDER_ATTEMPTS[-1]["outcome"], "failure")
        self.assertEqual(PROVIDER_ATTEMPTS[-1]["usage_state"], "unknown")
        self.assertIsNotNone(PROVIDER_ATTEMPTS[-1]["first_content_ms"])

    async def test_sdk_typeerror_after_stream_response_is_http_failure(self):
        class Stream:
            def __aiter__(self):
                async def gen():
                    raise TypeError("bad streamed chunk")
                    yield None
                return gen()

        class Completions:
            async def create(self, **kwargs): return Stream()

        class Client:
            def __init__(self, **kwargs): self.chat = types.SimpleNamespace(completions=Completions())

        fake = types.ModuleType("openai")
        fake.AsyncOpenAI = Client
        with patch.dict(sys.modules, {"openai": fake}):
            with track_turn_usage() as turn:
                with self.assertRaises(Exception):
                    [part async for part in CloudLLM("https://unit", "secret", "m").stream_chat("hello")]
        self.assertEqual(turn["provider_attempts"], 1)
        self.assertEqual(turn["provider_failures"], 1)
        self.assertEqual(turn["provider_local_failures"], 0)
        self.assertEqual(PROVIDER_ATTEMPTS[-1]["outcome"], "failure")

    def test_agent_urllib_typeerror_after_headers_is_http_failure(self):
        with patch("agent_brain.urllib.request.urlopen", return_value=_Response(b"{}")), \
             patch("agent_brain.json.loads", side_effect=TypeError("bad decoded payload")):
            with track_turn_usage() as turn:
                with self.assertRaises(Exception):
                    AgentLLMClient("https://unit", "secret", "m")._complete_urllib([], None)
        self.assertEqual(turn["provider_attempts"], 1)
        self.assertEqual(turn["provider_failures"], 1)
        self.assertEqual(PROVIDER_ATTEMPTS[-1]["outcome"], "failure")

    def test_turn_context_and_global_attempt_buffer_are_isolated_and_bounded(self):
        record_usage({"prompt_tokens": 1, "completion_tokens": 0, "total_tokens": 1})
        with track_turn_usage() as first:
            first["test_marker"] = 1
            record_usage({"prompt_tokens": 2, "completion_tokens": 0, "total_tokens": 2})
        with track_turn_usage() as second:
            record_usage({"prompt_tokens": 3, "completion_tokens": 0, "total_tokens": 3})
        self.assertEqual(first["calls"], 1)
        self.assertEqual(second["calls"], 1)
        self.assertNotIn("test_marker", second)
        for _ in range(520):
            attempt = start_provider_attempt("unit")
            finish_provider_attempt(attempt, "success")
        self.assertEqual(PROVIDER_ATTEMPTS.maxlen, 500)
        self.assertLessEqual(len(PROVIDER_ATTEMPTS), 500)

    async def test_concurrent_turn_contexts_keep_attempt_counts_separate(self):
        gate = asyncio.Event()
        ready = 0
        async def run_turn(name):
            nonlocal ready
            with track_turn_usage() as turn:
                attempt = start_provider_attempt(name)
                ready += 1
                if ready == 2:
                    gate.set()
                await gate.wait()
                finish_provider_attempt(attempt, "success")
                return turn
        left, right = await asyncio.gather(run_turn("left"), run_turn("right"))
        self.assertEqual(left["provider_attempts"], 1)
        self.assertEqual(right["provider_attempts"], 1)
        self.assertEqual(left["provider_successes"], 1)
        self.assertEqual(right["provider_successes"], 1)

    def test_worker_thread_updates_global_totals_without_leaking_into_turn(self):
        with track_turn_usage() as turn:
            worker = threading.Thread(target=record_usage, args=({
                "prompt_tokens": 5, "completion_tokens": 1, "total_tokens": 6,
            },))
            worker.start()
            worker.join()
        self.assertEqual(turn["calls"], 0)
        self.assertEqual(USAGE_TOTALS["calls"], 1)
        self.assertEqual(USAGE_TOTALS["total_tokens"], 6)

    async def test_urllib_http_error_is_failed_with_status_and_unknown_usage(self):
        error = urllib.error.HTTPError("https://unit", 503, "unavailable", {}, None)
        with patch.dict(sys.modules, {"openai": None}), patch("llm_cloud.urllib.request.urlopen", side_effect=error):
            with track_turn_usage() as turn:
                with self.assertRaises(Exception):
                    [part async for part in CloudLLM("https://unit", "secret", "m").stream_chat("hello")]
        self.assertEqual(turn["provider_failures"], 1)
        row = PROVIDER_ATTEMPTS[-1]
        self.assertEqual(row["outcome"], "failure")
        self.assertEqual(row["http_status"], 503)
        self.assertEqual(row["usage_state"], "unknown")
        self.assertIsNotNone(row["response_headers_ms"])
        error.close()


if __name__ == "__main__":
    unittest.main()
