import os
import tempfile
import time
import threading
import sys
import types
import json
from unittest.mock import mock_open
import unittest
from unittest.mock import patch

from agent_brain import AgentBrain, AgentLLMClient, _bounded_history, _bounded_history_config
from memory_store import MemoryStore
from llm_cloud import track_turn_usage


class _Client:
    def __init__(self, response=None):
        self.response = response or {"content": "ok", "tool_calls": []}
        self.timeout = 17
        self.messages = None

    def complete(self, messages, tools=None):
        self.messages = messages
        return self.response


class AgentBudgetTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = MemoryStore(os.path.join(self.temp.name, "memory.db"))

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def test_history_suffix_message_and_character_budget_and_orphan_assistant(self):
        history = [
            {"role": "user", "content": "old-user"},
            {"role": "assistant", "content": "old-answer"},
            {"role": "user", "content": "recent-user"},
            {"role": "assistant", "content": "recent-answer"},
        ]
        kept, metrics = _bounded_history(history, 3, 24)
        self.assertEqual(kept, [("user", "recent-user"), ("assistant", "recent-answer")])
        self.assertEqual(metrics["history_omitted_messages"], 2)
        self.assertTrue(metrics["history_omitted"])
        kept, _ = _bounded_history(history[1:], 1, 30)
        self.assertEqual(kept, [])
        kept, _ = _bounded_history([{"role": "assistant", "content": "a"},
                                    {"role": "assistant", "content": "b"},
                                    {"role": "user", "content": "u"}], 3, 10)
        self.assertEqual(kept, [("user", "u")])

    def test_current_text_and_context_are_not_history_budgeted(self):
        client = _Client()
        brain = AgentBrain(self.store, client=client, config={"agent": {"history_max_chars": 2}})
        long_current = "now" * 100
        brain.run(long_current, context={"detail": "context" * 50}, history=[{"role": "user", "content": "old"}])
        user = next(m["content"] for m in client.messages if m["role"] == "user")
        self.assertIn(long_current, user)
        self.assertIn("context" * 50, user)
        self.assertEqual(client.timeout, 17)

    def test_history_config_invalid_safe_default_and_clamp(self):
        self.assertEqual(_bounded_history_config({"agent": {"history_max_messages": "nope", "history_max_chars": None}}), (12, 12000))
        self.assertEqual(_bounded_history_config({"agent": {"history_max_chars": float("nan")}}), (12, 12000))
        self.assertEqual(_bounded_history_config({"agent": {"history_max_chars": float("inf")}}), (12, 12000))
        self.assertEqual(_bounded_history_config({"agent": {"history_max_messages": 10000, "history_max_chars": -1}}), (100, 1))
        with patch("builtins.open", mock_open(read_data=json.dumps({"agent": {
                "history_max_messages": 7, "history_max_chars": 321}}))):
            self.assertEqual(_bounded_history_config(None), (7, 321))

    def test_brain_rejects_late_content_and_restores_timeout(self):
        class Late(_Client):
            def complete(self, messages, tools=None):
                self.timeout = min(self.timeout, 0.01)
                time.sleep(0.02)
                return {"content": "late", "tool_calls": []}
        client = Late()
        brain = AgentBrain(self.store, client=client)
        with self.assertRaises(TimeoutError):
            brain.run("hello", deadline=time.monotonic() + 0.01)
        self.assertEqual(client.timeout, 17)

    def test_timeout_restored_after_exception_and_next_call(self):
        class Flaky(_Client):
            def __init__(self):
                super().__init__()
                self.calls = 0
                self.deadlines = []
            def complete(self, messages, tools=None, *, deadline=None):
                self.calls += 1
                self.deadlines.append(deadline)
                if self.calls == 1:
                    raise RuntimeError("synthetic failure")
                return {"content": "ok", "tool_calls": []}
        client = Flaky()
        brain = AgentBrain(self.store, client=client)
        with self.assertRaises(RuntimeError):
            brain.run("first", deadline=time.monotonic() + 2)
        self.assertEqual(client.timeout, 17)
        brain.run("second", deadline=time.monotonic() + 2)
        self.assertEqual(client.timeout, 17)
        self.assertEqual(len(client.deadlines), 2)

    def test_partial_control_keyword_signatures_are_supported(self):
        class DeadlineOnly(_Client):
            def complete(self, messages, tools=None, *, deadline=None):
                self.seen = deadline
                return {"content": "ok", "tool_calls": []}
        client = DeadlineOnly()
        deadline = time.monotonic() + 2
        AgentBrain(self.store, client=client).run("hello", deadline=deadline)
        self.assertEqual(client.seen, deadline)

    def test_cancel_or_deadline_before_provider_attempt(self):
        client = AgentLLMClient("https://invalid", "k", "m")
        with patch("agent_brain.urllib.request.urlopen") as urlopen:
            with self.assertRaises(TimeoutError):
                client._complete_urllib([], None, deadline=time.monotonic() - 1)
            urlopen.assert_not_called()

    def test_sdk_empty_retry_is_skipped_after_cancel_and_metrics_remain_correct(self):
        calls = []
        cancel = threading.Event()
        class Completions:
            def create(self, **kwargs):
                calls.append(kwargs)
                cancel.set()
                return types.SimpleNamespace(usage=None, _response=None,
                    choices=[types.SimpleNamespace(message=types.SimpleNamespace(content=None, tool_calls=[]))])
        class OpenAI:
            def __init__(self, **kwargs):
                self.chat = types.SimpleNamespace(completions=Completions())
        fake = types.ModuleType("openai")
        fake.OpenAI = OpenAI
        with patch.dict(sys.modules, {"openai": fake}), track_turn_usage() as usage:
            with self.assertRaises(InterruptedError):
                AgentLLMClient("https://unit", "k", "m").complete([], cancel_event=cancel)
        self.assertEqual(len(calls), 1)
        self.assertEqual(usage["provider_attempts"], 1)

    def test_sdk_retry_passes_decreasing_deadline_timeout(self):
        timeouts = []
        class Completions:
            attempt = 0
            def create(self, **kwargs):
                timeouts.append(kwargs["timeout"])
                self.attempt += 1
                if self.attempt == 1:
                    time.sleep(0.02)
                content = None if self.attempt == 1 else "done"
                return types.SimpleNamespace(usage=None, _response=None,
                    choices=[types.SimpleNamespace(message=types.SimpleNamespace(content=content, tool_calls=[]))])
        class OpenAI:
            def __init__(self, **kwargs): self.chat = types.SimpleNamespace(completions=Completions())
        fake = types.ModuleType("openai")
        fake.OpenAI = OpenAI
        with patch.dict(sys.modules, {"openai": fake}):
            AgentLLMClient("https://unit", "k", "m", timeout=2).complete([], deadline=time.monotonic() + 1)
        self.assertEqual(len(timeouts), 2)
        self.assertLess(timeouts[1], timeouts[0])

    def test_sdk_transport_timeout_records_failure(self):
        class Completions:
            def create(self, **kwargs): raise TimeoutError("socket timed out")
        class OpenAI:
            def __init__(self, **kwargs): self.chat = types.SimpleNamespace(completions=Completions())
        fake = types.ModuleType("openai")
        fake.OpenAI = OpenAI
        with patch.dict(sys.modules, {"openai": fake}), track_turn_usage() as usage:
            with self.assertRaises(TimeoutError):
                AgentLLMClient("https://unit", "k", "m").complete([])
        self.assertEqual(usage["provider_attempts"], 1)
        self.assertEqual(usage["provider_failures"], 1)

    def test_late_urllib_response_records_usage_then_rejects(self):
        payload = json.dumps({"usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
                              "choices": [{"message": {"content": "late"}}]}).encode()
        class Response:
            status = 200
            def __enter__(self): return self
            def __exit__(self, *_): return False
            def read(self): time.sleep(0.03); return payload
        with patch("agent_brain.urllib.request.urlopen", return_value=Response()), \
             patch.dict(sys.modules, {"openai": None}), track_turn_usage() as usage:
            with self.assertRaises(TimeoutError):
                AgentLLMClient("https://unit", "k", "m").complete([], deadline=time.monotonic() + 0.01)
        self.assertEqual(usage["provider_successes"], 1)
        self.assertEqual(usage["prompt_tokens"], 3)

    def test_urllib_timeout_uses_deadline_remaining(self):
        # Use a context manager object with predictable read behavior.
        class Response:
            status = 200
            def __enter__(self): return self
            def __exit__(self, *_): return False
            def read(self): return b'{"choices":[{"message":{"content":"ok"}}]}'
        with patch("agent_brain.urllib.request.urlopen", return_value=Response()) as urlopen:
            client = AgentLLMClient("https://unit", "k", "m", timeout=30)
            client._complete_urllib([], None, deadline=time.monotonic() + 0.5)
        self.assertGreater(urlopen.call_args.kwargs["timeout"], 0)
        self.assertLessEqual(urlopen.call_args.kwargs["timeout"], 0.5)

    def test_implicit_scan_current_payload_is_not_history_truncated(self):
        client = _Client()
        brain = AgentBrain(self.store, client=client, config={"agent": {"history_max_chars": 1}})
        huge = "conversation " * 3000
        brain.extract_implicit_facts([{"role": "user", "content": huge}])
        current = next(m["content"] for m in client.messages if m["role"] == "user")
        self.assertGreaterEqual(current.count("conversation "), 2999)

    def test_waiting_run_cancellation_does_not_start_job(self):
        entered = threading.Event()
        release = threading.Event()
        class Blocking(_Client):
            def complete(self, messages, tools=None):
                entered.set()
                release.wait(2)
                return {"content": "ok", "tool_calls": []}
        brain = AgentBrain(self.store, client=Blocking())
        first = threading.Thread(target=lambda: brain.run("first"))
        first.start()
        self.assertTrue(entered.wait(1))
        before = len(self.store.recent_agent_jobs())
        cancel = threading.Event()
        cancel.set()
        with self.assertRaises(InterruptedError):
            brain.run("second", cancel_event=cancel)
        self.assertEqual(len(self.store.recent_agent_jobs()), before)
        release.set()
        first.join(2)

    def test_waiting_run_deadline_does_not_start_job(self):
        entered = threading.Event()
        release = threading.Event()
        class Blocking(_Client):
            def complete(self, messages, tools=None):
                entered.set()
                release.wait(2)
                return {"content": "ok", "tool_calls": []}
        brain = AgentBrain(self.store, client=Blocking())
        first = threading.Thread(target=lambda: brain.run("first"))
        first.start()
        self.assertTrue(entered.wait(1))
        before = len(self.store.recent_agent_jobs())
        with self.assertRaises(TimeoutError):
            brain.run("second", deadline=time.monotonic() + 0.03)
        self.assertEqual(len(self.store.recent_agent_jobs()), before)
        release.set()
        first.join(2)

    def test_context_metrics_and_tool_message_pairing(self):
        response = {"content": None, "tool_calls": [{"id": "call-finish", "type": "function",
            "function": {"name": "finish", "arguments": json.dumps({"summary": "done", "reply_text": "ok"})}}]}
        client = _Client(response)
        brain = AgentBrain(self.store, client=client, config={"agent": {"history_max_messages": 2}})
        result = brain.run("hello", history=[{"role": "user", "content": "old"},
                                              {"role": "assistant", "content": "older reply"},
                                              {"role": "user", "content": "recent"}])
        metrics = result["context_metrics"]
        self.assertEqual(metrics["history_included_messages"], 1)
        self.assertEqual(metrics["history_omitted_messages"], 2)
        calls = next(m for m in client.messages if m.get("tool_calls"))
        matched = [m for m in client.messages if m.get("role") == "tool" and m.get("tool_call_id") == "call-finish"]
        self.assertEqual(len(matched), 1)
        self.assertTrue(all(isinstance(v, (int, bool)) for v in metrics.values()))


if __name__ == "__main__":
    unittest.main()
