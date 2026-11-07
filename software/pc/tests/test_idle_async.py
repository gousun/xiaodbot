"""R14-4: the idle gap samples only; decision + describe run in one async job.

The root probe (``artifacts/root-contract-tests/test_idle_gap_budget_real_wiring.py``)
is the end-to-end contract; these cases pin the observer's own guarantees:

* the caller returns within the gap budget while a slow decision continues;
* exactly one job runs at a time (extra ticks are refused, not queued);
* reset/new-session cancels the work but does not free an in-flight slot;
* real speech onset preempts the description/queue;
* frame age is still re-checked before speaking.
"""
from __future__ import annotations

import sys
import threading
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

import idle_observer as io  # noqa: E402


class SlowDecide:
    def __init__(self, delay: float = 0.35, confidence: float = 0.95) -> None:
        self.delay = delay
        self.confidence = confidence
        self.started = threading.Event()
        self.finished = threading.Event()
        self.calls = 0

    def __call__(self, questions, frame, *, deadline=None, session_epoch=None,
                 cancel_event=None):
        self.calls += 1
        self.started.set()
        slept = 0.0
        while slept < self.delay:
            if cancel_event is not None and cancel_event.is_set():
                return None
            time.sleep(0.01)
            slept += 0.01
        self.finished.set()
        return {"should_speak": {"type": "noul", "noul": self.confidence},
                "topic": {"type": "choice", "choice": "environment_change"}}


class RecordingDescribe:
    def __init__(self, delay: float = 0.0) -> None:
        self.calls = 0
        self.delay = delay

    def __call__(self, frame, *, session_epoch=None, cancel_event=None,
                 deadline=None):
        self.calls += 1
        if self.delay:
            time.sleep(self.delay)
        return "synthetic description"


class RecordingSpeak:
    def __init__(self) -> None:
        self.calls = 0
        self.epochs = []

    def __call__(self, text, session_epoch):
        self.calls += 1
        self.epochs.append(session_epoch)
        return True


