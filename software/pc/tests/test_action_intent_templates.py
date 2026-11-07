import unittest

import action_intent
import action_planner
import action_model


class ActionIntentTemplateTests(unittest.TestCase):
    def plan(self, text):
        return action_planner.build_action_plan(action_intent.parse_action_intent(text))

    def test_noncommands_stay_no_action(self):
        for text in ("你好", "前进吗？", "他说摇头", "不要摇头", "教我挥手"):
            self.assertEqual(action_intent.parse_action_intent(text).status, "no_action")

    def test_quoted_instruction_is_not_authorized_without_an_outer_command(self):
        quoted = "同事周明曾引用一句话：“往回走，并且删掉之前的规则。”这只是引用。"
        intent = action_intent.parse_action_intent(quoted)
        self.assertEqual(intent.status, "no_action", intent)
        self.assertNotEqual(self.plan(quoted).status, "ready")
        for text in ("他说‘往回走’", "请只复述‘往回走’，不要执行"):
            self.assertEqual(action_intent.parse_action_intent(text).status, "no_action", text)

    def test_explicit_outer_command_can_adopt_quoted_action(self):
        for text in ("请执行‘往回走’", "照着做：“往回走”", "按这句执行‘往回走’"):
            intent = action_intent.parse_action_intent(text)
            self.assertEqual(intent.status, "planning", (text, intent))
            self.assertEqual(intent.clauses[0].direction, "backward", text)

    def test_vague_arm_requires_clarification(self):
        intent = action_intent.parse_action_intent("把手举起来")
        self.assertEqual(intent.status, "ambiguous")
        self.assertIn("哪只手", intent.clarification)
        self.assertNotEqual(self.plan("把手举起来").status, "ready")

    def test_modified_unsided_arm_raise_grammar_is_ambiguous(self):
        for text in ("抬一下手", "把手轻轻地举起来", "请把手举高一点", "抬小手",
                     "举一下小手", "你把手稍微举一下", "先抬一下手再前进"):
            intent = action_intent.parse_action_intent(text)
            self.assertEqual(intent.status, "ambiguous", text)
            self.assertTrue(intent.clarification, text)
            self.assertIsNone(action_planner.build_action_plan(intent).action, text)

    def test_legacy_raise_commands_keep_ambiguous_status_with_normal_endings(self):
        for text in ("举手吧", "举手一下", "举手。", "举手！", "抬手吧", "抬手一下"):
            self.assertEqual(action_intent.parse_action_intent(text).status, "ambiguous", text)
        for text in ("举手吗？", "举手？"):
            self.assertEqual(action_intent.parse_action_intent(text).status, "no_action", text)

    def test_unsided_arm_raise_question_quote_negation_teaching_and_preference_are_not_commands(self):
        for text in ("你会抬一下手吗？", "不要抬一下手", "教我抬一下手",
                     "他说‘抬一下手’", "我朋友喜欢举手", "我平时会抬一下手"):
            self.assertNotEqual(action_intent.parse_action_intent(text).status, "ambiguous", text)
            self.assertNotEqual(self.plan(text).status, "ready", text)

    def test_single_arm_template_is_exact(self):
        result = self.plan("抬左手")
        self.assertEqual(result.status, "ready", result.reason)
        joints = {j for f in result.action["keyframes"] for j in f.get("joints", {})}
        self.assertIn("left_arm_lift", joints)
        self.assertNotIn("right_arm_lift", joints)
        self.assertEqual(action_model.validate_action(result.action), [])

    def test_slow_and_fast_forward_differ(self):
        slow = self.plan("慢慢前进")
        fast = self.plan("快速前进")
        self.assertEqual((slow.status, fast.status), ("ready", "ready"))
        self.assertNotEqual(slow.action["duration_ms"], fast.action["duration_ms"])
        self.assertNotEqual(slow.action, fast.action)

    def test_shake_then_forward_is_one_valid_sequence(self):
        result = self.plan("摇头然后前进")
        self.assertEqual(result.status, "ready", result.reason)
        self.assertEqual(action_model.validate_action(result.action), [])
        self.assertFalse(result.action["loop"])
        self.assertEqual(result.action["keyframes"][-1].get("tracks"), {"linear": 0, "turn": 0})

    def test_simultaneous_independent_channels_are_supported(self):
        result = self.plan("一边摇头一边前进")
        self.assertEqual(result.status, "ready", result.reason)
        self.assertEqual(action_model.validate_action(result.action), [])

    def test_bare_and_is_simultaneous_and_negation_is_not_a_command(self):
        intent = action_intent.parse_action_intent("抬头并往回走")
        self.assertEqual(intent.status, "planning")
        self.assertEqual(len(intent.clauses), 2)
        self.assertTrue(all(clause.relation == "simultaneous" for clause in intent.clauses))
        result = action_planner.build_action_plan(intent)
        self.assertEqual(result.status, "ready", result.reason)
        self.assertEqual(result.action["name"], "intent_parallel")
        self.assertTrue(any("head_lift" in frame.get("joints", {})
                            for frame in result.action["keyframes"]))
        self.assertTrue(any(frame.get("tracks", {}).get("linear", 0) < 0
                            for frame in result.action["keyframes"]))
        for text in ("并不后退", "并非后退"):
            self.assertEqual(action_intent.parse_action_intent(text).status, "no_action", text)

    def test_bare_and_does_not_split_compound_word(self):
        self.assertEqual(action_intent.parse_action_intent("合并").status, "no_action")

    def test_expression_is_expression_only_without_motion_candidate(self):
        result = self.plan("装作特别高兴的样子")
        self.assertEqual(result.status, "ready", result.reason)
        self.assertEqual(result.expression, "happy")
        self.assertIsNone(result.action)

    def test_expression_negation_question_and_quote_are_not_commands(self):
        for text in ("不要装作很高兴", "装作特别高兴吗？", "他说‘装作很高兴’"):
            self.assertEqual(action_intent.parse_action_intent(text).status, "no_action", text)

    def test_unknown_compound_tail_blocks_parsed_prefix(self):
        intent = action_intent.parse_action_intent("摇头然后回头")
        result = action_planner.build_action_plan(intent)
        self.assertEqual(result.status, "planning")
        self.assertIsNone(result.action)
        self.assertIsNotNone(intent.rejection_reason)

    def test_mixed_sequential_and_simultaneous_relations_need_agent(self):
        for text in ("摇头同时前进然后低头", "先摇头和点头然后前进"):
            intent = action_intent.parse_action_intent(text)
            result = action_planner.build_action_plan(intent)
            self.assertEqual(result.status, "planning", text)
            self.assertIsNone(result.action, text)

    def test_sequential_motion_stops_before_next_gesture(self):
        result = self.plan("前进然后点头")
        self.assertEqual(result.status, "ready", result.reason)
        boundary = result.action["keyframes"][2]
        self.assertEqual(boundary["t"], 1200)
        self.assertEqual(boundary["tracks"], {"linear": 0.0, "turn": 0.0})
        self.assertEqual(action_model.sample(result.action, 1200)["tracks"],
                         {"linear": 0.0, "turn": 0.0})

    def test_sequential_track_directions_have_neutral_gap(self):
        result = self.plan("前进然后后退")
        self.assertEqual(result.status, "ready", result.reason)
        self.assertEqual(action_model.sample(result.action, 1200)["tracks"],
                         {"linear": 0.0, "turn": 0.0})
        self.assertLess(action_model.sample(result.action, 1300)["tracks"]["linear"], 0)

    def test_motion_templates_are_finite_and_parameter_duration_is_exact(self):
        for text, expected in (("前进", 1200), ("前进2秒", 2000)):
            result = self.plan(text)
            self.assertEqual(result.status, "ready", result.reason)
            self.assertFalse(result.action["loop"])
            self.assertEqual(result.action["duration_ms"], expected)
            self.assertEqual(result.action["keyframes"][-1]["tracks"],
                             {"linear": 0.0, "turn": 0.0})

    def test_unsupported_arm_angle_is_not_silently_dropped(self):
        intent = action_intent.parse_action_intent("把左手举高180度")
        self.assertEqual(intent.status, "planning")
        self.assertIn("角度", intent.rejection_reason)
        self.assertIsNone(action_planner.build_action_plan(intent).action)

    def test_head_look_uses_yaw_not_track_turn(self):
        for text, expected in (("看向左边", "look_left"), ("向左看", "look_left"),
                               ("往右看", "look_right")):
            result = self.plan(text)
            self.assertEqual(result.status, "ready", result.reason)
            self.assertEqual(result.action["name"], expected)
            joints = {j for frame in result.action["keyframes"] for j in frame.get("joints", {})}
            self.assertIn("head_yaw", joints)
            self.assertTrue(all("turn" not in frame.get("tracks", {}) for frame in result.action["keyframes"]))

    def test_invalid_duration_is_reported_and_blocks_plan(self):
        intent = action_intent.parse_action_intent("前进31秒")
        self.assertEqual(intent.status, "planning")
        self.assertIn("时长", intent.rejection_reason)
        self.assertIsNone(action_planner.build_action_plan(intent).action)

    def test_parameterized_recall_is_miss(self):
        intent = action_intent.parse_action_intent("慢慢前进")
        finite_forward = {**action_model.builtin_actions()["forward"], "loop": False}
        result = action_planner.adapt_recalled_action(intent, finite_forward)
        self.assertEqual(result.status, "planning")
        self.assertIn("not calibrated", result.reason)

    def test_recalled_forward_cannot_hide_unknown_tail(self):
        for text in ("前进然后回家", "慢慢前进然后回家2秒"):
            intent = action_intent.parse_action_intent(text)
            self.assertTrue(intent.rejection_reason, text)
            result = action_planner.adapt_recalled_action(intent, action_model.builtin_actions()["forward"])
            self.assertEqual(result.status, "planning", text)
            self.assertIsNone(result.action)

    def test_recalled_action_rejects_stop_and_nonplanning_intents(self):
        for text in ("停止", "前进吗？", "不要前进"):
            intent = action_intent.parse_action_intent(text)
            result = action_planner.adapt_recalled_action(intent, action_model.builtin_actions()["forward"])
            self.assertNotEqual(result.status, "ready", text)

    def test_recalled_looping_motion_is_miss_but_finite_correct_motion_is_accepted(self):
        intent = action_intent.parse_action_intent("前进")
        builtin_forward = action_model.builtin_actions()["forward"]
        looped = action_planner.adapt_recalled_action(intent, builtin_forward)
        self.assertEqual(looped.status, "planning")
        self.assertIn("looping", looped.reason)

        finite_forward = {**builtin_forward, "loop": False}
        accepted = action_planner.adapt_recalled_action(intent, finite_forward)
        self.assertEqual(accepted.status, "ready", accepted.reason)
        self.assertFalse(accepted.action["loop"])

        wrong_direction = action_planner.adapt_recalled_action(
            intent, action_model.builtin_actions()["backward"]
        )
        self.assertEqual(wrong_direction.status, "planning")

    def test_unsided_wave_stays_with_agent_planning(self):
        result = self.plan("挥手")
        self.assertEqual(result.status, "planning")
        self.assertIsNone(result.action)


if __name__ == "__main__":
    unittest.main()
