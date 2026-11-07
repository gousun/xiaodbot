import threading
import unittest
from copy import deepcopy

import action_model
import action_policy
import test_pipeline
from action_intent import parse_action_intent
from pipeline import _action_display_label, _action_memory_metadata, _action_plan_reply


class ActionRecoveryContractTests(unittest.TestCase):
    def test_backward_alias_is_authorized_but_not_negative_question_or_report(self):
        action = action_model.builtin_actions()["backward"]
        intent = parse_action_intent("往回走")
        self.assertEqual(intent.clauses[0].direction, "backward")
        candidate, reason = action_policy.authorize_action("往回走", action)
        self.assertIsNotNone(candidate, reason)
        for text in ("不要往回走", "往回走吗？", "他说‘往回走’", "往回看看"):
            self.assertEqual(parse_action_intent(text).status, "no_action", text)
            candidate, _ = action_policy.authorize_action(text, action)
            self.assertIsNone(candidate, text)

    def test_locationless_return_asks_for_location_without_treating_reports_as_commands(self):
        for text in ("回到原位", "回家", "请回到原位", "请回家"):
            intent = parse_action_intent(text)
            self.assertEqual(intent.status, "ambiguous", text)
            self.assertIn("定位", intent.clarification)
        for text in ("不要回家", "回家吗？", "他说‘回到原位’", "我准备回家"):
            self.assertEqual(parse_action_intent(text).status, "no_action", text)

    def test_ready_reply_names_candidate_without_claiming_execution(self):
        text = _action_plan_reply(status="ready", action=action_model.builtin_actions()["head_up"])
        self.assertEqual(text, "收到，抬头动作已准备好。")
        self.assertNotRegex(text, r"已执行|已经执行|已下发|已经下发")

    def test_action_labels_ignore_names_and_do_not_collapse_mixed_channels(self):
        forward_named_backward = deepcopy(action_model.builtin_actions()["forward"])
        forward_named_backward["name"] = "backward"
        self.assertEqual(_action_display_label(forward_named_backward), "前进")

        mixed = deepcopy(action_model.builtin_actions()["head_up"])
        mixed["name"] = "backward"
        mixed["keyframes"][0]["tracks"] = {"linear": 0.5}
        self.assertEqual(_action_display_label(mixed), "组合动作")

        self.assertEqual(
            _action_plan_reply(status="ready", action=forward_named_backward),
            "收到，前进动作已准备好。",
        )

    def test_display_label_uses_parsed_relation_for_compounds(self):
        combined = action_model.builtin_actions()["head_up"]
        self.assertEqual(_action_display_label(combined, "抬头并往回走"), "抬头同时后退")
        self.assertEqual(_action_display_label(combined, "抬头然后往回走"), "抬头然后后退")


class ActionMemoryMetadataTests(unittest.TestCase):
    setUp = test_pipeline.PipelineTestCase.setUp
    tearDown = test_pipeline.PipelineTestCase.tearDown
    pipeline = test_pipeline.PipelineTestCase.pipeline

    def test_new_action_records_have_specific_search_metadata_and_keep_specs(self):
        p = self.pipeline()
        specs = (
            ("抬头", action_model.builtin_actions()["head_up"]),
            ("快速前进1.5秒", action_model.builtin_actions()["forward"]),
            ("向左转", action_model.builtin_actions()["turn_left"]),
        )
        stored = []
        for request, spec in specs:
            title, keywords = _action_memory_metadata(spec, request)
            memory_id, _ = p._memorize_action(
                reply_text="动作候选已准备好", action=spec, expression=None,
                memory_id=None, route_path=None, outcome="miss", intent_text=request,
            )
            memory = self.store.get_memory(memory_id)
            self.assertEqual(memory["title"], title)
            self.assertEqual(memory["keywords"], keywords)
            self.assertEqual(memory["action"], spec)
            stored.append((title, keywords))
        self.assertEqual(len({title for title, _ in stored}), 3)
        self.assertIn("快速", stored[1][0])
        self.assertIn("1500毫秒", stored[1][1])

    def test_updates_rewrite_metadata_only_in_action_index(self):
        p = self.pipeline()
        old_action = action_model.builtin_actions()["head_up"]
        new_action = action_model.builtin_actions()["forward"]
        user_path = self.store.ensure_path(["user_info"])
        user_id = self.store.create_memory(
            user_path, "用户身份事实", reply_text="用户说过的原话",
            keywords="事实关键词", action=old_action,
        )
        p._memorize_action(
            reply_text="改成动作回复", action=new_action, expression=None,
            memory_id=user_id, route_path=None, outcome="miss", intent_text="前进",
        )
        user_memory = self.store.get_memory(user_id)
        self.assertEqual(user_memory["title"], "用户身份事实")
        self.assertEqual(user_memory["keywords"], "事实关键词")
        self.assertEqual(user_memory["reply_text"], "改成动作回复")

        action_path = self.store.ensure_path(["action", "test"])
        action_id = self.store.create_memory(
            action_path, "旧动作标签", reply_text="旧动作回复",
            keywords="旧动作词", action=old_action,
        )
        p._memorize_action(
            reply_text="新动作回复", action=new_action, expression=None,
            memory_id=action_id, route_path=None, outcome="miss", intent_text="前进",
        )
        action_memory = self.store.get_memory(action_id)
        expected_title, expected_keywords = _action_memory_metadata(new_action, "前进")
        self.assertEqual(action_memory["title"], expected_title)
        self.assertEqual(action_memory["keywords"], expected_keywords)

        # Same-action legacy memories retain their old empty metadata.
        same_id = self.store.create_memory(
            action_path, "legacy", reply_text="legacy", keywords="", action=old_action,
        )
        p._memorize_action(
            reply_text="ignored", action=old_action, expression=None,
            memory_id=same_id, route_path=None, outcome="hit", intent_text="抬头",
        )
        self.assertEqual(self.store.get_memory(same_id)["title"], "legacy")
        self.assertEqual(self.store.get_memory(same_id)["keywords"], "")

    def test_persona_prompt_uses_authoritative_six_joint_capability(self):
        p = self.pipeline()
        prompt = p._build_persona_evolve_prompt("现有人格")
        self.assertIn(action_model.JOINT_RULES_TEXT, prompt)
        self.assertNotIn("头部只能上抬、不能左右转", prompt)
        self.assertIn("不得编造用户没说过的事", prompt)


