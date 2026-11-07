"""R8 review regressions: real decision bound, visual intent source, observer races.

Every case here fails against the pre-R8 behaviour and passes after the fix:
  1. a blocking adapter must not block the caller past its budget, must not
     accumulate threads, and its late answer must never surface;
  2. a valid decision with ``use_camera=False`` must beat the keyword regex;
  3. frame freshness is measured after the fetch and re-checked before speaking;
  4. an accepted frame's sequence is consumed even when nothing is spoken;
  5. a dead session must not trigger even one camera request.
"""
from __future__ import annotations


import threading
import time
import unittest
from dataclasses import dataclass

import agent_decider as ad
import idle_observer as io
import trial_pipeline as tp


class Clock:
    def __init__(self, now: float = 0.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


# ---------------------------------------------------------------- R8-1


@dataclass
class _Answers:
    answers: dict


class BlockingAdapter:
    """Sleeps past the budget unless released; counts calls."""

    def __init__(self, sleep_sec: float) -> None:
        self.sleep_sec = sleep_sec
        self.calls = 0
        self.release = threading.Event()
        self.entered = threading.Event()
        self.seen_timeouts: list[float | None] = []

    def decide(self, state, questions, images=None, timeout=None):
        self.calls += 1
        self.seen_timeouts.append(timeout)
        self.entered.set()
        self.release.wait(self.sleep_sec)      # non-cooperative: ignores `timeout`
        return _Answers({key: {"noul": 0.99} for key in
                         ("use_camera", "plan_action", "end_session", "retrieve_memory")})


class DecisionBoundTests(unittest.TestCase):
    def test_blocking_adapter_returns_at_the_deadline(self) -> None:
        adapter = BlockingAdapter(0.35)
        decider = ad.AgentDecider(adapter=adapter,
                                  policy=ad.DecisionPolicy(timeout_sec=0.2),
                                  clock=time.monotonic)
        self.addCleanup(decider.close)
        started = time.monotonic()
        decision = decider.decide(ad.TurnToken(1, "t1"), "你好")
        elapsed = time.monotonic() - started
        self.assertFalse(decision.available)
        self.assertEqual(decision.reason, "clef_timeout")
        self.assertLess(elapsed, 0.33, "caller must return on its own budget")
        adapter.release.set()

    def test_stuck_adapter_blocks_later_calls_but_not_threads(self) -> None:
        adapter = BlockingAdapter(0.6)
        decider = ad.AgentDecider(adapter=adapter,
                                  policy=ad.DecisionPolicy(timeout_sec=0.1),
                                  clock=time.monotonic)
        self.addCleanup(decider.close)
        first = decider.decide(ad.TurnToken(1, "t1"), "第一句")
        self.assertEqual(first.reason, "clef_timeout")
        adapter.entered.clear()
        # The single worker slot is still held: later turns degrade as busy
        # instead of spawning one thread per call.
        second = decider.decide(ad.TurnToken(1, "t2"), "第二句")
        self.assertEqual(second.reason, "clef_busy")
        third = decider.decide(ad.TurnToken(1, "t3"), "第三句")
        self.assertEqual(third.reason, "clef_busy")
        self.assertEqual(adapter.calls, 1, "no extra adapter call while stuck")
        adapter.release.set()
        deadline = time.monotonic() + 1.0
        while not decider.status()["worker_busy"] is False and time.monotonic() < deadline:
            time.sleep(0.01)
        adapter.entered.clear()
        fourth = decider.decide(ad.TurnToken(1, "t4"), "第四句")
        self.assertTrue(fourth.available, "slot frees once the stuck call ends")

    def test_cancel_event_stops_the_wait(self) -> None:
        adapter = BlockingAdapter(1.0)
        decider = ad.AgentDecider(adapter=adapter,
                                  policy=ad.DecisionPolicy(timeout_sec=2.0),
                                  clock=time.monotonic)
        self.addCleanup(decider.close)
        cancel = threading.Event()
        threading.Timer(0.05, cancel.set).start()
        started = time.monotonic()
        decision = decider.decide(ad.TurnToken(1, "t1"), "你好", cancel_event=cancel)
        elapsed = time.monotonic() - started
        self.assertEqual(decision.reason, "decision_cancelled")
        self.assertLess(elapsed, 0.5, "cancel must not wait for the adapter")
        adapter.release.set()

    def test_late_result_is_never_published(self) -> None:
        adapter = BlockingAdapter(0.3)
        decider = ad.AgentDecider(adapter=adapter,
                                  policy=ad.DecisionPolicy(timeout_sec=0.05),
                                  clock=time.monotonic)
        self.addCleanup(decider.close)
        decision = decider.decide(ad.TurnToken(1, "t-late"), "你好")
        self.assertFalse(decision.available)
        self.assertEqual(decision.token.turn_id, "t-late")
        adapter.release.set()
        time.sleep(0.4)                        # the late answer arrives now
        self.assertGreaterEqual(decider.status()["discarded"], 1,
                                "the late value must be dropped, not stored")
        self.assertTrue(decider.status()["worker_busy"] is False)

    def test_transport_timeout_is_at_most_the_budget(self) -> None:
        adapter = BlockingAdapter(0.0)
        decider = ad.AgentDecider(adapter=adapter,
                                  policy=ad.DecisionPolicy(timeout_sec=0.7),
                                  clock=time.monotonic)
        self.addCleanup(decider.close)
        decision = decider.decide(ad.TurnToken(1, "t1"), "你好")
        self.assertTrue(decision.available)
        self.assertEqual(adapter.seen_timeouts, [0.7], "adapter gets the bounded value")


# ---------------------------------------------------------------- R8-2


class FakeDecisionDecider:
    """Answers with fixed booleans; records whether the pipeline asked."""

    def __init__(self, *, available: bool, use_camera: bool) -> None:
        self.available = available
        self.use_camera = use_camera
        self.calls = 0

    def decide(self, token, text, *, has_image=False):
        self.calls += 1
        return ad.TurnDecision(
            token=token, configured=True, available=self.available,
            use_camera=self.use_camera, plan_action=False, end_session=False,
            confidence={}, reason="ok" if self.available else "clef_timeout")


class VisualIntentTests(unittest.TestCase):
    def _pipeline(self):
        pipeline = tp.TrialPipeline({}, action_base_url="http://127.0.0.1:1/v1")
        trace = {"frame_wait": 0, "action_job": 0, "reply": 0}
        pipeline._cloud_reply = lambda *a, **k: (trace.__setitem__(
            "reply", trace["reply"] + 1), "好的")[1]

        def wait_frame(*args, **kwargs):
            trace["frame_wait"] += 1

        pipeline._wait_for_session_frame = wait_frame
        pipeline._start_action_job = lambda *a, **k: (trace.__setitem__(
            "action_job", trace["action_job"] + 1), None)[1]
        pipeline.vision_snapshot = lambda now=None: (None, {"included": False,
                                                            "reason": "no_frame"})
        return pipeline, trace

    def test_negative_decision_beats_the_camera_regex(self) -> None:
        # "你知道相机多少钱吗" hits the keyword regex but is not a visual question.
        pipeline, trace = self._pipeline()
        pipeline.bind_decider(FakeDecisionDecider(available=True, use_camera=False))
        result = pipeline.process("你知道相机多少钱吗", turn_id="t1", session_epoch=3)
        self.assertIsNotNone(result)
        self.assertEqual(trace["frame_wait"], 0,
                         "an explicit false must not force a fresh-image wait")

    def test_positive_decision_forces_the_fresh_image(self) -> None:
        pipeline, trace = self._pipeline()
        pipeline.bind_decider(FakeDecisionDecider(available=True, use_camera=True))
        pipeline.process("随便聊聊", turn_id="t1", session_epoch=3)
        self.assertEqual(trace["frame_wait"], 1,
                         "a valid true adds the frame need even without keywords")

    def test_degraded_decision_with_bound_agent_never_force_waits(self) -> None:
        # R10: a *bound* agent that is unavailable fast-degrades to
        # opportunistic -- a keyword hit must not add a forced fresh-image wait.
        pipeline, trace = self._pipeline()
        pipeline.bind_decider(FakeDecisionDecider(available=False, use_camera=False))
        pipeline.process("看看相机里的字", turn_id="t1", session_epoch=3)
        self.assertEqual(trace["frame_wait"], 0,
                         "degraded decisions must not force-wait on keywords")

    def test_legacy_unbound_construction_keeps_the_regex(self) -> None:
        pipeline, trace = self._pipeline()
        pipeline.process("看看这是什么", turn_id="t1", session_epoch=3)
        self.assertEqual(trace["frame_wait"], 1,
                         "no decider at all keeps the legacy regex branch")

    def test_full_pipeline_case_camera_price_question(self) -> None:
        """The exact case from the review: regex hit, decision says no image."""
        pipeline, trace = self._pipeline()
        decider = FakeDecisionDecider(available=True, use_camera=False)
        pipeline.bind_decider(decider)
        result = pipeline.process("你知道相机多少钱吗", turn_id="t-review",
                                  session_epoch=9)
        self.assertEqual(decider.calls, 1)
        self.assertEqual(trace["frame_wait"], 0)
        metrics = getattr(result, "metrics", None) or {}
        decision = metrics.get("decision") if isinstance(metrics, dict) else None
        if isinstance(decision, dict):
            self.assertFalse(decision["use_camera"])


# ---------------------------------------------------------------- R8-3/4/5


@dataclass
class _CameraFrameLike:
    """Mirror of production device_camera.CameraFrame (wall-clock based)."""

    jpeg: bytes
    width: int
    height: int
    sequence: int
    frame_age_ms: int
    fetched_at: float
    connection_identity: tuple
    transport: str = "http_legacy"


class ObserverRaceTests(unittest.TestCase):
    def _observer(self, *, adapter_frames=None, describe=None, speak_prob=True):
        clock = Clock(100.0)
        calls = {"frame": 0, "speak": 0, "describe": 0}
        spoken: list[str] = []

        def request_frame(budget):
            calls["frame"] += 1
            if adapter_frames is None:
                return io.FrameSample(sequence=1, captured_at=clock.now, image=b"j")
            return adapter_frames(clock, calls)

        def decide(questions, frame):
            return {"should_speak": {"noul": 0.99 if speak_prob else 0.1},
                    "topic": {"choice": "person_present"}}

        def do_describe(frame):
            calls["describe"] += 1
            if describe is not None:
                return describe(clock)
            return "有人进入"

        def speak(text, session_epoch=None):
            calls["speak"] += 1
            spoken.append(text)
            return True

        observer = io.IdleObserver(
            request_frame=request_frame, decide=decide, describe=do_describe,
            speak=speak, clock=clock,
            policy=io.ObservationPolicy(interval_sec=10.0, cooldown_sec=20.0,
                                        max_frame_age_sec=5.0))
        return observer, clock, calls, spoken

    def test_freshness_is_measured_after_the_fetch(self) -> None:
        # The fetch itself burns 0.6 s and yields a frame captured mid-fetch
        # (captured_at == post-fetch now). With the pre-fetch reading the age
        # is -0.6 (< -0.5) and the frame is wrongly rejected as "future".
        observer, clock, calls, spoken = self._observer()

        def slow_fetch(budget):
            clock.now += 0.6                  # fetch cost
            return io.FrameSample(sequence=1, captured_at=clock.now, image=b"j")

        observer._request_frame = slow_fetch
        events = observer.tick(session_epoch=1, active=True)
        self.assertEqual(events[0]["action"], "describing",
                         f"fresh frame must be accepted, got {events}")
        self.assertTrue(observer.drain(1.0))
        self.assertEqual(calls["speak"], 1)
        self.assertEqual(observer._last_event["action"], "spoken")

    def test_slow_describe_invalidates_the_image_before_playback(self) -> None:
        observer, clock, calls, spoken = self._observer(
            describe=lambda clock: (setattr(clock, "now", clock.now + 6.0),
                                    "有人进入")[1])
        events = observer.tick(session_epoch=1, active=True)
        self.assertEqual(events[0]["action"], "describing")
        self.assertTrue(observer.drain(1.0))
        self.assertEqual(observer.status()["last_reason"], "frame_age_exceeded")
        self.assertEqual(calls["speak"], 0, "an old image must not be spoken")

    def test_accepted_sequence_is_consumed_even_without_speech(self) -> None:
        observer, clock, calls, spoken = self._observer(speak_prob=False)
        first = observer.tick(session_epoch=1, active=True)
        self.assertEqual(first[0]["reason"], "below_threshold")
        self.assertEqual(observer.status()["last_sequence"], 1,
                         "the sequence is consumed on acceptance")
        clock.now += 10.0
        second = observer.tick(session_epoch=1, active=True)
        self.assertEqual(second[0]["reason"], "stale_frame",
                         "the same sequence must not be adjudicated twice")

    def test_expired_session_makes_zero_frame_requests(self) -> None:
        observer, clock, calls, spoken = self._observer()
        observer._is_current = lambda epoch: epoch == 99
        events = observer.tick(session_epoch=7, active=True)
        self.assertEqual(events[0]["action"], "skipped")
        self.assertEqual(events[0]["reason"], "stale_session")
        self.assertEqual(calls["frame"], 0,
                         "a dead session must not even request a frame")

    def test_real_camera_frame_shape_is_adapted_to_the_clock(self) -> None:
        # Production fetched_at is monotonic; the reconstruction is
        # captured_at = fetched_at - frame_age_ms/1000 on the same base.
        clock = Clock(500.0)
        frame = _CameraFrameLike(jpeg=b"jpeg-bytes", width=640, height=480,
                                 sequence=3, frame_age_ms=1500,
                                 fetched_at=clock.now,        # monotonic base
                                 connection_identity=("tok", 7))
        sample = io.adapt_camera_frame(frame, clock=clock)
        self.assertIsNotNone(sample)
        self.assertEqual(sample.sequence, 3)
        self.assertEqual(sample.image, b"jpeg-bytes")
        self.assertAlmostEqual(sample.captured_at, 500.0 - 1.5, delta=0.01)

    def test_wall_clock_datetime_fetched_at_maps_onto_the_clock(self) -> None:
        import datetime
        clock = Clock(500.0)
        wall_now = time.time()
        frame = _CameraFrameLike(jpeg=b"j", width=1, height=1, sequence=4,
                                 frame_age_ms=1000,
                                 fetched_at=datetime.datetime.fromtimestamp(wall_now),
                                 connection_identity=("tok", 7))
        sample = io.adapt_camera_frame(frame, clock=clock)
        self.assertIsNotNone(sample)
        self.assertAlmostEqual(sample.captured_at, 500.0 - 1.0, delta=0.35)

    def test_stale_static_age_is_not_permanently_fresh(self) -> None:
        # A frame captured 30 s ago must be rejected at tick time even though
        # its fields never change. The adapter maps wall age onto the *same*
        # clock the observer runs on.
        observer, clock, calls, spoken = self._observer()
        frame = _CameraFrameLike(jpeg=b"j", width=1, height=1, sequence=2,
                                 frame_age_ms=30000, fetched_at=clock.now,
                                 connection_identity=("tok", 7))
        sample = io.adapt_camera_frame(frame, clock=clock)
        self.assertIsNotNone(sample)
        observer._request_frame = lambda budget: sample
        events = observer.tick(session_epoch=1, active=True)
        self.assertEqual(events[0]["reason"], "frame_age_exceeded")
        self.assertEqual(calls["speak"], 0)


if __name__ == "__main__":
    unittest.main()
