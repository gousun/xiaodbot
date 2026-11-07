"""Stage-2 tests: typed decision layer and idle observer (no network, fake clock)."""
from __future__ import annotations


import time
import unittest

import agent_decider as ad
import idle_observer as io


class FakeClef:
    """Stands in for CloudflareClefAdapter: typed answers only."""

    def __init__(self, answers=None, *, raises: Exception | None = None,
                 delay: float = 0.0):
        self.calls: list[dict] = []
        self._answers = answers or {}
        self._raises = raises
        self._delay = delay

    def decide(self, state, questions, *, images=None):
        self.calls.append({"state": state, "questions": dict(questions),
                           "images": images})
        if self._delay:
            time.sleep(self._delay)
        if self._raises is not None:
            raise self._raises
        from types import SimpleNamespace
        return SimpleNamespace(answers=self._answers)


def noul(value: float) -> dict:
    return {"type": "noul", "noul": value}


class DecisionTests(unittest.TestCase):
    def _answers(self, camera=0.9, action=0.9, end=0.1, memory=0.1):
        # Legacy action scores may arrive from adapters during rollout, but are
        # ignored. Omitting the key is the current protocol.
        return {"use_camera": noul(camera), "plan_action": noul(action),
                "end_session": noul(end), "retrieve_memory": noul(memory)}

    def test_one_merged_request_excludes_cloud_action_intent(self) -> None:
        adapter = FakeClef(self._answers())
        decider = ad.AgentDecider(adapter=adapter)
        decision = decider.decide(ad.TurnToken(3, "t1"), "你看到了什么")
        self.assertEqual(len(adapter.calls), 1)
        self.assertEqual(set(adapter.calls[0]["questions"]),
                         {"use_camera", "end_session", "retrieve_memory",
                          "face_enroll", "memory_attribution", "eye_expression"})
        self.assertTrue(decision.available)
        self.assertTrue(decision.use_camera)
        self.assertFalse(decision.plan_action)
        self.assertNotIn("plan_action", decision.confidence)
        self.assertEqual(decision.token, ad.TurnToken(3, "t1"))
        self.assertEqual(decision.confidence["use_camera"], 0.9)

    def test_thresholds_flip_the_booleans(self) -> None:
        decider = ad.AgentDecider(adapter=FakeClef(self._answers(0.4, 0.5, 0.6, 0.7)))
        decision = decider.decide(ad.TurnToken(1, "t"), "说吧")
        self.assertFalse(decision.use_camera)
        self.assertFalse(decision.plan_action)
        self.assertFalse(decision.end_session)      # 0.6 < 0.75
        self.assertTrue(decision.retrieve_memory)   # 0.7 >= 0.6

    def test_no_adapter_degrades_as_unconfigured(self) -> None:
        decider = ad.AgentDecider()
        decision = decider.decide(ad.TurnToken(1, "t"), "你好")
        self.assertFalse(decision.configured)
        self.assertFalse(decision.available)
        self.assertEqual(decision.reason, ad.DegradeReason.NOT_CONFIGURED.value)
        self.assertFalse(decision.use_camera or decision.plan_action or decision.end_session)
        self.assertEqual(decider.status()["degraded"], 1)

    def test_timeout_degrades_without_raising(self) -> None:
        decider = ad.AgentDecider(adapter=FakeClef(raises=TimeoutError()))
        decision = decider.decide(ad.TurnToken(1, "t"), "你好")
        self.assertFalse(decision.available)
        self.assertEqual(decision.reason, ad.DegradeReason.TIMEOUT.value)

    def test_error_code_timeout_is_classified(self) -> None:
        class Boom(Exception):
            code = "cloudflare_timeout"
        decider = ad.AgentDecider(adapter=FakeClef(raises=Boom()))
        self.assertEqual(decider.decide(ad.TurnToken(1, "t"), "hi").reason,
                         ad.DegradeReason.TIMEOUT.value)

    def test_other_errors_degrade_as_failed(self) -> None:
        decider = ad.AgentDecider(adapter=FakeClef(raises=RuntimeError("x")))
        self.assertEqual(decider.decide(ad.TurnToken(1, "t"), "hi").reason,
                         ad.DegradeReason.FAILED.value)

    def test_incomplete_answers_degrade(self) -> None:
        decider = ad.AgentDecider(adapter=FakeClef({"use_camera": noul(0.9)}))
        self.assertEqual(decider.decide(ad.TurnToken(1, "t"), "hi").reason,
                         ad.DegradeReason.INCOMPLETE.value)

    def test_missing_legacy_action_score_does_not_degrade(self) -> None:
        answers = {"use_camera": noul(0.2), "end_session": noul(0.1),
                   "retrieve_memory": noul(0.1)}
        decision = ad.AgentDecider(adapter=FakeClef(answers)).decide(
            ad.TurnToken(1, "t"), "挥挥手")
        self.assertTrue(decision.available)
        self.assertFalse(decision.plan_action)

    def test_expired_deadline_skips_the_call(self) -> None:
        adapter = FakeClef(self._answers())
        decider = ad.AgentDecider(adapter=adapter, clock=lambda: 10.0)
        decision = decider.decide(ad.TurnToken(1, "t"), "hi", deadline=9.0)
        self.assertEqual(decision.reason, ad.DegradeReason.TIMEOUT.value)
        self.assertEqual(adapter.calls, [])

    def test_empty_text_does_not_call_the_model(self) -> None:
        adapter = FakeClef(self._answers())
        decider = ad.AgentDecider(adapter=adapter)
        self.assertEqual(decider.decide(ad.TurnToken(1, "t"), "   ").reason,
                         ad.DegradeReason.EMPTY_TEXT.value)
        self.assertEqual(adapter.calls, [])

    def test_tool_request_has_no_cloud_action_plan(self) -> None:
        decider = ad.AgentDecider(adapter=FakeClef(self._answers(0.9, 0.9, 0.0, 0.9)))
        decision = decider.decide(ad.TurnToken(2, "t9"), "看看画面里写了什么，并记住")
        request = ad.build_tool_request(decision, "看看画面里写了什么，并记住")
        self.assertEqual(request["turn"], {"session_epoch": 2, "turn_id": "t9"})
        self.assertEqual(request["camera"]["purpose"], "visual_question")
        self.assertNotIn("action_plan", request)
        self.assertEqual(request["memory_query"]["limit"], 5)
        self.assertNotIn("text", request.get("memory_query", {}))

    def test_no_tool_request_when_nothing_is_requested(self) -> None:
        decider = ad.AgentDecider(adapter=FakeClef(self._answers(0.1, 0.1, 0.0, 0.1)))
        decision = decider.decide(ad.TurnToken(1, "t"), "嗯")
        self.assertEqual(set(ad.build_tool_request(decision, "嗯")), {"turn"})


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