class ActionFeedbackTests(unittest.TestCase):
    setUp = test_pipeline.PipelineTestCase.setUp
    tearDown = test_pipeline.PipelineTestCase.tearDown
    pipeline = test_pipeline.PipelineTestCase.pipeline

    def test_refused_and_exhausted_action_feedback_is_separate_from_spoken_reply(self):
        p = self.pipeline()
        for result, expected in (
            ({"action": action_model.builtin_actions()["backward"]}, "ready"),
            ({"action": None, "action_status": "not_executed",
              "action_rejection_reason": "动作候选未通过方向校验"}, "refused"),
            ({"action": None, "steps_exhausted": True}, "failed"),
        ):
            events = []
            spoken = "我正在安排。"
            diagnostic = p._enqueue_pending_action(
                "往回走", spoken, result,
                emit=lambda kind, data: events.append((kind, data)),
            )
            ready = [data for kind, data in events if kind == "action.ready"]
            self.assertEqual(len(ready), 1)
            feedback = ready[0]["action_feedback"]
            self.assertEqual(feedback["status"], expected)
            self.assertTrue(feedback["text"])
            self.assertEqual(spoken, "我正在安排。")
            self.assertEqual(diagnostic["action_feedback"]["status"], expected)
            if expected == "ready":
                queued = p.take_pending_actions()
                self.assertEqual(len(queued), 1)
                self.assertEqual(queued[0]["reply_text"], spoken)
                self.assertNotIn("action_feedback", queued[0])
            else:
                self.assertEqual(p.pending_action_count(), 0)

    def test_timeout_feedback_is_terminal_and_cancellation_does_not_enqueue(self):
        class TimeoutAgent:
            def handle_miss(self, user_text, *, history=None):
                raise TimeoutError("mock timeout")

        events = []
        p = self.pipeline(agent=TimeoutAgent())
        thread = p._spawn_background_agent(
            "往回走", "我正在安排。", None,
            emit=lambda kind, data: events.append((kind, data)),
        )
        thread.join(2)
        completions = [data for kind, data in events if kind == "action.complete"]
        self.assertEqual(len(completions), 1)
        self.assertEqual(completions[0]["action_feedback"]["status"], "failed")
        self.assertEqual(p.pending_action_count(), 0)

        cancelled = threading.Event()
        cancelled.set()
        cancel_events = []
        diagnostic = p._enqueue_pending_action(
            "往回走", "我正在安排。", {"action": action_model.builtin_actions()["backward"]},
            cancel_event=cancelled,
            emit=lambda kind, data: cancel_events.append((kind, data)),
        )
        self.assertEqual(diagnostic["action_feedback"]["status"], "cancelled")
        self.assertFalse(any(kind == "action.ready" for kind, _ in cancel_events))
        self.assertEqual(p.pending_action_count(), 0)


if __name__ == "__main__":
    unittest.main()
