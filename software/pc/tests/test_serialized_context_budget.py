"""Isolated regressions for serialized request and implicit scan limits."""
from __future__ import annotations

import json
import os
import tempfile
import unittest

from agent_brain import AgentBrain
from memory_store import MemoryStore
from pipeline import ProcessingPipeline
from serialized_context_budget import serialized_budget_config, serialized_request_chars


class FakeClient:
    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []

    def complete(self, messages, tools=None):
        self.requests.append((messages, tools))
        return self.responses.pop(0)


def tool_call(name, arguments="{}", call_id="call-1"):
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": arguments}}


class SerializedContextBudgetTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = MemoryStore(os.path.join(self.temp.name, "isolated.sqlite3"))

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def test_strict_config_and_serialized_character_count(self):
        self.assertEqual(serialized_budget_config({"agent": {"serialized_context_max_chars": True}}),
                         (True, 60000, 50000))
        self.assertEqual(serialized_budget_config({"agent": {"serialized_context_max_chars": "nan"}}),
                         (True, 60000, 50000))
        self.assertEqual(serialized_budget_config({"agent": {"context_budget_enabled": False,
                                                               "serialized_context_max_chars": 0}}),
                         (False, 0, 50000))
        self.assertEqual(serialized_request_chars([{"role": "user", "content": "你"}], []),
                         len('{"messages":[{"role":"user","content":"你"}],"tools":[]}'))

    def test_mandatory_content_over_budget_is_rejected_without_provider_call(self):
        client = FakeClient([])
        brain = AgentBrain(self.store, client=client,
                           config={"agent": {"serialized_context_max_chars": 1}})
        result = brain.run("current user evidence")
        self.assertEqual(client.requests, [])
        self.assertTrue(result["partial"])
        self.assertFalse(result["complete"])
        self.assertTrue(result["context_metrics"]["budget_exceeded"])

    def test_invalid_pagination_and_threshold_numbers_return_errors(self):
        brain = AgentBrain(self.store, client=FakeClient([]))
        brain._active_trigger = "manual"
        self.assertIn("error", brain._tool_search_memory({"query": "x", "limit": True}))
        self.assertIn("error", brain._tool_find_similar_memories({"text": "x", "threshold": True}))
        self.assertIn("error", brain._tool_list_index_tree({"offset": float("nan")}))

    def test_search_reads_only_bounded_prefix_and_reports_unknown_total_honestly(self):
        brain = AgentBrain(self.store, client=FakeClient([]))
        seen = []
        brain._store.search_memories = lambda query, limit: seen.append(limit) or [
            {"id": i} for i in range(limit)
        ]
        result = brain._tool_search_memory({"query": "x", "offset": 4, "limit": 3})
        self.assertEqual(seen, [8])
        self.assertIsNone(result["total"])
        self.assertEqual(result["total_lower_bound"], 8)
        self.assertTrue(result["has_more"])
        self.assertEqual(result["next_offset"], 7)

    def test_similar_search_uses_bounded_lookahead_and_default_page_size(self):
        brain = AgentBrain(self.store, client=FakeClient([]))
        seen = []
        brain._store.find_similar_memories = lambda text, **kwargs: (
            seen.append(kwargs["limit"]) or [{"id": i} for i in range(kwargs["limit"])]
        )
        result = brain._tool_find_similar_memories({"text": "x"})
        self.assertEqual(seen, [11])
        self.assertEqual(len(result["candidates"]), 10)
        self.assertEqual(result["total_lower_bound"], 11)
        self.assertTrue(result["has_more"])

    def test_successful_write_stays_in_changes_when_response_is_compacted(self):
        client = FakeClient([
            {"content": None, "tool_calls": [tool_call("remember", '{"title":"x"}') ]},
            {"content": "done", "tool_calls": []},
        ])
        brain = AgentBrain(self.store, client=client)
        brain._handlers["remember"] = lambda args: {
            "ok": True, "memory_id": 12, "detail": "z" * 80000,
        }
        result = brain.run("remember", trigger="miss")
        self.assertEqual(result["changes"], [{"op": "remember", "target": "memory:12"}])
        self.assertTrue(result["context_metrics"]["tool_result_truncated"])
        payload = json.loads(next(m["content"] for m in client.requests[1][0] if m["role"] == "tool"))
        self.assertTrue(payload["result_omitted"])
        self.assertTrue(payload["ok"])

    def test_steps_exhausted_is_not_marked_complete(self):
        client = FakeClient([{"content": None, "tool_calls": [tool_call("search_memory", '{"query":"x"}')]}])
        brain = AgentBrain(self.store, client=client, max_steps=1)
        result = brain.run("search", trigger="manual")
        self.assertTrue(result["steps_exhausted"])
        self.assertFalse(result["complete"])
        self.assertTrue(result["partial"])

    def test_recovered_build_action_error_can_finish_complete(self):
        client = FakeClient([
            {"content": None, "tool_calls": [tool_call(
                "build_action", '{"description":"点头","spec":{"name":"dance","duration_ms":0,"keyframes":[]}}',
                "bad-build")]},
            {"content": None, "tool_calls": [tool_call(
                "build_action", '{"description":"点头","name_hint":"nod"}', "good-build")]},
            {"content": None, "tool_calls": [tool_call("finish", '{"summary":"完成"}', "finish")]},
        ])
        brain = AgentBrain(self.store, client=client)
        result = brain.run("点头")
        self.assertEqual(result["tool_failures"], 1)
        self.assertEqual(result["action"]["name"], "nod")
        self.assertTrue(result["complete"])
        self.assertFalse(result["partial"])

    def test_implicit_scan_unresolved_remember_error_does_not_advance_watermark(self):
        for i in range(6):
            self.store.append_turn("user" if i % 2 == 0 else "assistant", f"turn {i}")
        client = FakeClient([{"content": None, "tool_calls": [
            tool_call("remember", "{}", "bad-remember"),
            tool_call("finish", '{"summary":"无新增"}', "finish"),
        ]}])
        brain = AgentBrain(self.store, client=client)
        pipeline = ProcessingPipeline(
            self.store, agent=brain,
            config={"agent": {"implicit_fact_scan": True, "implicit_fact_min_turns": 6}},
        )
        pipeline._maybe_scan_implicit_facts()
        self.assertEqual(self.store.get_fact_scan()["scanned_until"], 0)
        self.assertEqual(len(client.requests), 1)

    def test_budget_rollback_keeps_single_implicit_scan_call(self):
        client = FakeClient([{"content": None, "tool_calls": [tool_call("finish", '{"summary":"ok"}')]}])
        brain = AgentBrain(self.store, client=client,
                           config={"agent": {"context_budget_enabled": False,
                                              "implicit_scan_batch_max_chars": 20}})
        turns = [{"role": "user", "content": f"turn-{i}-" + "x" * 40} for i in range(4)]
        result = brain.extract_implicit_facts(turns)
        self.assertTrue(result["complete"])
        self.assertEqual(len(client.requests), 1)
        current = next(m["content"] for m in client.requests[0][0] if m["role"] == "user")
        for turn in turns:
            self.assertIn(turn["content"], current)

    def test_partial_later_batch_preserves_earlier_write_count_and_shared_deadline(self):
        brain = AgentBrain(self.store, client=FakeClient([]),
                           config={"agent": {"implicit_scan_batch_max_chars": 30}})
        calls = []
        def fake_run(text, *, trigger, cancel_event, deadline):
            calls.append(deadline)
            if len(calls) == 1:
                return {"changes": [{"op": "remember", "target": "memory:1"}],
                        "summary": "saved", "steps": 1}
            raise RuntimeError("synthetic second-batch failure")
        brain.run = fake_run
        turns = [{"role": "user", "content": f"turn-{i}-" + "x" * 15} for i in range(3)]
        result = brain.extract_implicit_facts(turns)
        self.assertEqual(result["created"], 1)
        self.assertEqual(result["changes"][0]["target"], "memory:1")
        self.assertTrue(result["partial"])
        self.assertEqual(calls[0], calls[1])

    def test_history_is_removed_before_mandatory_content_and_schema(self):
        client = FakeClient([{"content": "ok", "tool_calls": []}])
        brain = AgentBrain(self.store, client=client,
                           config={"agent": {"serialized_context_max_chars": 60000}})
        brain.run("current", history=[{"role": "user", "content": "old" * 30000}])
        messages, tools = client.requests[0]
        self.assertLessEqual(serialized_request_chars(messages, tools), 60000)
        self.assertNotIn("old" * 100, json.dumps(messages, ensure_ascii=False))

    def test_large_list_result_is_paged_structurally_and_request_stays_bounded(self):
        client = FakeClient([
            {"content": None, "tool_calls": [tool_call("search_memory", '{"query":"x"}') ]},
            {"content": "done", "tool_calls": []},
        ])
        brain = AgentBrain(self.store, client=client)
        brain._handlers["search_memory"] = lambda args: {
            "ok": True,
            "memories": [{"id": i, "title": "synthetic" * 80} for i in range(200)],
            "total": 200,
            "offset": 0,
        }
        result = brain.run("search", trigger="manual")
        self.assertTrue(result["context_metrics"]["tool_result_truncated"])
        second_messages, second_tools = client.requests[1]
        self.assertLessEqual(serialized_request_chars(second_messages, second_tools), 60000)
        tool_result = next(m for m in second_messages if m.get("role") == "tool")
        payload = json.loads(tool_result["content"])
        self.assertTrue(payload["truncated"])
        self.assertIsNotNone(payload["next_offset"])
        self.assertLess(len(payload["memories"]), 200)

    def test_all_tool_calls_get_paired_even_when_finish_is_first(self):
        client = FakeClient([{"content": None, "tool_calls": [
            tool_call("finish", '{"summary":"done","reply_text":"ok"}', "finish-1"),
            tool_call("remember", '{"index_path":"user_info/test","title":"must not run"}', "later-2"),
        ]}])
        brain = AgentBrain(self.store, client=client)
        result = brain.run("hello")
        messages = client.requests[0][0]
        assistant = next(m for m in messages if m.get("tool_calls"))
        call_ids = [call["id"] for call in assistant["tool_calls"]]
        result_ids = [m["tool_call_id"] for m in messages if m.get("role") == "tool"]
        self.assertEqual(result_ids, call_ids)
        self.assertFalse(result["memory_created"])

    def test_implicit_scan_splits_only_at_whole_turn_boundaries(self):
        responses = []
        for _ in range(4):
            responses.append({"content": None, "tool_calls": [
                tool_call("finish", '{"summary":"无新增"}', f"finish-{_}")
            ]})
        client = FakeClient(responses)
        brain = AgentBrain(self.store, client=client,
                           config={"agent": {"implicit_scan_batch_max_chars": 70}})
        turns = [{"role": "user", "content": f"evidence-{i}-" + "x" * 45} for i in range(4)]
        result = brain.extract_implicit_facts(turns)
        self.assertTrue(result["complete"])
        self.assertFalse(result["partial"])
        self.assertEqual(len(client.requests), 4)
        evidence = " ".join(m["content"] for messages, _ in client.requests
                            for m in messages if m["role"] == "user")
        for turn in turns:
            self.assertIn(turn["content"], evidence)

    def test_single_oversized_evidence_turn_is_partial_without_model_call(self):
        client = FakeClient([])
        brain = AgentBrain(self.store, client=client,
                           config={"agent": {"implicit_scan_batch_max_chars": 30}})
        result = brain.extract_implicit_facts([{"role": "user", "content": "x" * 100}])
        self.assertTrue(result["partial"])
        self.assertFalse(result["complete"])
        self.assertEqual(client.requests, [])


if __name__ == "__main__":
    unittest.main()
