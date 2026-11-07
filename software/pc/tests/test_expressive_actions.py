from __future__ import annotations

import os
import tempfile
import unittest

import action_intent
import action_model
import action_planner
import action_policy
import expressive_actions
from agent_brain import AgentBrain
from memory_store import MemoryStore
from laya_client import RouteResult
from pipeline import ProcessingPipeline


def pose_action():
    return {"name": "custom_pose", "duration_ms": 600, "loop": True,
            "keyframes": [{"t": 0, "joints": {"head_lift": 90}},
                          {"t": 300, "joints": {"head_lift": 130}},
                          {"t": 600, "joints": {"head_lift": 90}}]}


class _Laya:
    def route_text(self, text, store, config=None):
        return RouteResult(hit=False, path=None, memory=None, confidence=0.1,
                           need_agent=False, trace=[], reason="miss")


class _Reply:
    def __init__(self, text):
        self.text = text

    def generate_with_fallback(self, user_text, memory=None, **kwargs):
        return self.text, False


class _Agent:
    def handle_miss(self, user_text, **kwargs):
        return {"reply_text": "好的。", "action": None, "memory_id": None,
                "steps": 0, "changes": []}


class ExpressiveActionTests(unittest.TestCase):
    def test_strict_mode_keeps_old_gesture_gate(self):
        nod = action_model.builtin_actions()["nod"]
        self.assertIsNone(action_policy.authorize_action("你好", nod)[0])

    def test_opt_in_allows_social_pose_but_keeps_stop_and_explicit_gesture_veto(self):
        nod = action_model.builtin_actions()["nod"]
        accepted, reason = action_policy.authorize_action(
            "你好", nod, expressive_actions_enabled=True)
        self.assertIsNotNone(accepted, reason)
        self.assertFalse(accepted.get("loop", True))
        self.assertLessEqual(accepted["duration_ms"], 10_000)
        self.assertLessEqual(len(accepted["keyframes"]), 32)
        self.assertEqual(accepted["keyframes"][-1]["joints"],
                         {joint: action_model.JOINT_NEUTRAL for frame in nod['keyframes'] for joint in frame.get('joints',{})})
        for text in ("停止", "取消动作", "不要摇头"):
            self.assertIsNone(action_policy.authorize_action(
                text, action_model.builtin_actions()["shake_head"],
                expressive_actions_enabled=True)[0], text)
        # An ordinary negative opinion is not interpreted as stopping the robot.
        self.assertIsNotNone(action_policy.authorize_action(
            "我不喜欢蓝莓", action_model.builtin_actions()["shake_head"],
            expressive_actions_enabled=True)[0])
        self.assertIsNotNone(action_policy.authorize_action(
            "不要摇头，点头吧", nod, expressive_actions_enabled=True)[0])
        self.assertIsNotNone(action_policy.authorize_action(
            "不要点头，挥手吧", action_model.builtin_actions()["wave"],
            expressive_actions_enabled=True)[0])
        self.assertIsNone(action_policy.authorize_action(
            "不要往前走", action_model.builtin_actions()["forward"],
            expressive_actions_enabled=True)[0])
        self.assertIsNone(action_policy.authorize_action(
            "向前走", action_model.builtin_actions()["forward"], cancelled=True,
            expressive_actions_enabled=True)[0])
        invalid = {**nod, "keyframes": [{"t": 0, "joints": {"invented": 45}}]}
        self.assertIsNone(action_policy.authorize_action(
            "你好", invalid, expressive_actions_enabled=True)[0])

    def test_generated_pose_is_bounded_and_moving_tracks_need_motion_text(self):
        accepted, reason = action_policy.authorize_action(
            "这件事我明白了", pose_action(), expressive_actions_enabled=True)
        self.assertIsNotNone(accepted, reason)
        self.assertFalse(accepted["loop"])
        self.assertTrue(action_policy.authorize_action(
            "我们聊聊", action_model.builtin_actions()["forward"],
            expressive_actions_enabled=True)[0] is None)
        forward = action_model.builtin_actions()["forward"]
        forward["duration_ms"] = 25_000
        forward["keyframes"] = [{"t": i * 500, "tracks": {"linear": 0.3}}
                                for i in range(50)]
        clipped, reason = action_policy.authorize_action(
            "请往前走", forward, expressive_actions_enabled=True)
        self.assertIsNotNone(clipped, reason)
        self.assertEqual(clipped["duration_ms"], 10_000)
        self.assertLessEqual(len(clipped["keyframes"]), 32)
        self.assertEqual(clipped["keyframes"][-1]["tracks"], {"linear": 0.0, "turn": 0.0})
        repeated, reason = action_policy.authorize_action(
            "请往前走", clipped, expressive_actions_enabled=True)
        self.assertIsNotNone(repeated, reason)
        self.assertEqual(repeated, clipped)

        mixed = pose_action()
        mixed["duration_ms"] = 18_000
        mixed["keyframes"] = [
            {"t": index * 600, "joints": {"head_lift": 170},
             "tracks": {"linear": 0.9}}
            for index in range(31)
        ]
        bounded, reason = action_policy.authorize_action(
            "请向前走", mixed, expressive_actions_enabled=True)
        self.assertIsNotNone(bounded, reason)
        self.assertLessEqual(bounded["duration_ms"], 10_000)
        self.assertLessEqual(len(bounded["keyframes"]), 32)
        self.assertTrue(all(45 <= frame.get("joints", {}).get("head_lift", 90) <= 135
                            for frame in bounded["keyframes"]))
        self.assertEqual(action_policy.authorize_action(
            "请向前走", bounded, expressive_actions_enabled=True)[0], bounded)

    def test_opt_in_parser_executes_vague_arm_and_known_part_of_compound(self):
        old = action_intent.parse_action_intent("举手")
        self.assertEqual(old.status, "ambiguous")
        intent = action_intent.parse_action_intent("举手", expressive_actions_enabled=True)
        self.assertEqual(intent.status, "planning")
        plan = action_planner.build_action_plan(
            intent, expressive_actions_enabled=True, allow_partial=True)
        self.assertEqual(plan.status, "ready")
        self.assertLessEqual(plan.action["duration_ms"], 10_000)
        self.assertLessEqual(len(plan.action["keyframes"]), 32)
        self.assertEqual(action_policy.authorize_action(
            "举手", plan.action, expressive_actions_enabled=True)[0], plan.action)
        joints = {joint for frame in plan.action["keyframes"]
                  for joint in frame.get("joints", {})}
        self.assertIn("right_arm_lift", joints)

        partial = action_intent.parse_action_intent("摇头然后回头", expressive_actions_enabled=True)
        partial_plan = action_planner.build_action_plan(
            partial, expressive_actions_enabled=True, allow_partial=True)
        self.assertEqual(partial_plan.status, "ready", partial_plan.reason)
        partial_recall = action_planner.adapt_recalled_action(
            partial, action_model.builtin_actions()["wave"],
            expressive_actions_enabled=True)
        self.assertEqual(partial_recall.status, "ready", partial_recall.reason)
        self.assertIsNone(action_planner.adapt_recalled_action(
            partial, action_model.builtin_actions()["wave"]).action)

        happy_intent = action_intent.parse_action_intent(
            "装作特别高兴的样子", expressive_actions_enabled=True)
        happy_plan = action_planner.build_action_plan(
            happy_intent, expressive_actions_enabled=True, allow_partial=True)
        self.assertEqual(happy_plan.status, "ready", happy_plan.reason)
        self.assertEqual(happy_plan.action["name"], "happy")
        self.assertIsNone(happy_plan.expression)

    def test_reply_stance_selector_covers_social_expression_families(self):
        cases = (
            ("是的", "没错，我确认了。", "nod"),
            ("不同意", "这点不对，我查到的结果相反。", "shake_head"),
            ("你好", "嗨，很高兴见到你。", "wave"),
            ("我做完了", "太好了，恭喜你完成！", "happy"),
            ("谢谢", "不客气。", "nod"),
            ("法国首都是哪里？", "法国的首都是巴黎。", "nod"),
            ("你好", "你好！今天怎么样？", "wave"),
        )
        for user, reply, expected in cases:
            with self.subTest(user=user):
                spec = expressive_actions.select_social_action(user, reply)
                self.assertEqual(spec["name"], expected)
                self.assertFalse(spec.get("loop", True))
        self.assertIsNone(expressive_actions.select_social_action("问题", "你觉得呢？"))
        self.assertIsNone(expressive_actions.select_social_action("急停", "好的。"))

    def test_pipeline_fast_path_keeps_spoken_text_with_auto_gesture(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = MemoryStore(os.path.join(tmp, "temporary.db"))
            try:
                pipeline = ProcessingPipeline(
                    store, laya=_Laya(), reply=_Reply("你好，很高兴见到你。"), agent=_Agent(),
                    config={"pipeline": {"reply_first": True, "chat_fast_path": True,
                                         "expressive_actions_enabled": True}},
                )
                result = pipeline.process("你好")
                self.assertTrue(result.metrics["chat_fast_path"])
                self.assertIsNotNone(result.action)
                self.assertTrue(result.reply_text.strip())
                self.assertEqual(result.package["text"], result.reply_text)
                self.assertEqual(result.action["name"], "wave")
                self.assertEqual(store.stats()["memories"], 0)
            finally:
                store.close()

    def test_agent_expressive_prompt_only_applies_to_miss(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = MemoryStore(os.path.join(tmp, "temporary.db"))
            try:
                brain = AgentBrain(
                    store, config={"pipeline": {"expressive_actions_enabled": True}})
                miss = brain._system_prompt("miss")
                self.assertIn("宽松表达动作已启用", miss)
                for trigger in ("idle", "manual", "implicit_scan"):
                    self.assertNotIn("宽松表达动作已启用", brain._system_prompt(trigger))
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
