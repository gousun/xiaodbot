import json
import os
import tempfile
import threading
import unittest

from agent_brain import AgentBrain, AgentLLMClient, load_agent_config
from memory_store import MemoryStore


class AgentProfileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = MemoryStore(os.path.join(self.tmp.name, "memory.db"))

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_profiles_limit_tools_and_defaults(self):
        brain = AgentBrain(self.store)
        names = lambda trigger: {t["function"]["name"] for t in brain._tools_for_trigger(trigger)}
        self.assertEqual(names("miss"), {
            "remember", "build_action", "build_expression", "finish",
            "search_memory", "list_index_tree", "update_memory",
        })
        self.assertEqual(brain._allowed_tool_names_for_trigger("miss"), {
            "list_index_tree", "remember", "create_index_node", "create_memory",
            "search_memory", "finish", "build_action", "build_expression", "update_memory",
        })
        self.assertNotIn("merge_memories", brain._allowed_tool_names_for_trigger("miss"))
        self.assertNotIn("delete_memory", brain._allowed_tool_names_for_trigger("miss"))
        self.assertEqual(brain._max_steps, 4)
        self.assertEqual(len(names("implicit_scan")), 2)
        self.assertEqual(load_agent_config({"agent": {"thinking": "disabled"}})["thinking"], "disabled")

    def test_explicit_steps_are_preserved(self):
        brain = AgentBrain(self.store, config={"agent": {"max_steps": 9}})
        self.assertEqual(brain._explicit_max_steps, 9)
        self.assertEqual(brain._max_steps, 9)

    def test_maintenance_default_has_six_steps(self):
        class FakeClient:
            def complete(self, messages, tools=None):
                return {"tool_calls": [], "content": "done"}

        brain = AgentBrain(self.store, client=FakeClient())
        brain.run("maintain", trigger="manual")
        self.assertEqual(brain._max_steps, 6)

    def test_configured_thinking_disabled_reaches_client_factory(self):
        seen = {}

        class FakeClient:
            def __init__(self, **kwargs):
                seen.update(kwargs)
            def complete(self, messages, tools=None):
                return {"tool_calls": [], "content": "ok"}

        brain = AgentBrain(self.store, config={"agent": {"thinking": "disabled"}},
                           client_factory=FakeClient)
        brain.run("hello")
        self.assertEqual(seen["thinking"], "disabled")

    def test_empty_thinking_omits_provider_field(self):
        captured = {}

        class Response:
            def read(self):
                return b'{"choices":[{"message":{"content":"ok"}}]}'
            def __enter__(self): return self
            def __exit__(self, *args): return False

        def fake_urlopen(request, timeout=None):
            captured.update(json.loads(request.data.decode("utf-8")))
            return Response()

        from unittest import mock
        client = AgentLLMClient("http://example", "key", "model", thinking="")
        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            client._complete_urllib([], None)
        self.assertNotIn("thinking", captured)

    def test_urllib_records_only_reported_usage(self):
        from unittest import mock
        from agent_brain import AgentLLMClient

        class Response:
            def __init__(self, body): self.body = body
            def read(self): return json.dumps(self.body).encode()
            def __enter__(self): return self
            def __exit__(self, *args): return False

        usage = {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18}
        payload = {"choices": [{"message": {"content": "ok"}}], "usage": usage}
        client = AgentLLMClient("http://example", "key", "model")
        with mock.patch("urllib.request.urlopen", return_value=Response(payload)), \
                mock.patch("llm_cloud.record_usage") as record:
            client._complete_urllib([], None)
        record.assert_called_once_with(usage)

        payload.pop("usage")
        with mock.patch("urllib.request.urlopen", return_value=Response(payload)), \
                mock.patch("llm_cloud.record_usage") as record:
            client._complete_urllib([], None)
        record.assert_not_called()

    def test_rejected_action_is_removed_from_remembered_memory(self):
        brain = AgentBrain(self.store)
        brain._active_user_text = "不要往前走"
        result = brain._tool_remember({
            "index_path": "motion/forward", "label": "forward", "description": "向前移动",
            "title": "前进", "reply_text": "已处理", "keywords": "前进,往前走", "action": "forward",
        })
        memory = self.store.get_memory(result["memory_id"])
        self.assertIsNone(memory["action"])
        self.assertIn("动作未保存", memory["notes"])
        self.assertEqual(result["action_rejected"], "已停止")

    def test_cancel_before_write_marks_job_failed(self):
        cancel = threading.Event()

        class FakeClient:
            def complete(self, messages, tools=None):
                cancel.set()
                return {"tool_calls": [{"id": "x", "function": {
                    "name": "remember", "arguments": json.dumps({
                        "index_path": "g", "label": "g", "description": "G", "title": "text"
                    })
                }}], "content": None}

        brain = AgentBrain(self.store, client=FakeClient())
        with self.assertRaises(InterruptedError):
            brain.handle_miss("记住内容", cancel_event=cancel)
        self.assertIsNone(self.store.get_index("g"))
        self.assertEqual(self.store.recent_agent_jobs()[0]["status"], "failed")


class AgentMissCompatibilityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = MemoryStore(os.path.join(self.tmp.name, "compat.db"))

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_miss_keeps_legacy_create_memory_execution_with_action_gate(self):
        self.store.create_index("motion", "motion", "synthetic motion index")

        class ScriptedClient:
            def __init__(self):
                self.responses = [
                    {"content": None, "tool_calls": [{
                        "id": "legacy-write", "type": "function",
                        "function": {"name": "create_memory", "arguments": json.dumps({
                            "index_path": "motion", "title": "forward", "keywords": "前进,向前",
                            "reply_text": "已记录", "action": "forward",
                        }, ensure_ascii=False)},
                    }]},
                    {"content": "已记录为文字，不会执行。", "tool_calls": []},
                ]

            def complete(self, messages, tools=None):
                return self.responses.pop(0)

        brain = AgentBrain(self.store, client=ScriptedClient())
        result = brain.run("不要往前走", trigger="miss")
        memory = self.store.get_memory(result["memory_id"])
        self.assertIsNone(result["action"])
        self.assertIsNone(memory["action"])
        self.assertIn("动作未保存", memory["notes"])

    def test_miss_execution_cap_rejects_delete_and_merge_even_if_called_directly(self):
        self.store.create_index("synthetic", "synthetic", "Synthetic test index")
        memory_id = self.store.create_memory("synthetic", "keep me")

        class ScriptedClient:
            def __init__(self, tool_name, args):
                self.responses = [
                    {"content": None, "tool_calls": [{
                        "id": "forbidden", "type": "function",
                        "function": {"name": tool_name, "arguments": json.dumps(args)},
                    }]},
                    {"content": "未执行维护操作。", "tool_calls": []},
                ]

            def complete(self, messages, tools=None):
                return self.responses.pop(0)

        for tool_name, args in (
            ("delete_memory", {"memory_id": memory_id}),
            ("merge_memories", {"keep_id": memory_id, "merge_ids": [memory_id + 1]}),
        ):
            with self.subTest(tool=tool_name):
                brain = AgentBrain(self.store, client=ScriptedClient(tool_name, args))
                result = brain.run("普通请求", trigger="miss")
                self.assertEqual(result["changes"], [])
                self.assertIsNotNone(self.store.get_memory(memory_id))
                self.assertNotIn(tool_name, brain._allowed_tool_names_for_trigger("miss"))


if __name__ == "__main__":
    unittest.main()
