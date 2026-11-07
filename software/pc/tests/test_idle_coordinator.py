"""Isolated round ledger/coordinator regressions; all stores live in temp dirs."""
from __future__ import annotations

import tempfile
import threading
import time
import unittest
from unittest import mock
from pathlib import Path

from idle_coordinator import (DEFAULT_IDLE_EVERY_ROUNDS, IdleCoordinator,
                              normalize_idle_every_rounds, successful_exchange)
from memory_store import MemoryStore


class Runtime:
    def __init__(self):
        self.turns = {}
        self.listeners = []
        self.coordinator = None
        self.gates = {"accepting": True, "manual": False,
                      "foreground_queue_empty": True, "active_turns": 0,
                      "background_queue_empty": True, "background_busy": False}

    def bind_idle_coordinator(self, value): self.coordinator = value
    def add_event_listener(self, cb): self.listeners.append(cb)
    def remove_event_listener(self, cb):
        if cb in self.listeners: self.listeners.remove(cb)
    def turn_snapshot(self, round_id): return dict(self.turns[round_id]) if round_id in self.turns else None
    def idle_state_snapshot(self): return dict(self.gates)
    def emit(self, event):
        for listener in tuple(self.listeners): listener(event)


class Link:
    def __init__(self): self.connected = True; self.maintenance = False; self.manual = False
    def bind_idle_coordinator(self, value): self.coordinator = value
    def status(self):
        return {"device": {"connected": self.connected},
                "maintenance": {"active": self.maintenance},
                "manual": {"enabled": self.manual, "arm_pending": False}}


class Voice:
    def __init__(self): self.busy = False; self.active = False; self.playback = False; self.worker = False
    def bind_idle_coordinator(self, value): self.coordinator = value
    def status(self):
        return {"voice": {"busy": self.busy, "worker_active": self.worker,
                          "device_playback_busy": self.playback,
                          "session": {"active": self.active}}}


class FakePipeline:
    def __init__(self, outcomes=None):
        self.outcomes = list(outcomes or [{"complete": True, "status": "complete"}])
        self.started = threading.Event()
        self.release = threading.Event()
        self.calls = []

    def maybe_run_idle(self, *, exchange_snapshot, cancel_event, deadline):
        self.calls.append(exchange_snapshot)
        should_block = len(self.outcomes) > 1
        outcome = self.outcomes.pop(0) if self.outcomes else {"complete": True, "status": "complete"}
        self.started.set()
        if len(self.calls) == 1 and self.release.is_set() is False and should_block:
            self.release.wait(2)
        if cancel_event.is_set():
            return {"complete": False, "status": "cancelled", "cancelled": True}
        return outcome


class IdleCoordinatorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = str(Path(self.tmp.name) / "temp.db")
        self.store = MemoryStore(self.path)
        self.runtime, self.link, self.voice = Runtime(), Link(), Voice()
        self.coordinators = []

    def tearDown(self):
        for coordinator in reversed(self.coordinators):
            coordinator.close()
        if not self.store.closed:
            self.store.close()
        self.tmp.cleanup()

    def coordinator(self, pipeline, threshold=50):
        c = IdleCoordinator(self.runtime, pipeline, self.store, link=self.link, voice=self.voice,
                            config={"agent": {"idle_every_rounds": threshold}})
        c.start()
        self.coordinators.append(c)
        self.addCleanup(c.close)
        return c

    def test_default_round_threshold_and_small_configurable_value(self):
        self.assertEqual(DEFAULT_IDLE_EVERY_ROUNDS, 50)
        self.assertEqual(normalize_idle_every_rounds(None), 50)
        self.assertEqual(normalize_idle_every_rounds(True), 50)
        self.assertEqual(normalize_idle_every_rounds(3), 3)

    def wait_for(self, predicate, timeout=2):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if predicate(): return True
            time.sleep(0.01)
        return bool(predicate())

    def turn(self, reply="ok", *, source="text", status="done", metrics=None):
        return {"text": "user", "status": status, "error": None, "_source": source,
                "result": {"reply_text": reply, "metrics": metrics or {}}, "metrics": metrics or {}}

    def test_unique_round_count_and_threshold_49_to_50(self):
        pipeline = FakePipeline(outcomes=[{"complete": True, "status": "complete"},
                                          {"complete": True, "status": "complete"}])
        c = self.coordinator(pipeline)
        for n in range(49):
            c._record(f"r{n}", "text")
        c._record("r0", "text")
        self.assertEqual(c.status()["pending_count"], 49)
        self.assertFalse(c.status()["due"])
        c._record("r49", "text")
        self.assertTrue(pipeline.started.wait(1))
        self.assertTrue(c.status()["due"])
        pipeline.release.set()

    def test_ack_snapshot_leaves_new_exchange_pending_and_survives_reopen(self):
        pipeline = FakePipeline(outcomes=[{"complete": True, "status": "complete"},
                                          {"complete": False, "status": "partial", "partial": True}])
        c = self.coordinator(pipeline, threshold=1)
        c._record("before", "text")
        self.assertTrue(pipeline.started.wait(1))
        self.runtime.turns["during"] = self.turn()
        c.on_runtime_event({"type": "turn.done", "turn_id": "during"})
        self.assertTrue(self.wait_for(lambda: self.store.idle_exchange_progress()["pending_count"] == 2))
        pipeline.release.set()
        self.assertTrue(self.wait_for(lambda: self.store.idle_exchange_progress()["processed_through"] == 1))
        self.assertTrue(self.wait_for(lambda: len(pipeline.calls) == 2))
        self.assertEqual(self.store.idle_exchange_progress()["pending_count"], 1)
        c.close()
        self.store.close()
        self.store = MemoryStore(self.path)
        self.assertEqual(self.store.idle_exchange_progress()["pending_count"], 1)

    def test_failed_attempt_does_not_ack_or_self_retry(self):
        pipeline = FakePipeline(outcomes=[{"complete": False, "status": "partial", "partial": True}])
        c = self.coordinator(pipeline, threshold=1)
        c._record("failed", "text")
        self.assertTrue(pipeline.started.wait(1))
        self.assertTrue(self.wait_for(lambda: c._active_cancel is None))
        time.sleep(0.05)
        self.assertEqual(len(pipeline.calls), 1)
        self.assertEqual(self.store.idle_exchange_progress()["processed_through"], 0)

    def test_new_exchange_during_cancelled_attempt_is_reconsidered(self):
        pipeline = FakePipeline(outcomes=[{"complete": False, "status": "cancelled", "cancelled": True},
                                          {"complete": True, "status": "complete"}])
        c = self.coordinator(pipeline, threshold=1)
        c._record("first", "text")
        self.assertTrue(pipeline.started.wait(1))
        token = c.activity_start("test_new_turn")
        c._record("second", "text")
        c.activity_end(token)
        pipeline.release.set()
        self.assertTrue(self.wait_for(lambda: len(pipeline.calls) >= 2))
        self.assertTrue(self.wait_for(lambda: self.store.idle_exchange_progress()["processed_through"] == 2))

    def test_voice_requires_terminal_and_playback_in_either_order(self):
        pipeline = FakePipeline()
        c = self.coordinator(pipeline, threshold=1)
        self.runtime.turns["v1"] = self.turn(source="voice")
        c.on_runtime_event({"type": "turn.done", "turn_id": "v1"})
        time.sleep(0.03)
        self.assertEqual(self.store.idle_exchange_progress()["pending_count"], 0)
        c.voice_played("v1")
        self.assertTrue(pipeline.started.wait(1))
        self.assertTrue(self.wait_for(lambda: self.store.idle_exchange_progress()["max_seq"] == 1))

    def test_invalid_empty_failed_and_late_action_status_do_not_count(self):
        self.assertFalse(successful_exchange(self.turn(reply=" ")))
        self.assertFalse(successful_exchange(self.turn(status="error")))
        self.assertFalse(successful_exchange(self.turn(metrics={"agent_status": "partial"})))
        unsupported = self.turn(metrics={"agent_status": "refused", "action_plan_status": "refused",
                                         "action_intent": "unsupported", "action_status": "not_executed",
                                         "required_action_missing": True})
        self.assertTrue(successful_exchange(unsupported))
        explicit_refusal = self.turn(metrics={"agent_status": "refused", "action_status": "not_executed",
                                              "required_action_missing": True,
                                              "explicit_action_decline": True})
        self.assertTrue(successful_exchange(explicit_refusal))
        missing_action = self.turn(metrics={"agent_status": "refused", "action_plan_status": "planning",
                                            "action_intent": "planning", "action_status": "not_executed",
                                            "required_action_missing": True})
        self.assertFalse(successful_exchange(missing_action))
        self.assertFalse(successful_exchange(self.turn(metrics={"action_plan_status": "failed"})))
        self.assertFalse(successful_exchange(self.turn(metrics={"agent_status": "refused"},
                                                        reply="I cannot do that")))

    def test_voice_worker_and_playback_gate_delay_organize(self):
        pipeline = FakePipeline()
        c = self.coordinator(pipeline, threshold=1)
        self.voice.worker = True
        c._record("round", "text")
        self.assertFalse(pipeline.started.wait(0.1))
        self.voice.worker = False
        self.voice.playback = False
        c.notify_state("voice_session_ended")
        self.assertTrue(pipeline.started.wait(1))

    def test_admission_token_closes_submit_before_enqueue_window(self):
        pipeline = FakePipeline()
        c = self.coordinator(pipeline, threshold=1)
        token = c.activity_start("foreground_submit")
        c._record("queued-soon", "text")
        self.assertFalse(pipeline.started.wait(0.1))
        self.runtime.gates["active_turns"] = 1
        self.runtime.gates["foreground_queue_empty"] = False
        c.activity_end(token)
        self.assertFalse(pipeline.started.wait(0.1))
        self.runtime.gates["active_turns"] = 0
        self.runtime.gates["foreground_queue_empty"] = True
        c.notify_state("turn_completed")
        self.assertTrue(pipeline.started.wait(1))

    def test_immediate_close_drains_success_notification(self):
        c = self.coordinator(FakePipeline(), threshold=100)
        self.runtime.turns["closing-round"] = self.turn()
        c.on_runtime_event({"type": "turn.done", "turn_id": "closing-round"})
        c.close()
        self.assertEqual(self.store.idle_exchange_progress()["pending_count"], 1)

    def test_guard_retry_only_on_recovery_event(self):
        pipeline = FakePipeline()
        self.link.connected = False
        c = self.coordinator(pipeline, threshold=1)
        c._record("offline-round", "text")
        self.assertFalse(pipeline.started.wait(0.05))
        self.link.connected = True
        c.notify_state("ordinary_telemetry")
        self.assertFalse(pipeline.started.wait(0.05))
        c.notify_state("device_connected")
        self.assertTrue(pipeline.started.wait(1))

    def test_deadline_expired_attempt_never_acknowledges(self):
        pipeline = FakePipeline(outcomes=[{"complete": True, "status": "complete"},
                                          {"complete": True, "status": "complete"}])
        c = self.coordinator(pipeline, threshold=1)
        c._record("deadline-round", "text")
        self.assertTrue(pipeline.started.wait(1))
        with c._lock:
            cancel = c._active_cancel
        c._finish_attempt({"cancel": cancel, "result": {"complete": True, "status": "complete"},
                           "snapshot_seq": 1, "epoch": c._epoch, "deadline": time.monotonic() - 1})
        self.assertEqual(self.store.idle_exchange_progress()["processed_through"], 0)
        pipeline.release.set()

    def test_pending_count_uses_actual_rows_across_sequence_gaps(self):
        first = self.store.record_idle_exchange("gap-1", "text")
        with self.store._lock:
            self.store._conn.execute("DELETE FROM idle_exchange WHERE round_id = ?", ("gap-1",))
            self.store._conn.commit()
        second = self.store.record_idle_exchange("gap-2", "text")
        self.assertGreater(second["seq"], first["seq"])
        self.assertEqual(self.store.idle_exchange_progress()["pending_count"], 1)
        acknowledged = self.store.acknowledge_idle_exchanges(first["seq"])
        self.assertEqual(acknowledged["pending_count"], 1)

    def test_turn_listener_only_queues_events_and_waiting_action_is_busy(self):
        pipeline = FakePipeline()
        c = self.coordinator(pipeline, threshold=1)
        token = c.activity_start("test"); c.activity_end(token)
        self.runtime.gates["active_turns"] = 1
        self.runtime.gates["foreground_queue_empty"] = False
        self.runtime.turns["waiting"] = self.turn(source="text")
        c._record("stored-elsewhere", "text")
        with mock.patch.object(self.store, "idle_exchange_progress",
                               side_effect=AssertionError("listener called SQL")):
            c.on_runtime_event({"type": "turn.done", "turn_id": "waiting"})
        self.assertFalse(pipeline.started.wait(0.05))

    def test_later_voice_failure_does_not_revoke_played_round(self):
        c = self.coordinator(FakePipeline(), threshold=100)
        self.runtime.turns["played"] = self.turn(source="voice")
        c.on_runtime_event({"type": "turn.done", "turn_id": "played"})
        c.voice_played("played")
        self.assertTrue(self.wait_for(lambda: self.store.idle_exchange_progress()["pending_count"] == 1))
        c.voice_failed("later-capture")
        time.sleep(0.03)
        self.assertEqual(self.store.idle_exchange_progress()["pending_count"], 1)

    def test_admission_during_external_gate_snapshot_invalidates_idle_start(self):
        pipeline = FakePipeline()
        c = self.coordinator(pipeline, threshold=1)
        self.link.connected = False
        c._record("pending", "text")
        self.assertFalse(pipeline.started.wait(0.05))
        self.link.connected = True
        entered_voice_status = threading.Event()
        release_voice_status = threading.Event()
        original_status = self.voice.status
        first_call = {"value": True}

        def blocking_status():
            if first_call["value"]:
                first_call["value"] = False
                entered_voice_status.set()
                release_voice_status.wait(1)
            return original_status()

        self.voice.status = blocking_status
        c.notify_state("device_connected")
        self.assertTrue(entered_voice_status.wait(1))
        token = c.activity_start("foreground_submit")
        self.runtime.gates["active_turns"] = 1
        self.runtime.gates["foreground_queue_empty"] = False
        c.activity_end(token)
        release_voice_status.set()
        self.assertFalse(pipeline.started.wait(0.1))


if __name__ == "__main__":
    unittest.main()
