"""Non-network idle-gap budget probe through production run_trial wiring."""
from __future__ import annotations

import json
import threading
import time
import unittest
from types import SimpleNamespace

from run_trial import build_agent_capabilities, close_agent_capabilities


class ControlledSlowAdapter:
    def __init__(self, delay: float = 0.4) -> None:
        self.delay = delay
        self.started = threading.Event()
        self.returned = threading.Event()

    def decide(self, state, questions, *, images=None, timeout=None):
        self.started.set()
        time.sleep(self.delay)  # intentionally ignores the caller's timeout
        self.returned.set()
        return {
            "should_speak": {"type": "noul", "noul": 0.95},
            "topic": {"type": "choice", "choice": "environment_change"},
        }


class FakeVoice:
    def __init__(self) -> None:
        self.epoch = 1
        self.handler = None
        self.user_active = False
        self.queued = 0

    def current_session_epoch(self):
        return self.epoch

    def user_turn_active(self):
        return self.user_active

    def bind_idle_gap_handler(self, callback, *, budget_sec):
        self.handler = callback
        self.budget_sec = budget_sec

    def request_proactive_speech(self, text, *, session_epoch):
        if session_epoch != self.epoch or self.user_active:
            return False, "stale_or_busy"
        self.queued += 1
        return True, "queued"


class FakePipeline:
    def __init__(self) -> None:
        self.frame_requests = 0
        self.describe_calls = 0
        self.bound_decider = None

    def vision_snapshot(self):
        self.frame_requests += 1
        frame = SimpleNamespace(
            sequence=self.frame_requests,
            frame_age_ms=0,
            fetched_at=time.monotonic(),
            jpeg=b"synthetic-current-frame",
        )
        return frame, {"fresh": True}

    def describe_frame(self, image, *, cancel_event=None, deadline=None):
        self.describe_calls += 1
        return "synthetic description"

    def bind_decider(self, decider, *, on_end_suggested=None):
        self.bound_decider = decider

    def bind_session_epoch_provider(self, provider):
        self.epoch_provider = provider

    def bind_context_hooks(self, *, presence=None, retrieval=None):
        self.context_hooks = (presence, retrieval)


class IdleGapBudgetWiringProbe(unittest.TestCase):
    def test_gap_returns_fast_then_decision_describe_and_queue_finish(self) -> None:
        budget = 0.25
        adapter = ControlledSlowAdapter(delay=0.4)
        voice = FakeVoice()
        pipeline = FakePipeline()
        caps = build_agent_capabilities(
            {"agent": {"idle_gap_budget_sec": budget,
                       "decision_timeout_sec": 0.9,
                       "proactive_min_confidence": 0.55}},
            pipeline=pipeline,
            voice=voice,
            camera=object(),
            adapter_factory=lambda _timeout: adapter,
        )
        try:
            started = time.monotonic()
            voice.handler(budget, session_epoch=1)
            caller_elapsed = time.monotonic() - started
            self.assertTrue(adapter.started.wait(0.2))
            self.assertTrue(adapter.returned.wait(1.0))
            # Let the bounded decider worker publish/update its slot metadata.
            settle_deadline = time.monotonic() + 0.3
            status = caps["decider"].status()
            while status.get("worker_busy") and time.monotonic() < settle_deadline:
                time.sleep(0.01)
                status = caps["decider"].status()
            decision_available = status.get("last_reason") == "ok"
            observed = {
                "caller_elapsed_sec": round(caller_elapsed, 3),
                "decision_available": decision_available,
                "describe_calls": pipeline.describe_calls,
                "queued_count": voice.queued,
                "frame_requests": pipeline.frame_requests,
                "decider_slot": {
                    "worker_busy": status.get("worker_busy"),
                    "last_reason": status.get("last_reason"),
                    "discarded": status.get("discarded"),
                },
            }
            print("PROBE_METADATA " + json.dumps(observed, sort_keys=True))
            with self.subTest(contract="gap caller stays within its budget"):
                self.assertLess(caller_elapsed, budget + 0.12)
            with self.subTest(contract="slow but in-budget decision remains available"):
                self.assertTrue(decision_available)
            with self.subTest(contract="valid decision reaches asynchronous describe"):
                self.assertEqual(pipeline.describe_calls, 1)
            with self.subTest(contract="described result queues once for same awake epoch"):
                self.assertEqual(voice.queued, 1)
            with self.subTest(contract="single-slot worker is released after completion"):
                self.assertFalse(status.get("worker_busy"))
        finally:
            close_agent_capabilities(caps)


if __name__ == "__main__":
    unittest.main(verbosity=2)
