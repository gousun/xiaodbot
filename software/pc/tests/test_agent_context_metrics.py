"""Content-free Agent history metrics are surfaced by the pipeline."""
from __future__ import annotations

import os
import tempfile
import time
import unittest

from laya_client import RouteResult
from memory_store import MemoryStore
from pipeline import ProcessingPipeline


CONTEXT = {
    "history_input_messages": 12,
    "history_input_chars": 345,
    "history_included_messages": 4,
    "history_included_chars": 100,
    "history_omitted_messages": 8,
    "history_omitted_chars": 245,
    "history_omitted": True,
}


class FakeLaya:
    def route_text(self, text, store, config=None):
        return RouteResult(hit=False, path=None, memory=None, confidence=0.0,
                           need_agent=False, trace=[], reason="miss")


class FakeReply:
    def generate_with_fallback(self, text, memory=None, *, history=None,
                               context_summary="", persona=""):
        return "收到", False


class FakeAgent:
    def __init__(self, metadata_marker=True, result_metadata=None):
        self.metadata_marker = metadata_marker
        self.result_metadata = CONTEXT if result_metadata is None else result_metadata

    def handle_miss(self, text, *, history=None):
        result = {"reply_text": "agent reply", "action": None}
        if self.metadata_marker:
            result["context_metrics"] = self.result_metadata
        return result


class AgentContextMetricsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = MemoryStore(os.path.join(self.tmp.name, "memory.db"))

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def make_pipeline(self, agent, *, reply_first=False):
        return ProcessingPipeline(
            self.store, laya=FakeLaya(), reply=FakeReply(), agent=agent,
            config={"pipeline": {"action_templates_enabled": False,
                                 "reply_first": reply_first}},
        )

    def test_sync_result_surfaces_only_valid_content_free_metrics(self):
        hostile = {**CONTEXT, "history_input_chars": "original prompt",
                   "history_included_chars": -1, "extra": "private text",
                   "history_omitted_chars": True}
        result = self.make_pipeline(FakeAgent(result_metadata=hostile)).process(
            "opaque input", force_agent=True)
        self.assertNotIn("agent_context", result.metrics)

        safe = {**CONTEXT, "private_text": "must not escape", "raw_history": ["secret"]}
        result = self.make_pipeline(FakeAgent(result_metadata=safe)).process(
            "opaque input", force_agent=True)
        self.assertEqual(result.metrics["agent_context"], CONTEXT)

    def test_sync_no_metadata_remains_compatible(self):
        result = self.make_pipeline(FakeAgent(metadata_marker=False)).process(
            "opaque input", force_agent=True)
        self.assertNotIn("agent_context", result.metrics)

    def test_background_complete_event_includes_sanitized_metrics(self):
        events = []
        pipeline = self.make_pipeline(FakeAgent(result_metadata={
            **CONTEXT, "arbitrary": "private",
        }), reply_first=True)
        result = pipeline.process("hello there", emit=lambda kind, data: events.append((kind, data)))
        self.assertTrue(result.package["action_pending"])
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and not any(k == "action.complete" for k, _ in events):
            time.sleep(0.005)
        pipeline._bg_threads[0].join(1)
        complete = next(data for kind, data in events if kind == "action.complete")
        self.assertEqual(complete["agent_context"], CONTEXT)
        self.assertNotIn("arbitrary", complete["agent_context"])
        self.assertNotIn("private", str(complete))

    def test_background_no_metadata_omits_optional_metrics(self):
        events = []
        pipeline = self.make_pipeline(FakeAgent(metadata_marker=False), reply_first=True)
        pipeline.process("hello there", emit=lambda kind, data: events.append((kind, data)))
        pipeline._bg_threads[0].join(2)
        complete = next(data for kind, data in events if kind == "action.complete")
        self.assertNotIn("agent_context", complete)


if __name__ == "__main__":
    unittest.main()
