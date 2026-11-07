from __future__ import annotations

import unittest
from types import SimpleNamespace

import decision_cloudflare
from agent_decider import AgentDecider, DecisionPolicy, TurnToken, build_questions, build_tool_request


def noul(value: float) -> dict:
    return {"type": "noul", "noul": value}


class StubAdapter:
    def __init__(self, answers):
        self.answers = answers
        self.questions = None

    def decide(self, state, questions, *, images=None):
        self.questions = dict(questions)
        return SimpleNamespace(answers=self.answers)


class PlanActionQuestionTests(unittest.TestCase):
    def test_cloud_schema_has_five_routing_questions_and_eye_choice(self):
        questions = build_questions()
        self.assertEqual(set(questions), {
            "use_camera", "end_session", "retrieve_memory",
            "face_enroll", "memory_attribution", "eye_expression",
        })
        validated = decision_cloudflare._validate_questions(questions)
        self.assertEqual(set(validated), set(questions))

    def test_action_score_is_optional_and_never_consumed(self):
        for answers in (
            {"use_camera": noul(0.2), "end_session": noul(0.1),
             "retrieve_memory": noul(0.1)},
            {"use_camera": noul(0.2), "end_session": noul(0.1),
             "retrieve_memory": noul(0.1), "plan_action": noul(1.0)},
        ):
            with self.subTest(has_legacy_score="plan_action" in answers):
                adapter = StubAdapter(answers)
                decision = AgentDecider(adapter=adapter).decide(
                    TurnToken(1, "t"), "挥挥手")
                self.assertEqual(set(adapter.questions), set(build_questions()))
                self.assertTrue(decision.available)
                self.assertFalse(decision.plan_action)
                self.assertNotIn("plan_action", decision.confidence)
        self.assertEqual(DecisionPolicy().action_threshold, 0.6)

    def test_tool_request_never_routes_action_plan(self):
        adapter = StubAdapter({
            "use_camera": noul(0.9), "end_session": noul(0.1),
            "retrieve_memory": noul(0.9), "plan_action": noul(1.0),
        })
        decision = AgentDecider(adapter=adapter).decide(
            TurnToken(2, "t9"), "看看画面并挥手")
        request = build_tool_request(decision, "看看画面并挥手")
        self.assertEqual(request["camera"]["purpose"], "visual_question")
        self.assertEqual(request["memory_query"]["limit"], 5)
        self.assertNotIn("action_plan", request)


if __name__ == "__main__":
    unittest.main(verbosity=2)
