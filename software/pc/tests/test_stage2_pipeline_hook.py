"""Stage-2 tests: the decision layer's effect on the real trial pipeline."""
from __future__ import annotations


import unittest

import agent_decider as ad
import trial_pipeline as tp


class StubDecider:
    def __init__(self, *, camera=False, action=False, end=False, available=True,
                 raises: Exception | None = None):
        self.calls: list[tuple] = []
        self._camera = camera
        self._action = action
        self._end = end
        self._available = available
        self._raises = raises

    def decide(self, token, text, *, has_image=False):
        self.calls.append((token, text, has_image))
        if self._raises is not None:
            raise self._raises
        return ad.TurnDecision(
            token=token, configured=True, available=self._available,
            use_camera=self._camera, plan_action=self._action, end_session=self._end,
            confidence={"use_camera": 0.9}, reason="ok" if self._available else "clef_timeout")


def make_pipeline():
    pipeline = tp.TrialPipeline({}, action_base_url="http://127.0.0.1:1/v1")
    trace = {"frame_wait": 0, "action_job": 0, "reply": 0}
    pipeline._cloud_reply = lambda *a, **k: (trace.__setitem__("reply", trace["reply"] + 1), "好的")[1]

    def wait_frame(*args, **kwargs):
        trace["frame_wait"] += 1

    def start_action_job(*args, **kwargs):
        trace["action_job"] += 1
        return None

    pipeline._wait_for_session_frame = wait_frame
    pipeline._start_action_job = start_action_job
    pipeline.vision_snapshot = lambda now=None: (None, {"included": False, "reason": "no_frame"})
    return pipeline, trace


class DecisionHookTests(unittest.TestCase):
    def test_decision_is_asked_once_per_turn_without_image(self) -> None:
        pipeline, _ = make_pipeline()
        decider = StubDecider()
        pipeline.bind_decider(decider)
        result = pipeline.process("你好", turn_id="t1", session_epoch=4)
        self.assertEqual(len(decider.calls), 1)
        token, text, has_image = decider.calls[0]
        self.assertEqual(token, ad.TurnToken(4, "t1"))
        self.assertEqual(text, "你好")
        self.assertFalse(has_image)                 # chat never waits for a frame
        self.assertEqual(result.metrics["decision"]["session_epoch"], 4)

    def test_decision_can_request_a_frame(self) -> None:
        pipeline, trace = make_pipeline()
        pipeline.bind_decider(StubDecider(camera=True))
        result = pipeline.process("这是什么", turn_id="t2")
        self.assertEqual(trace["frame_wait"], 1)
        self.assertEqual(result.metrics["vision_wait_policy"], "wait_fresh")

    def test_plain_chat_does_not_wait_for_a_frame(self) -> None:
        pipeline, trace = make_pipeline()
        pipeline.bind_decider(StubDecider(camera=False))
        result = pipeline.process("讲个笑话", turn_id="t3")
        self.assertEqual(trace["frame_wait"], 0)
        self.assertEqual(result.metrics["vision_wait_policy"], "opportunistic")

    def test_legacy_declined_action_does_not_skip_the_local_planner(self) -> None:
        pipeline, trace = make_pipeline()
        pipeline.bind_decider(StubDecider(action=False))
        result = pipeline.process("你好", turn_id="t4")
        self.assertEqual(trace["action_job"], 1)
        self.assertEqual(trace["reply"], 1)

    def test_accepted_action_still_goes_through_the_planner(self) -> None:
        pipeline, trace = make_pipeline()
        pipeline.bind_decider(StubDecider(action=True))
        pipeline.process("挥挥手", turn_id="t5")
        self.assertEqual(trace["action_job"], 1)

    def test_unavailable_decision_falls_back_to_old_behaviour(self) -> None:
        pipeline, trace = make_pipeline()
        pipeline.bind_decider(StubDecider(available=False))
        pipeline.process("挥挥手", turn_id="t6")
        self.assertEqual(trace["action_job"], 1)     # still planned
        self.assertEqual(trace["frame_wait"], 0)

    def test_decider_exception_is_swallowed(self) -> None:
        pipeline, trace = make_pipeline()
        pipeline.bind_decider(StubDecider(raises=RuntimeError("boom")))
        result = pipeline.process("你好", turn_id="t7")
        self.assertEqual(result.reply_text, "好的")
        self.assertIsNone(result.metrics["decision"])

    def test_no_decider_keeps_legacy_path(self) -> None:
        pipeline, trace = make_pipeline()
        result = pipeline.process("挥挥手", turn_id="t8")
        self.assertEqual(trace["action_job"], 1)
        self.assertIsNone(result.metrics["decision"])

    def test_end_suggestion_carries_the_owning_token(self) -> None:
        pipeline, _ = make_pipeline()
        seen: list = []
        pipeline.bind_decider(StubDecider(end=True), on_end_suggested=seen.append)
        pipeline.process("结束吧", turn_id="t9", session_epoch=11)
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0].token, ad.TurnToken(11, "t9"))

    def test_end_suggestion_not_emitted_when_decision_unavailable(self) -> None:
        pipeline, _ = make_pipeline()
        seen: list = []
        pipeline.bind_decider(StubDecider(end=True, available=False),
                              on_end_suggested=seen.append)
        pipeline.process("结束吧", turn_id="t10")
        self.assertEqual(seen, [])

    def test_turn_history_stays_a_real_pair(self) -> None:
        pipeline, _ = make_pipeline()
        pipeline.bind_decider(StubDecider())
        pipeline.process("第一句", turn_id="t11")
        pipeline.process("第二句", turn_id="t12")
        with pipeline._history_lock:
            history = list(pipeline._history)
        self.assertEqual([row["role"] for row in history],
                         ["user", "assistant", "user", "assistant"])
        self.assertTrue(history[0]["content"].startswith("第一句"))


if __name__ == "__main__":
    unittest.main()
