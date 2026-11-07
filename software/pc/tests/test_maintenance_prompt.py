"""R12/H: maintenance prompt completeness, person guard, foreground preemption.

The accepted-commit path needs the original memory schema and is covered by
root's backend suite; these cases pin the *new* final-wiring behaviour: the
prompt really carries the revision/schema/candidates, the model can never bind
a person, the input is bounded, and foreground preemption cancels generation.
"""
from __future__ import annotations

import json
import sys
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

import local_memory_maintenance as lmm  # noqa: E402


VALID_PROPOSAL = {
    "action": "add",
    "base_revision": 7,
    "source_turn_ids": [1],
    "evidence": [{"turn_id": 1, "text": "我喜欢安静"}],
    "fields": {"title": "喜欢安静", "keywords": "安静", "reply_text": "", "notes": ""},
    "reason": "preference",
}


class PromptCapture:
    def __init__(self, response: dict) -> None:
        self.prompts: list[str] = []
        self.response = response

    def __call__(self, prompt, *, max_tokens=0, cancel_event=None, timeout=0.0):
        self.prompts.append(prompt)
        return json.dumps(self.response, ensure_ascii=False)


def make_maint(capture, **kwargs) -> lmm.LocalMemoryMaintenance:
    return lmm.LocalMemoryMaintenance(":memory:", completion=capture, **kwargs)


class MaintenancePromptTests(unittest.TestCase):
    def test_prompt_carries_revision_schema_and_candidates(self) -> None:
        capture = PromptCapture(VALID_PROPOSAL)
        maint = make_maint(capture, revision_provider=lambda: 7,
                           candidate_provider=lambda: [
                               {"id": 12, "title": "旧标题", "keywords": "旧关键词",
                                "notes": "旧事实"}])
        self.addCleanup(maint.close)
        maint.submit_turn(session_token="sess", turn_id=1, user_text="我喜欢安静")
        prompt = capture.prompts[0]
        self.assertIn("CURRENT_REVISION=7", prompt)
        self.assertIn('"id":12', prompt, "real update candidates are provided")
        for field in ("target_memory_id", "source_turn_ids", "evidence",
                      "title", "keywords", "reply_text", "notes"):
            self.assertIn(field, prompt, f"schema field {field} must be explicit")
        self.assertIn("禁止person_id/person_name", prompt)

    def test_no_candidates_means_no_invented_update_id(self) -> None:
        capture = PromptCapture(VALID_PROPOSAL)
        maint = make_maint(capture, revision_provider=lambda: 7,
                           candidate_provider=lambda: [])
        self.addCleanup(maint.close)
        maint.submit_turn(session_token="sess", turn_id=1, user_text="我喜欢安静")
        prompt = capture.prompts[0]
        self.assertIn("[]", prompt, "no candidates are offered")
        self.assertIn("无候选时绝不update", prompt)

    def test_model_supplied_person_binding_is_rejected(self) -> None:
        capture = PromptCapture({**VALID_PROPOSAL, "person_id": "p-99",
                                 "person_name": "李四"})
        maint = make_maint(capture, revision_provider=lambda: 7)
        self.addCleanup(maint.close)
        outcome = maint.submit_turn(session_token="sess", turn_id=1,
                                    user_text="我喜欢安静")
        self.assertFalse(outcome.accepted)
        self.assertEqual(outcome.reason, "untrusted_person_binding")

    def test_long_user_text_is_bounded(self) -> None:
        capture = PromptCapture(VALID_PROPOSAL)
        maint = make_maint(capture, revision_provider=lambda: 7)
        self.addCleanup(maint.close)
        maint.submit_turn(session_token="sess", turn_id=1,
                          user_text="我喜欢安静" * 500)
        prompt = capture.prompts[0]
        self.assertLess(len(prompt), 3000, "the prompt fits a 4096-ctx budget")


def seed_db(path: Path) -> None:
    """Synthetic memory/conversation DB (never a real one)."""
    conn = sqlite3.connect(str(path))
    conn.execute("CREATE TABLE memory (id INTEGER PRIMARY KEY AUTOINCREMENT,"
                 " index_path TEXT NOT NULL, title TEXT NOT NULL,"
                 " keywords TEXT NOT NULL DEFAULT '', reply_text TEXT NOT NULL DEFAULT '',"
                 " action_json TEXT, expression TEXT,"
                 " need_agent INTEGER NOT NULL DEFAULT 0,"
                 " notes TEXT NOT NULL DEFAULT '', hit_count INTEGER NOT NULL DEFAULT 0,"
                 " created_at TEXT NOT NULL, updated_at TEXT NOT NULL)")
    conn.execute("CREATE TABLE conversation (id INTEGER PRIMARY KEY AUTOINCREMENT,"
                 " role TEXT NOT NULL, text TEXT NOT NULL)")
    conn.execute("INSERT INTO conversation(role, text) VALUES('user', ?)",
                 ("我喜欢安静",))
    conn.commit()
    lmm.agent_schema.migrate(conn)
    conn.execute("UPDATE agent_revision SET revision = 7 WHERE id = 1")
    conn.commit()
    conn.close()


