"""Session-token lifecycle regressions over temporary real SQLite stores."""
from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest

from agent_memory import AgentMemoryBackend
from agent_runtime import AgentRuntime
from host_wiring import HostWiring
from local_memory_maintenance import LocalMemoryMaintenance
from memory_store import MemoryStore


def _proposal(turn_id: int, text: str) -> str:
    return json.dumps({
        "action": "add",
        "base_revision": 0,
        "source_turn_ids": [turn_id],
        "evidence": [{"turn_id": turn_id, "text": text}],
        "target_memory_id": None,
        "fields": {"title": text, "keywords": text,
                   "reply_text": text, "notes": ""},
        "reason": "explicit_preference",
    }, ensure_ascii=False)


def _user_row(path: str, text: str) -> int:
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS conversation ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, "
            "role TEXT NOT NULL, text TEXT NOT NULL, memory_id INTEGER, outcome TEXT)"
        )
        cur = conn.execute(
            "INSERT INTO conversation (ts, role, text) VALUES (?, 'user', ?)",
            ("2026-10-27T00:00:00", text),
        )
        conn.commit()
        return int(cur.lastrowid)
    finally:
        conn.close()


class Stack:
    def __init__(self, completion, *, face=None, seed_memory: bool = False) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="r15-session-lifecycle-")
        self.db_path = os.path.join(self.temp.name, "memory.db")
        if seed_memory:
            store = MemoryStore(self.db_path)
            store.create_index("lifecycle", "Synthetic", "Temporary fixture")
            store.create_memory(
                "lifecycle", title="synthetic cup location", keywords="zircon cup",
                reply_text="Synthetic fixture: zircon cup is on shelf seven.",
                notes="Synthetic fixture",
            )
            store.close()
        self.memory = AgentMemoryBackend(
            self.db_path,
            keyword_index_path=os.path.join(self.temp.name, "keyword.sqlite"),
            fact_index_path=os.path.join(self.temp.name, "fact.sqlite"),
        )
        self.memory.initialize()
        self.memory.migrate()
        self.maintenance = LocalMemoryMaintenance(
            self.db_path, completion=completion,
            revision_provider=lambda: self.memory.status()["revision"],
            generation_timeout=4.0,
        )
        self.runtime = AgentRuntime(memory=self.memory,
                                    maintenance=self.maintenance,
                                    face_client=face)

    def close(self) -> None:
        self.runtime.close(timeout=2.0)
        self.temp.cleanup()


