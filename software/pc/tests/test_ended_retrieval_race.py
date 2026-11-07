from __future__ import annotations

import tempfile
import threading
import unittest
from pathlib import Path

from agent_memory import AgentMemoryBackend
from agent_runtime import AgentRuntime


class EndedRetrievalRaceTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="memory-ended-race-")
        self.backend = AgentMemoryBackend(str(Path(self._tmp.name) / "synthetic.db"))
        self.backend.initialize()
        self.backend.migrate()
        self.runtime = AgentRuntime(memory=self.backend)

    def tearDown(self):
        self.runtime.close()
        self.backend.close()
        self._tmp.cleanup()

    def test_late_old_retrieval_cannot_resurrect_after_new_session_starts(self):
        self.runtime.start_session(epoch=1, connection_generation=4, token="old-session")
        entered = threading.Event()
        release = threading.Event()
        query_count = 0
        original_execute = self.backend._execute_query

        def count_query(*args, **kwargs):
            nonlocal query_count
            query_count += 1
            return original_execute(*args, **kwargs)

        original_retrieve = self.backend.retrieve

        def gated_retrieve(*args, **kwargs):
            entered.set()
            if not release.wait(2.0):
                raise AssertionError("race_gate_timeout")
            return original_retrieve(*args, **kwargs)

        self.backend._execute_query = count_query
        self.backend.retrieve = gated_retrieve
        result_holder = {}
        worker = threading.Thread(
            target=lambda: result_holder.setdefault(
                "result", self.runtime.retrieve_for_turn("synthetic query")
            ),
            daemon=True,
        )
        worker.start()
        self.assertTrue(entered.wait(2.0), "retrieve did not reach deterministic barrier")

        self.runtime.end_session("old-ended")
        self.assertEqual(self.backend.status()["sessions"], 0)
        self.runtime.start_session(epoch=2, connection_generation=5, token="new-session")
        self.assertEqual(self.backend.status()["sessions"], 1)

        release.set()
        worker.join(2.0)
        self.assertFalse(worker.is_alive(), "late retrieval did not finish")
        self.assertEqual(result_holder["result"].get("degraded"), "stale_session")
        self.assertEqual(query_count, 0, "ended session reached the database query")
        self.assertEqual(self.backend.status()["sessions"], 1)
        self.assertNotIn("old-session", self.backend._sessions)
        self.assertIn("new-session", self.backend._sessions)

        # The replacement session remains usable after the stale callback drains.
        self.backend.retrieve = original_retrieve
        fresh = self.backend.retrieve("new synthetic query", session_token="new-session",
                                      turn_index=1, mode="passive")
        self.assertNotEqual(fresh.degradation, "no_session")
        self.assertEqual(query_count, 1)
        self.assertEqual(self.backend.status()["sessions"], 1)

    def test_missing_or_ended_backend_session_is_not_implicit_start(self):
        calls = 0
        original_execute = self.backend._execute_query

        def count_query(*args, **kwargs):
            nonlocal calls
            calls += 1
            return original_execute(*args, **kwargs)

        self.backend._execute_query = count_query
        before = self.backend.status()["counters"]["retrieves"]
        absent = self.backend.retrieve("synthetic query", session_token="never-started",
                                       turn_index=1)
        self.assertEqual(absent.degradation, "no_session")
        self.assertEqual(calls, 0)
        self.assertEqual(self.backend.status()["sessions"], 0)
        self.assertEqual(self.backend.status()["counters"]["retrieves"], before)

        self.backend.on_session_start("ended-session")
        self.backend.on_session_end("ended-session")
        ended = self.backend.retrieve("synthetic query", session_token="ended-session",
                                      turn_index=1)
        self.assertEqual(ended.degradation, "no_session")
        self.assertEqual(calls, 0)
        self.assertEqual(self.backend.status()["sessions"], 0)

    def test_explicitly_started_session_retrieves_normally(self):
        calls = 0
        original_execute = self.backend._execute_query

        def count_query(*args, **kwargs):
            nonlocal calls
            calls += 1
            return original_execute(*args, **kwargs)

        self.backend._execute_query = count_query
        self.backend.on_session_start("active-session")
        result = self.backend.retrieve("synthetic query", session_token="active-session",
                                       turn_index=1)
        self.assertIsNone(result.degradation)
        self.assertEqual(calls, 1)
        self.assertEqual(self.backend.status()["sessions"], 1)


if __name__ == "__main__":
    unittest.main()