class CancelGenerationTests(unittest.TestCase):
    def test_foreground_end_cannot_revive_an_old_generation(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            db = Path(raw) / "synthetic.sqlite3"
            seed_db(db)
            entered = threading.Event()
            release = threading.Event()

            def ignoring_cancel(prompt, *, max_tokens=0, cancel_event=None,
                                timeout=0.0):
                entered.set()
                release.wait(5.0)           # deliberately ignores cancel_event
                return json.dumps(VALID_PROPOSAL, ensure_ascii=False)

            maint = lmm.LocalMemoryMaintenance(
                str(db), completion=ignoring_cancel, revision_provider=lambda: 7,
                generation_timeout=5.0)
            self.addCleanup(release.set)
            self.addCleanup(maint.close)
            result: dict = {}

            def run():
                result["outcome"] = maint.submit_turn(
                    session_token="s", turn_id=1, user_text="我喜欢安静")

            worker = threading.Thread(target=run, daemon=True)
            worker.start()
            self.assertTrue(entered.wait(2.0))
            maint.foreground_start()
            maint.foreground_end()          # must NOT un-cancel the live job
            release.set()
            worker.join(5.0)
            self.assertFalse(worker.is_alive())
            outcome = result["outcome"]
            self.assertFalse(outcome.accepted)
            self.assertEqual(outcome.reason, "cancelled")
            check = sqlite3.connect(str(db))
            try:
                rows = check.execute("SELECT COUNT(*) FROM memory").fetchone()[0]
                proposal = check.execute(
                    "SELECT status FROM memory_proposal ORDER BY id DESC LIMIT 1"
                ).fetchone()
            finally:
                check.close()
            self.assertEqual(rows, 0, "a cancelled proposal must never be written")
            self.assertIsNone(proposal, "no applied proposal row may survive")

    def test_a_new_job_after_cancel_still_succeeds(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            db = Path(raw) / "synthetic.sqlite3"
            seed_db(db)
            enters = threading.Event()
            release = threading.Event()
            calls = {"count": 0}

            def completion(prompt, *, max_tokens=0, cancel_event=None, timeout=0.0):
                calls["count"] += 1
                if calls["count"] == 1:
                    enters.set()
                    release.wait(5.0)
                return json.dumps(VALID_PROPOSAL, ensure_ascii=False)

            maint = lmm.LocalMemoryMaintenance(
                str(db), completion=completion, revision_provider=lambda: 7,
                generation_timeout=5.0)
            self.addCleanup(release.set)
            self.addCleanup(maint.close)
            first: dict = {}
            worker = threading.Thread(target=lambda: first.setdefault(
                "outcome", maint.submit_turn(session_token="s", turn_id=1,
                                             user_text="我喜欢安静")), daemon=True)
            worker.start()
            self.assertTrue(enters.wait(2.0))
            maint.foreground_start()
            maint.foreground_end()
            release.set()
            worker.join(5.0)
            self.assertEqual(first["outcome"].reason, "cancelled")

            second = maint.submit_turn(session_token="s", turn_id=1,
                                       user_text="我喜欢安静")
            self.assertTrue(second.accepted,
                            "a fresh generation must still be able to commit")

    def test_cancel_before_commit_rolls_back(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            db = Path(raw) / "synthetic.sqlite3"
            seed_db(db)

            def quick(prompt, *, max_tokens=0, cancel_event=None, timeout=0.0):
                return json.dumps(VALID_PROPOSAL, ensure_ascii=False)

            maint = lmm.LocalMemoryMaintenance(
                str(db), completion=quick, revision_provider=lambda: 7)
            self.addCleanup(maint.close)
            original = maint._validate_and_commit

            def cancel_then_validate(*args, **kwargs):
                # Cancel exactly while the proposal is ready to commit.
                maint.foreground_start()
                return original(*args, **kwargs)

            maint._validate_and_commit = cancel_then_validate
            outcome = maint.submit_turn(session_token="s", turn_id=1,
                                        user_text="我喜欢安静")
            maint.foreground_end()
            self.assertFalse(outcome.accepted)
            self.assertEqual(outcome.reason, "cancelled")
            check = sqlite3.connect(str(db))
            try:
                rows = check.execute("SELECT COUNT(*) FROM memory").fetchone()[0]
            finally:
                check.close()
            self.assertEqual(rows, 0)


class ForegroundPreemptionTests(unittest.TestCase):
    def test_foreground_cancels_an_in_flight_generation(self) -> None:
        entered = threading.Event()
        released = threading.Event()

        def blocking_completion(prompt, *, max_tokens=0, cancel_event=None,
                                timeout=0.0):
            entered.set()
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if cancel_event is not None and cancel_event.is_set():
                    raise InterruptedError("cancelled")
                if released.wait(0.02):
                    break
            return "{}"

        maint = make_maint(blocking_completion, revision_provider=lambda: 7)
        self.addCleanup(released.set)
        self.addCleanup(maint.close)
        result: dict = {}

        def run():
            result["outcome"] = maint.submit_turn(
                session_token="sess", turn_id=1, user_text="我喜欢安静")

        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        self.assertTrue(entered.wait(1.0), "generation started")
        maint.foreground_start()                 # user speaks: preempt now
        worker.join(2.0)
        self.assertFalse(worker.is_alive(), "generation must be cancelled promptly")
        outcome = result.get("outcome")
        self.assertIsNotNone(outcome)
        self.assertFalse(outcome.accepted)
        self.assertEqual(outcome.reason, "cancelled")
        maint.foreground_end()

    def test_close_is_bounded_with_a_blocked_generation(self) -> None:
        released = threading.Event()

        def blocking_completion(prompt, *, max_tokens=0, cancel_event=None,
                                timeout=0.0):
            released.wait(5.0)
            return "{}"

        maint = make_maint(blocking_completion)
        self.addCleanup(released.set)
        threading.Thread(target=lambda: maint.submit_turn(
            session_token="s", turn_id=1, user_text="x"), daemon=True).start()
        started = time.monotonic()
        maint.close(0.5)
        self.assertLess(time.monotonic() - started, 3.0)


if __name__ == "__main__":
    unittest.main()