def _wait_for(predicate, timeout: float = 4.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return bool(predicate())


def _counts(path: str) -> tuple[int, int]:
    conn = sqlite3.connect(path)
    try:
        memory = conn.execute("SELECT COUNT(*) FROM memory").fetchone()[0]
        proposals = conn.execute("SELECT COUNT(*) FROM memory_proposal").fetchone()[0]
        return int(memory), int(proposals)
    finally:
        conn.close()


class BlockingFace:
    def __init__(self) -> None:
        self.restart_entered = threading.Event()
        self.release_restart = threading.Event()
        self.end_tokens: list[str] = []
        self.starts = 0

    def start_session(self, token: str, generation: int) -> str:
        del token, generation
        self.starts += 1
        return "not_running" if self.starts == 1 else "ok"

    def restart(self) -> str:
        self.restart_entered.set()
        self.release_restart.wait(4.0)
        return "ok"

    def end_session(self, token: str) -> None:
        self.end_tokens.append(token)


class FakeVoice:
    def __init__(self) -> None:
        self.active = True
        self.epoch = 17
        self.bound: tuple[str, int, int] | None = None

    def status(self):
        return {"voice": {"session": {
            "active": self.active, "epoch": self.epoch, "reason": "wake"}}}

    def bind_agent_session(self, token: str, *, session_epoch: int,
                           connection_generation: int) -> None:
        self.bound = (token, session_epoch, connection_generation)


class FakeLink:
    def __init__(self) -> None:
        self.token = "synthetic-device-token"
        self.generation = 1

    def ota_connection(self):
        return {"token": self.token,
                "connection_generation": self.generation}


class SessionMaintenanceLifecycleTests(unittest.TestCase):
    def test_runtime_end_cancels_r15_active_d2_probe(self) -> None:
        started = threading.Event()

        def completion(prompt, *, cancel_event=None, **kwargs):
            del prompt, kwargs
            started.set()
            deadline = time.monotonic() + 4.0
            while time.monotonic() < deadline:
                if cancel_event is not None and cancel_event.is_set():
                    raise InterruptedError("cancelled")
                time.sleep(0.005)
            return _proposal(row_id, text)

        stack = Stack(completion)
        self.addCleanup(stack.close)
        text = "我喜欢喝乌龙茶"
        row_id = _user_row(stack.db_path, text)
        binding = stack.runtime.start_session(epoch=1, connection_generation=1)
        outcome: dict[str, object] = {}
        worker = threading.Thread(target=lambda: outcome.setdefault(
            "value", stack.maintenance.submit_turn(
                session_token=binding.token, turn_id=row_id, user_text=text)),
            daemon=True)
        worker.start()
        self.assertTrue(started.wait(3.0))
        stack.runtime.end_session("session_switch", session_token=binding.token)
        worker.join(3.0)
        self.assertFalse(worker.is_alive())
        result = outcome.get("value")
        self.assertEqual(getattr(result, "reason", None), "cancelled")
        self.assertEqual(_counts(stack.db_path), (0, 0))

    def test_queued_late_enqueue_and_old_end_do_not_cancel_new_session(self) -> None:
        old_started = threading.Event()
        new_started = threading.Event()
        calls_lock = threading.Lock()
        calls = 0
        old_release = threading.Event()
        rows: dict[str, int] = {}

        def completion(prompt, *, cancel_event=None, **kwargs):
            nonlocal calls
            del prompt, kwargs
            with calls_lock:
                calls += 1
                ordinal = calls
            if ordinal == 1:
                old_started.set()
                while not old_release.wait(0.01):
                    if cancel_event is not None and cancel_event.is_set():
                        raise InterruptedError("cancelled")
                raise InterruptedError("cancelled")
            new_started.set()
            return _proposal(rows["new"], "我喜欢新的蓝色杯子")

        stack = Stack(completion)
        self.addCleanup(stack.close)
        self.addCleanup(old_release.set)
        old_text = "我喜欢喝乌龙茶"
        queued_text = "我喜欢看海"
        new_text = "我喜欢新的蓝色杯子"
        rows["active"] = _user_row(stack.db_path, old_text)
        rows["queued"] = _user_row(stack.db_path, queued_text)
        rows["new"] = _user_row(stack.db_path, new_text)
        old_binding = stack.runtime.start_session(epoch=2, connection_generation=1)
        self.assertTrue(stack.maintenance.enqueue_turn(
            session_token=old_binding.token, turn_id=rows["active"],
            user_text=old_text))
        self.assertTrue(old_started.wait(3.0))
        self.assertTrue(stack.maintenance.enqueue_turn(
            session_token=old_binding.token, turn_id=rows["queued"],
            user_text=queued_text))

        stack.runtime.end_session("session_switch", session_token=old_binding.token)
        self.assertFalse(stack.maintenance.enqueue_turn(
            session_token=old_binding.token, turn_id=rows["queued"],
            user_text=queued_text))
        new_binding = stack.runtime.start_session(epoch=3, connection_generation=2)
        self.assertNotEqual(old_binding.token, new_binding.token)
        self.assertTrue(stack.maintenance.enqueue_turn(
            session_token=new_binding.token, turn_id=rows["new"],
            user_text=new_text))
        # A duplicate/late old end is token-scoped and cannot revoke the new job.
        self.assertFalse(stack.maintenance.on_session_end(old_binding.token))
        self.assertTrue(new_started.wait(3.0))
        old_release.set()
        self.assertTrue(_wait_for(
            lambda: stack.maintenance.status()["counters"]["processed"] >= 1),
            "new job did not finish")
        self.assertEqual(stack.maintenance.status()["counters"]["accepted"], 1,
                         [item.get("reason") for item in stack.maintenance._history])
        self.assertEqual(_counts(stack.db_path), (1, 1))
        conn = sqlite3.connect(stack.db_path)
        try:
            source = conn.execute(
                "SELECT source_session FROM memory_proposal ORDER BY id DESC LIMIT 1"
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(source, new_binding.token)
        self.assertEqual(calls, 2, "the queued old-session item was removed")

    def test_commit_and_session_end_have_one_lock_order(self) -> None:
        commit_entered = threading.Event()
        release_commit = threading.Event()
        text = "我喜欢喝乌龙茶"
        row: dict[str, int] = {}

        def completion(prompt, **kwargs):
            del prompt, kwargs
            return _proposal(row["id"], text)

        stack = Stack(completion)
        self.addCleanup(stack.close)
        self.addCleanup(release_commit.set)
        row["id"] = _user_row(stack.db_path, text)
        binding = stack.runtime.start_session(epoch=4, connection_generation=1)

        def hold_commit() -> None:
            commit_entered.set()
            if not release_commit.wait(3.0):
                raise AssertionError("commit barrier timed out")

        stack.maintenance._before_session_commit = hold_commit
        self.assertTrue(stack.maintenance.enqueue_turn(
            session_token=binding.token, turn_id=row["id"], user_text=text))
        self.assertTrue(commit_entered.wait(3.0), "commit phase not reached")
        self.assertTrue(stack.maintenance._lock.locked())
        end_started = threading.Event()
        revoke_entered = threading.Event()
        end_done = threading.Event()
        original_revoke = stack.maintenance.on_session_end

        def track_revoke(token: str, *, reason=None) -> bool:
            revoke_entered.set()
            return original_revoke(token, reason=reason)

        stack.maintenance.on_session_end = track_revoke

        def end() -> None:
            end_started.set()
            stack.runtime.end_session("session_switch", session_token=binding.token)
            end_done.set()

        end_thread = threading.Thread(target=end, daemon=True)
        end_thread.start()
        self.assertTrue(end_started.wait(1.0))
        self.assertTrue(revoke_entered.wait(1.0))
        self.assertFalse(end_done.wait(0.15),
                         "session end waits for the already-linearizing commit")
        release_commit.set()
        self.assertTrue(end_done.wait(3.0))
        end_thread.join(1.0)
        self.assertTrue(_wait_for(
            lambda: stack.maintenance.status()["counters"]["accepted"] == 1))
        self.assertEqual(_counts(stack.db_path), (1, 1))

    def test_host_generation_rebind_starts_new_memory_scope_same_voice_epoch(self) -> None:
        def unused_completion(prompt, **kwargs):
            del prompt, kwargs
            return "{}"

        stack = Stack(unused_completion, seed_memory=True)
        self.addCleanup(stack.close)
        voice = FakeVoice()
        link = FakeLink()
        host = HostWiring(runtime=stack.runtime, voice=voice, link=link)

        first = host.poll()["session"]
        before = stack.runtime.binding
        self.assertIsNotNone(before)
        first_result = stack.runtime.retrieve_for_turn(
            "zircon cup", turn_index=1)
        self.assertIn("zircon cup is on shelf seven", first_result.get("text", ""))

        link.generation = 2
        self.assertEqual(host.poll()["sync"]["action"], "rebind")
        after = stack.runtime.binding
        self.assertIsNotNone(after)
        self.assertEqual(after.epoch, first["epoch"])
        self.assertEqual(after.epoch, before.epoch)
        self.assertEqual(after.connection_generation, 2)
        self.assertNotEqual(after.token, before.token)
        self.assertEqual(voice.bound, (after.token, first["epoch"], 2))
        self.assertEqual(stack.memory.status()["sessions"], 1)
        rebound = stack.runtime.retrieve_for_turn("zircon cup", turn_index=1)
        self.assertIn("zircon cup is on shelf seven", rebound.get("text", ""))
        stale = stack.memory.retrieve(
            "zircon cup", session_token=before.token, turn_index=1)
        self.assertEqual(stale.degradation, "no_session")

    def test_memory_scope_is_ready_before_face_recovery_blocks(self) -> None:
        face = BlockingFace()
        stack = Stack(lambda prompt, **kwargs: "{}", face=face, seed_memory=True)
        self.addCleanup(stack.close)
        self.addCleanup(face.release_restart.set)
        result: dict[str, object] = {}

        def start() -> None:
            result["binding"] = stack.runtime.start_session(
                epoch=8, connection_generation=3)

        thread = threading.Thread(target=start, daemon=True)
        thread.start()
        self.assertTrue(face.restart_entered.wait(3.0))
        self.assertEqual(stack.memory.status()["sessions"], 1)
        retrieval = stack.runtime.retrieve_for_turn("zircon cup", turn_index=1)
        self.assertIn("zircon cup is on shelf seven", retrieval.get("text", ""))
        face.release_restart.set()
        thread.join(3.0)
        self.assertFalse(thread.is_alive())
        self.assertEqual(stack.runtime.face_state(), "recovered")


if __name__ == "__main__":
    unittest.main(verbosity=2)