class Harness:
    def __init__(self, *, decide=None, describe=None, busy=None,
                 is_current=None, clock=None) -> None:
        self.frames = 0
        self.now = 1000.0
        self.frame_age = 0.0
        self.decide = decide or SlowDecide()
        self.describe = describe or RecordingDescribe()
        self.speak = RecordingSpeak()
        self.busy = busy or (lambda: False)
        self.is_current = is_current or (lambda epoch: True)
        self.clock = clock or (lambda: self.now)
        self.observer = io.IdleObserver(
            request_frame=self._request_frame, decide=self.decide,
            describe=self.describe, speak=self.speak,
            policy=io.ObservationPolicy(interval_sec=10.0, cooldown_sec=0.0,
                                        max_frame_age_sec=5.0,
                                        min_speak_confidence=0.55),
            clock=self.clock, busy=self.busy, is_current=self.is_current,
            decision_budget_sec=2.0)

    def _request_frame(self, budget, *, session_epoch=None, cancel_event=None,
                       deadline=None):
        self.frames += 1
        return io.FrameSample(sequence=self.frames,
                              captured_at=self.now - self.frame_age,
                              image=b"synthetic")

    def wait_spoken(self, timeout: float = 3.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.speak.calls:
                return True
            time.sleep(0.01)
        return False


class AsyncObservationTests(unittest.TestCase):
    def test_gap_caller_returns_before_the_decision_finishes(self) -> None:
        harness = Harness(decide=SlowDecide(delay=0.35))
        self.addCleanup(harness.observer.close)
        started = time.monotonic()
        events = harness.observer.tick_async(session_epoch=1)
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 0.12, "the gap may only sample/deliver")
        self.assertEqual(events[0]["action"], "deciding")
        self.assertTrue(harness.wait_spoken(3.0))
        self.assertEqual(harness.decide.calls, 1)
        self.assertEqual(harness.describe.calls, 1)
        self.assertEqual(harness.speak.epochs, [1])

    def test_second_tick_is_refused_while_the_job_runs(self) -> None:
        harness = Harness(decide=SlowDecide(delay=0.3))
        self.addCleanup(harness.observer.close)
        harness.observer.tick_async(session_epoch=1)
        self.assertTrue(harness.decide.started.wait(1.0))
        second = harness.observer.tick_async(session_epoch=1)
        self.assertEqual([event["reason"] for event in second], ["tail_capacity"],
                         "the single slot refuses a second job")
        self.assertTrue(harness.wait_spoken(3.0))
        self.assertEqual(harness.decide.calls, 1)

    def test_reset_cancels_but_does_not_free_an_inflight_slot(self) -> None:
        harness = Harness(decide=SlowDecide(delay=0.4))
        self.addCleanup(harness.observer.close)
        harness.observer.tick_async(session_epoch=1)
        self.assertTrue(harness.decide.started.wait(1.0))
        self.assertTrue(harness.observer.busy_slot())
        harness.observer.reset()
        self.assertTrue(harness.observer.busy_slot(),
                        "a cancelled job still occupies its real worker")
        blocked = harness.observer.tick_async(session_epoch=2)
        self.assertEqual([event["reason"] for event in blocked], ["tail_capacity"],
                         "cancel does not free the still-running slot")
        self.assertTrue(harness.observer.drain(2.0))
        self.assertFalse(harness.observer.busy_slot())
        self.assertEqual(harness.describe.calls, 0, "reset blocked the job")
        self.assertEqual(harness.speak.calls, 0)

    def test_speech_onset_preempts_the_description(self) -> None:
        state = {"speaking": False}
        harness = Harness(decide=SlowDecide(delay=0.2),
                          busy=lambda: state["speaking"])
        self.addCleanup(harness.observer.close)
        harness.observer.tick_async(session_epoch=1)
        self.assertTrue(harness.decide.started.wait(1.0))
        state["speaking"] = True              # real onset during the decision
        self.assertTrue(harness.decide.finished.wait(2.0))
        time.sleep(0.2)
        self.assertEqual(harness.describe.calls, 0,
                         "an onset before describe must suppress it")
        self.assertEqual(harness.speak.calls, 0)

    def test_stale_session_after_the_decision_does_not_describe(self) -> None:
        state = {"epoch": 1}
        harness = Harness(decide=SlowDecide(delay=0.2),
                          is_current=lambda epoch: state["epoch"] == epoch)
        self.addCleanup(harness.observer.close)
        harness.observer.tick_async(session_epoch=1)
        self.assertTrue(harness.decide.started.wait(1.0))
        state["epoch"] = 2
        time.sleep(0.4)
        self.assertEqual(harness.describe.calls, 0)
        self.assertEqual(harness.speak.calls, 0)

    def test_old_frame_is_not_described_or_spoken(self) -> None:
        harness = Harness(decide=SlowDecide(delay=0.0))
        harness.frame_age = 10.0
        self.addCleanup(harness.observer.close)
        self.assertEqual([event["reason"] for event in
                          harness.observer.tick_async(session_epoch=1)],
                         ["frame_age_exceeded"])
        self.assertEqual(harness.decide.calls, 0)
        self.assertEqual(harness.speak.calls, 0)

    def test_close_is_bounded_with_a_blocked_decision(self) -> None:
        class NonCooperative:
            def __init__(self) -> None:
                self.started = threading.Event()

            def __call__(self, questions, frame, *, deadline=None,
                         session_epoch=None, cancel_event=None):
                self.started.set()
                time.sleep(5.0)          # ignores cancel and deadline
                return None

        harness = Harness(decide=NonCooperative())
        harness.observer.tick_async(session_epoch=1)
        self.assertTrue(harness.decide.started.wait(1.0))
        started = time.monotonic()
        self.assertFalse(harness.observer.close(0.3))
        self.assertLess(time.monotonic() - started, 2.0,
                        "close never waits for a non-cooperative provider")


if __name__ == "__main__":
    unittest.main()
