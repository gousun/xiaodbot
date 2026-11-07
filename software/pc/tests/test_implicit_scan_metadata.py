"""Draft regression: real wrapper + real pipeline + temp MemoryStore; no API."""
from __future__ import annotations

import os
import tempfile
import unittest
from unittest.mock import Mock

from agent_brain import AgentBrain
from memory_store import MemoryStore
from pipeline import ProcessingPipeline


class ImplicitMetadataThroughWrapperTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = MemoryStore(os.path.join(self.temp.name, "facts.sqlite3"))
        for i in range(6):
            self.store.append_turn("user" if i % 2 == 0 else "assistant", f"synthetic turn {i}")

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def make_pipeline(self, result):
        # Real AgentBrain.extract_implicit_facts is retained. Only its run()
        # boundary is fake so the regression exercises the metadata adapter.
        brain = AgentBrain(self.store, client=Mock())
        brain.run = Mock(return_value=result)
        pipeline = ProcessingPipeline(
            self.store, agent=brain,
            config={"agent": {"implicit_fact_scan": True, "implicit_fact_min_turns": 6}},
        )
        return brain, pipeline

    def partial_result(self, **metadata):
        return {
            "changes": [{"op": "remember", "target": "memory:synthetic"}],
            "summary": "one synthetic fact saved",
            "steps": 6,
            "steps_exhausted": False,
            **metadata,
        }

    def test_steps_exhausted_metadata_survives_wrapper_and_blocks_watermark(self):
        brain, pipeline = self.make_pipeline(self.partial_result(steps_exhausted=True))
        pipeline._maybe_scan_implicit_facts()
        self.assertEqual(self.store.get_fact_scan()["scanned_until"], 0)
        # Exercise wrapper output independently after verifying pipeline gating.
        result = brain.extract_implicit_facts([{"role": "user", "content": "synthetic"}])
        self.assertEqual(result["created"], 1)  # partial changes remain reportable
        self.assertTrue(result["steps_exhausted"])

    def test_error_and_cancel_metadata_survive_wrapper_and_block_watermark(self):
        cases = [
            {"error": "synthetic failure"},
            {"cancelled": True, "status": "cancelled"},
            {"complete": False, "partial": True, "status": "partial"},
        ]
        for metadata in cases:
            with self.subTest(metadata=metadata):
                # Isolate store/watermark per scenario while using the real
                # AgentBrain wrapper and real ProcessingPipeline.
                self.store.set_fact_scan(0)
                brain, pipeline = self.make_pipeline(self.partial_result(**metadata))
                pipeline._maybe_scan_implicit_facts()
                self.assertEqual(self.store.get_fact_scan()["scanned_until"], 0)
                result = brain.extract_implicit_facts([{"role": "user", "content": "synthetic"}])
                for key, value in metadata.items():
                    self.assertEqual(result.get(key), value)

    def test_complete_result_advances_watermark(self):
        brain, pipeline = self.make_pipeline(self.partial_result())
        # Store rows are submitted by Pipeline; this calls real wrapper there.
        pipeline._maybe_scan_implicit_facts()
        self.assertEqual(self.store.get_fact_scan()["scanned_until"], 6)


if __name__ == "__main__":
    unittest.main()
