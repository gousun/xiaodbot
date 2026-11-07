import unittest

import action_intent
import action_planner
import action_model
import test_pipeline


class ActionClarificationRegressionTests(unittest.TestCase):
    def parse(self, text):
        return action_intent.parse_action_intent(text)

    def test_stance_spin_and_step_counts_preflight_to_clarification(self):
        expected = {
            "站好": "ambiguous",
            "站直": "ambiguous",
            "原地转圈": "ambiguous",
            "自己转一圈呗": "ambiguous",
            "往左转两圈": "ambiguous",
            "向前走三步然后停下": "ambiguous",
        }
        for text, status in expected.items():
            intent = self.parse(text)
            self.assertEqual(intent.status, status, text)
            self.assertTrue(intent.clarification, text)
            self.assertIsNone(action_planner.build_action_plan(intent).action, text)

    def test_quotes_questions_and_negations_do_not_become_actions(self):
        for text in ("站好？", "他说‘站直’", "不要站好", "要不要原地转圈？",
                     "他说‘自己转一圈’", "不要转圈", "向前走三步吗？", "不要走三步"):
            self.assertEqual(self.parse(text).status, "no_action", text)

    def test_reported_or_descriptive_stance_is_not_a_command(self):
        for text in ("我在写一个叫站好的小说", "我朋友喜欢站好", "我爸说让我站直"):
            self.assertEqual(self.parse(text).status, "no_action", text)

    def test_finger_open_is_unsupported_and_arm_spread_is_not_guessed(self):
        for text in ("张开手指", "把右手张开", "把左手张开"):
            self.assertEqual(self.parse(text).status, "unsupported", text)
        self.assertEqual(self.parse("把胳膊张开").status, "ambiguous")
        self.assertEqual(self.parse("张开左臂").status, "unsupported")
        self.assertEqual(self.parse("把胳膊举高点").status, "ambiguous")

    def test_direction_turn_aliases_use_only_existing_bounded_turn_templates(self):
        for text, direction, name in (("朝左边拐个弯", "left", "turn_left"),
                                      ("向右边拐", "right", "turn_right"),
                                      ("麻烦向左边拐一下", "left", "turn_left"),
                                      ("往右边拐一下", "right", "turn_right")):
            intent = self.parse(text)
            plan = action_planner.build_action_plan(intent)
            self.assertEqual(intent.clauses[0].direction, direction)
            self.assertEqual(plan.status, "ready", plan.reason)
            self.assertEqual(plan.action["name"], name)
            self.assertFalse(plan.action["loop"])
            self.assertEqual(action_model.validate_action(plan.action), [])

    def test_soft_unsided_arm_raise_asks_for_side_without_proposing_both_arms(self):
        for text in ("稍微抬一下胳膊", "轻轻地抬一下胳膊", "缓慢地抬一下胳膊",
                     "举起手臂", "轻轻地举起手臂"):
            intent = self.parse(text)
            self.assertEqual(intent.status, "ambiguous", text)
            self.assertIn("哪只手", intent.clarification, text)
            self.assertIsNone(action_planner.build_action_plan(intent).action, text)
        for text in ("稍微抬一下胳膊吗？", "他说‘轻轻地抬一下胳膊’", "不要缓慢地抬胳膊"):
            self.assertEqual(self.parse(text).status, "no_action", text)

    def test_unordered_compound_does_not_execute_first_action(self):
        intent = self.parse("举起右手抬头看上面")
        self.assertEqual(intent.status, "ambiguous")
        self.assertIsNone(action_planner.build_action_plan(intent).action)

    def test_explicitly_ordered_compound_remains_supported(self):
        for text in ("抬右手然后抬头", "我想让你先抬右手然后抬头"):
            plan = action_planner.build_action_plan(self.parse(text))
            self.assertEqual(plan.status, "ready", plan.reason)
            self.assertEqual(action_model.validate_action(plan.action), [])


class MixedFactActionRegressionTests(unittest.TestCase):
    setUp = test_pipeline.PipelineTestCase.setUp
    tearDown = test_pipeline.PipelineTestCase.tearDown
    pipeline = test_pipeline.PipelineTestCase.pipeline

    def test_explicit_fact_is_saved_while_ambiguous_stance_is_clarified(self):
        pipeline = self.pipeline(config={"pipeline": {"action_templates_enabled": True}})
        result = pipeline.process("记住我叫小明，站好")
        self.assertIsNone(result.action)
        self.assertIn("姿势", result.reply_text)
        memories = self.store.find_memories("user_info", include_descendants=True)
        self.assertTrue(any("小明" in str(m.get("keywords", "")) for m in memories))

    def test_disabled_templates_and_force_agent_cannot_bypass_ambiguous_guard(self):
        agent = test_pipeline.FakeAgent(
            result={**test_pipeline.AGENT_RESULT, "action": action_model.builtin_actions()["forward"]}
        )
        pipeline = self.pipeline(
            agent=agent, config={"pipeline": {"action_templates_enabled": False}}
        )
        result = pipeline.process("站直", force_agent=True)
        self.assertEqual(len(agent.miss_calls), 0)
        self.assertIsNone(result.action)
        self.assertIn("姿势", result.reply_text)


if __name__ == "__main__":
    unittest.main()