class ObserverTests(unittest.TestCase):
    def _observer(self, *, sequence=1, sequence_step=1, captured_at=None,
                  speak_prob=0.9, speak_ok=True, busy=False):
        clock = Clock()
        calls = {"frame": 0, "decide": 0, "describe": 0, "speak": 0}
        state = {"busy": busy, "epoch": 1}
        counter = {"seq": sequence}

        def request_frame(budget):
            calls["frame"] += 1
            self.assertLessEqual(budget, 1.0)
            current = counter["seq"]
            counter["seq"] += sequence_step
            return io.FrameSample(sequence=current, captured_at=(
                clock.now if captured_at is None else captured_at), image=b"jpeg")

        def decide(questions, frame):
            calls["decide"] += 1
            return {"should_speak": {"type": "noul", "noul": speak_prob},
                    "topic": {"type": "choice", "choice": "person_present"}}

        def describe(frame):
            calls["describe"] += 1
            return "有人进来了"

        def speak(text, session_epoch=None):
            calls["speak"] += 1
            return speak_ok

        observer = io.IdleObserver(
            request_frame=request_frame, decide=decide, describe=describe, speak=speak,
            policy=io.ObservationPolicy(interval_sec=10.0, cooldown_sec=20.0,
                                        max_frame_age_sec=5.0),
            clock=clock, busy=lambda: state["busy"],
            is_current=lambda epoch: epoch == state["epoch"])
        return observer, clock, calls, state

    def test_ten_second_throttle(self) -> None:
        observer, clock, calls, _ = self._observer()
        clock.now = 0.0                      # a fresh session may look at once
        observer.tick(session_epoch=1, active=True)
        self.assertEqual(calls["frame"], 1)
        clock.now = 5.0
        self.assertEqual(observer.tick(session_epoch=1, active=True), [])
        self.assertEqual(calls["frame"], 1)
        clock.now = 10.0
        observer.tick(session_epoch=1, active=True)
        self.assertEqual(calls["frame"], 2)

    def test_stale_frame_age_is_rejected_before_deciding(self) -> None:
        observer, clock, calls, _ = self._observer(sequence=2, captured_at=0.0)
        clock.now = 10.1
        events = observer.tick(session_epoch=1, active=True)
        self.assertEqual(events[0]["reason"], "frame_age_exceeded")
        self.assertEqual(calls["decide"], 0)
        self.assertEqual(calls["speak"], 0)

    def test_repeated_sequence_is_rejected(self) -> None:
        observer, clock, calls, _ = self._observer(sequence=5, sequence_step=0)
        clock.now = 10.0
        observer.tick(session_epoch=1, active=True)
        clock.now = 20.0
        events = observer.tick(session_epoch=1, active=True)
        self.assertEqual(events[0]["reason"], "stale_frame")
        self.assertEqual(calls["speak"], 1)

    def test_below_threshold_stays_silent(self) -> None:
        observer, clock, calls, _ = self._observer(speak_prob=0.2)
        clock.now = 10.0
        events = observer.tick(session_epoch=1, active=True)
        self.assertEqual(events[0]["reason"], "below_threshold")
        self.assertEqual(calls["describe"], 0)

    def test_cooldown_blocks_a_second_utterance(self) -> None:
        observer, clock, calls, _ = self._observer(sequence=1)
        clock.now = 10.0
        observer.tick(session_epoch=1, active=True)
        observer, clock, calls2, _ = self._observer(sequence=2)
        clock.now = 21.0
        observer.tick(session_epoch=1, active=True)
        self.assertEqual(calls2["speak"], 1)

    def test_cooldown_within_same_observer(self) -> None:
        observer, clock, calls, _ = self._observer(sequence=1)
        clock.now = 10.0
        observer.tick(session_epoch=1, active=True)
        clock.now = 25.0                   # 15 s later: interval ok, cooldown 20 s not
        events = observer.tick(session_epoch=1, active=True)
        self.assertEqual(events[0]["reason"], "cooldown")
        self.assertEqual(calls["speak"], 1)

    def test_busy_session_never_observes(self) -> None:
        observer, clock, calls, _ = self._observer(busy=True)
        clock.now = 10.0
        events = observer.tick(session_epoch=1, active=True)
        self.assertEqual(events[0]["reason"], "busy")
        self.assertEqual(calls["frame"], 0)

    def test_speech_owner_unavailable_drops_the_line(self) -> None:
        observer, clock, calls, _ = self._observer(speak_ok=False)
        clock.now = 10.0
        events = observer.tick(session_epoch=1, active=True)
        self.assertEqual(events[0]["action"], "describing")
        self.assertTrue(observer.drain(1.0))
        self.assertEqual(observer.status()["last_reason"], "speech_owner_unavailable")
        self.assertEqual(observer.status()["spoken"], 0)

    def test_stale_session_result_is_dropped(self) -> None:
        observer, clock, calls, state = self._observer()
        clock.now = 10.0
        state["epoch"] = 2                 # session restarted while deciding
        events = observer.tick(session_epoch=1, active=True)
        self.assertEqual(events[0]["reason"], "stale_session")
        self.assertEqual(calls["speak"], 0)

    def test_inactive_and_disabled_are_noops(self) -> None:
        observer, clock, calls, _ = self._observer()
        clock.now = 30.0
        self.assertEqual(observer.tick(session_epoch=1, active=False), [])
        disabled = io.IdleObserver(
            request_frame=lambda budget: None, decide=lambda q, f: None,
            describe=lambda f: None, speak=lambda t: False,
            policy=io.ObservationPolicy(enabled=False))
        self.assertEqual(disabled.tick(session_epoch=1, active=True), [])
        self.assertEqual(calls["frame"], 0)

    def test_reset_clears_throttle_and_sequence(self) -> None:
        observer, clock, calls, _ = self._observer(sequence=3)
        clock.now = 10.0
        observer.tick(session_epoch=1, active=True)
        observer.reset(now=10.5)
        self.assertEqual(observer.status()["last_sequence"], -1)
        clock.now = 10.6
        events = observer.tick(session_epoch=1, active=True)
        # reset() drops the throttle and the cooldown for the new session
        self.assertEqual(events[0]["action"], "describing")
        self.assertTrue(observer.drain(1.0))
        self.assertEqual(observer._last_event["action"], "spoken")


if __name__ == "__main__":
    unittest.main()
