from __future__ import annotations

import json
import re
import sqlite3
import tempfile
import unittest
from pathlib import Path

from agent_memory import AgentMemoryBackend
from device_ports import StoreConversationLog
from local_memory_maintenance import LocalMemoryMaintenance


USER_TEXT = "我喜欢把琥珀色合成星杯放在书桌左侧。"
QUERY = "琥珀色合成星杯"


def _query_db(db_path: Path, sql: str, params=()):
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(sql, params).fetchone()
    finally:
        conn.close()


class FirstMemoryEmptyStoreChainTests(unittest.TestCase):
    def test_first_memory_from_real_turn_is_committed_and_retrievable(self):
        with tempfile.TemporaryDirectory(prefix="fresh-first-memory-") as tmp:
            db_path = Path(tmp) / "fresh" / "memory.sqlite"
            db_path.parent.mkdir()
            backend = AgentMemoryBackend(
                str(db_path),
                keyword_index_path=str(Path(tmp) / "keyword.sqlite"),
                fact_index_path=str(Path(tmp) / "facts.sqlite"),
            )
            maintenance = None
            try:
                backend.initialize()
                backend.migrate()
                self.assertEqual(_query_db(db_path, "SELECT COUNT(*) FROM memory")[0], 0)
                self.assertEqual(_query_db(db_path, "SELECT COUNT(*) FROM index_node")[0], 0)

                log = StoreConversationLog(backend.store)
                written = log.write_turn(
                    key="synthetic-turn-1", user_text=USER_TEXT,
                    reply_text="好的，我记下了。",
                )
                user_row_id = written.get("user_row_id")
                self.assertIsInstance(user_row_id, int)
                self.assertGreater(user_row_id, 0)
                row = _query_db(
                    db_path, "SELECT role, text FROM conversation WHERE id = ?", (user_row_id,)
                )
                self.assertEqual(row, ("user", USER_TEXT))
                self.assertEqual(_query_db(db_path, "SELECT COUNT(*) FROM memory")[0], 0)

                prompts = []

                def synthetic_completion(prompt, **_kwargs):
                    prompts.append(prompt)
                    revision_match = re.search(r"CURRENT_REVISION=(\d+)", prompt)
                    turn_match = re.search(r"当前真实turn_id=(\d+)", prompt)
                    if not revision_match or not turn_match:
                        raise AssertionError("maintenance_prompt_missing_revision_or_turn")
                    prompted_turn = int(turn_match.group(1))
                    if prompted_turn != user_row_id:
                        raise AssertionError("maintenance_prompt_used_wrong_source_row")
                    return json.dumps({
                        "action": "add",
                        "base_revision": int(revision_match.group(1)),
                        "source_turn_ids": [user_row_id],
                        "evidence": [{"turn_id": user_row_id, "text": USER_TEXT}],
                        "fields": {
                            "title": QUERY,
                            "keywords": "琥珀色合成星杯,书桌左侧",
                            "reply_text": "",
                            "notes": "",
                        },
                        "reason": "synthetic_test",
                    }, ensure_ascii=False)

                maintenance = LocalMemoryMaintenance(
                    str(db_path), completion=synthetic_completion,
                    index_path="personal",
                    revision_provider=backend._revision,
                )
                backend.on_session_start("synthetic-session")
                revision_before = backend._revision()
                outcome = maintenance.submit_turn(
                    session_token="synthetic-session", turn_id=user_row_id,
                    user_text=USER_TEXT,
                )
                self.assertTrue(outcome.accepted, outcome.reason)
                self.assertEqual(outcome.reason, "accepted")
                self.assertEqual(outcome.memory_id, 1)
                self.assertEqual(outcome.revision, backend._revision())
                self.assertEqual(len(prompts), 1)

                memory = _query_db(
                    db_path,
                    "SELECT id, index_path, title, keywords FROM memory WHERE id = ?",
                    (outcome.memory_id,),
                )
                self.assertIsNotNone(memory)
                self.assertEqual(memory[1], "personal")
                self.assertEqual(_query_db(
                    db_path, "SELECT COUNT(*) FROM index_node WHERE path = 'personal'"
                )[0], 0)
                proposal = _query_db(
                    db_path,
                    "SELECT status, base_revision, result_revision, source_turn_ids"
                    " FROM memory_proposal WHERE id = ?", (outcome.proposal_id,),
                )
                self.assertEqual(proposal[0], "applied")
                self.assertEqual(proposal[1], revision_before)
                self.assertEqual(proposal[2], outcome.revision)
                self.assertIn(user_row_id, json.loads(proposal[3]))
                self.assertGreater(outcome.revision, revision_before)
                provenance = _query_db(
                    db_path,
                    "SELECT turn_id, role, evidence_text FROM memory_provenance",
                )
                self.assertEqual(provenance, (user_row_id, "user", USER_TEXT))

                backend.on_session_start("synthetic-retrieval-session")
                found = backend.retrieve(
                    QUERY, session_token="synthetic-retrieval-session",
                    turn_index=1, mode="active",
                )
                self.assertTrue(
                    any(QUERY in item.text for item in found.items),
                    "first committed memory was not retrievable",
                )
                self.assertEqual(found.revision, outcome.revision)
            finally:
                if maintenance is not None:
                    maintenance.close(timeout=2.0)
                backend.close(timeout=2.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
