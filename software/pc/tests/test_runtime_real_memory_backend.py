"""Synthetic SQLite contract probe for final-r1 AgentRuntime wiring.

The source proposal is supplied only via PYTHONPATH by safe_test_runner.
Every database is created under unittest's temporary directory.
"""
from __future__ import annotations

import os
import tempfile
import unittest

from agent_memory import AgentMemoryBackend
from agent_runtime import AgentRuntime
from memory_store import MemoryStore


NEEDLE = "zircon cobalt thermos"
MEMORY_TEXT = "Synthetic preference: the zircon cobalt thermos is stored on shelf seven."


class RuntimeRealMemoryBackendContract(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="root-memory-contract-")
        self.db_path = os.path.join(self._tmp.name, "synthetic.sqlite")

        seed = MemoryStore(self.db_path)
        seed.create_index("contract", "Synthetic contract", "Temporary test index")
        seed.create_memory(
            "contract",
            title="Synthetic container location",
            keywords=NEEDLE,
            reply_text=MEMORY_TEXT,
            notes=MEMORY_TEXT,
        )
        seed.close()

        self.memory = AgentMemoryBackend(
            self.db_path,
            keyword_index_path=os.path.join(self._tmp.name, "keyword.sqlite"),
            fact_index_path=os.path.join(self._tmp.name, "facts.sqlite"),
        )
        self.memory.initialize()
        self.memory.migrate()
        self.runtime = AgentRuntime(memory=self.memory)
        self.binding = self.runtime.start_session(
            epoch=1, connection_generation=1, token="synthetic-contract-session"
        )

    def tearDown(self) -> None:
        try:
            self.runtime.close(timeout=2.0)
        finally:
            self._tmp.cleanup()

    def _direct_backend_retrieve(self):
        return self.memory.retrieve(
            NEEDLE,
            session_token=self.binding.token,
            turn_index=0,
            mode="passive",
        )

    def test_real_backend_seed_is_retrievable(self) -> None:
        result = self._direct_backend_retrieve()
        self.assertTrue(any(MEMORY_TEXT in item.text for item in result.items))

    def test_runtime_retrieve_for_turn_reaches_real_backend(self) -> None:
        result = self.runtime.retrieve_for_turn(NEEDLE, turn_index=1)
        self.assertIn(MEMORY_TEXT, result.get("text", ""))

    def test_context_regions_without_query_uses_existing_backend_context(self) -> None:
        # Populate the real backend's independent retrieval region first.
        direct = self._direct_backend_retrieve()
        self.assertTrue(direct.items)
        regions = self.runtime.context_regions(turn_index=1)
        self.assertIn(MEMORY_TEXT, regions["retrieval"].get("text", ""))

    def test_runtime_completed_turn_advances_backend_counter(self) -> None:
        result = self.runtime.on_turn_complete(
            user_text="Synthetic user turn", reply_text="Synthetic assistant turn"
        )
        self.assertTrue(result.get("accepted"))
        counters = self.memory.status().get("counters", {})
        self.assertEqual(counters.get("turns_completed"), 1)
        snapshot = self.memory.context_snapshot(self.binding.token, 1)
        self.assertEqual(snapshot.get("window_turns"), 1)
        snapshot = self.memory.context_snapshot(self.binding.token, 1)
        self.assertEqual(snapshot.get("window_turns"), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
