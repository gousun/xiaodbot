from __future__ import annotations

import json
import copy
import os
import tempfile
import unittest

import action_model
import action_policy
from agent_brain import AGENT_TOOLS, AgentBrain
from memory_store import MemoryStore
from fact_recall import recall_user_facts


def tool_call(cid, name, **args):
    return {"id": cid, "type": "function", "function": {
        "name": name, "arguments": json.dumps(args, ensure_ascii=False)}}


def assistant(*calls):
    return {"content": None, "tool_calls": list(calls)}


class FakeAgentClient:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.calls = []

    def complete(self, messages, tools=None):
        self.calls.append({"messages": copy.deepcopy(messages), "tools": copy.deepcopy(tools)})
        return next(self.responses)


class V5ActionContractTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = MemoryStore(os.path.join(self.temp.name, "synthetic.sqlite3"))

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def test_spec_schema_explains_canonical_t_ms_and_hardware_limits(self):
        schema = next(t for t in AGENT_TOOLS if t["function"]["name"] == "build_action")
        spec = schema["function"]["parameters"]["properties"]["spec"]
        frame = spec["properties"]["keyframes"]["items"]
        self.assertEqual(frame["properties"]["t"]["type"], "integer")
        self.assertEqual(frame["properties"]["joints"]["additionalProperties"], False)
        self.assertEqual(frame["properties"]["tracks"]["additionalProperties"], False)
        self.assertIn("frames/time", spec["description"])
        self.assertIn("毫秒", schema["function"]["description"])

    def test_frame_alias_fails_instead_of_silently_returning_builtin(self):
        brain = AgentBrain(self.store, client=FakeAgentClient([]), max_steps=4)
        result = brain._tool_build_action({
            "description": "抬起右手", "name_hint": "wave",
            "spec": {"name": "custom_right_raise", "frames": [
                {"time": 0, "joints": {"right_arm_lift": 90}},
                {"time": 250, "joints": {"right_arm_lift": 130}},
            ]},
        })
        self.assertIn("error", result)
        self.assertIn("keyframes", result["error"])
        self.assertNotIn("action", result)
        bad_frame = brain._tool_build_action({"description": "挥手", "spec": {
            "name": "custom_wave", "keyframes": [{"t": 0, "time": 0,
                                                        "joints": {"right_arm_lift": 90}}]}})
        self.assertIn("error", bad_frame)
        self.assertIn("time is unsupported", bad_frame["validation_errors"][0])
        self.assertIn("error", brain._tool_build_action({"description": "挥手", "spec": "wave"}))

    def test_canonical_custom_frames_repair_and_run_within_four_steps(self):
        client = FakeAgentClient([
            assistant(tool_call("bad", "build_action", description="抬起右手", name_hint="wave",
                                spec={"name": "custom_right_raise", "frames": [
                                    {"time": 0, "joints": {"right_arm_lift": 90}},
                                    {"time": 250, "joints": {"right_arm_lift": 130}},
                                ]})),
            assistant(tool_call("good", "build_action", description="抬起右手", name_hint="wave",
                                spec={"name": "custom_right_raise", "duration_ms": 250,
                                      "keyframes": [
                                          {"t": 0, "joints": {"right_arm_lift": 90}},
                                          {"t": 250, "joints": {"right_arm_lift": 130}},
                                      ]})),
            {"content": "完成", "tool_calls": [tool_call("finish", "finish", reply_text="已抬起右手")]},
        ])
        result = AgentBrain(self.store, client=client, max_steps=4).run("抬起右手")
        self.assertEqual(result["steps"], 3)
        self.assertEqual(result["action_status"], "ready")
        self.assertEqual(result["action"]["name"], "custom_right_raise")
        first_tool_result = [m for m in client.calls[1]["messages"] if m["role"] == "tool"][-1]["content"]
        self.assertIn("canonical keyframes", first_tool_result)

    def test_partial_canonical_frames_keep_motion_and_fill_only_metadata(self):
        brain = AgentBrain(self.store, client=FakeAgentClient([]), max_steps=4)
        result = brain._tool_build_action({
            "description": "快速前进", "name_hint": "forward",
            "spec": {"keyframes": [
                {"t": 0, "tracks": {"linear": 0.9}},
                {"t": 500, "tracks": {"linear": 0.9}},
            ]},
        })
        self.assertNotIn("error", result)
        self.assertEqual(result["action"]["keyframes"][0]["tracks"]["linear"], 0.9)
        self.assertEqual(action_model.validate_action(result["action"]), [])
        self.assertFalse(result["action"]["loop"])

    def test_invalid_explicit_duration_is_not_replaced_by_builtin_metadata(self):
        brain = AgentBrain(self.store, client=FakeAgentClient([]), max_steps=4)
        result = brain._tool_build_action({"description": "前进", "name_hint": "forward",
                                           "spec": {"duration_ms": 0, "keyframes": [{"t": 0,
                                                                                     "tracks": {"linear": 0.5}}]}})
        self.assertIn("error", result)
        self.assertTrue(any("duration_ms" in issue for issue in result["validation_errors"]))

    def test_name_only_builtin_shorthand_stays_supported(self):
        brain = AgentBrain(self.store, client=FakeAgentClient([]), max_steps=4)
        result = brain._tool_build_action({"description": "挥手", "spec": {"name": "wave"}})
        self.assertNotIn("error", result)
        self.assertEqual(result["action"], action_model.builtin_actions()["wave"])

    def test_spin_aliases_are_action_intents_and_cache_coverage(self):
        candidate = action_model.builtin_actions()["turn_left"]
        for phrase in ("转圈", "原地转圈"):
            self.assertTrue(action_policy.has_action_intent(phrase))
            self.assertFalse(action_policy.action_covers_intent(phrase, None))
            self.assertIs(action_policy.authorize_action(phrase, candidate)[0], candidate)

    def test_compound_request_needs_both_tracks_and_arm_channels(self):
        forward = action_model.builtin_actions()["forward"]
        phrase = "边前进边挥手"
        self.assertFalse(action_policy.action_covers_intent(phrase, forward))
        self.assertIsNone(action_policy.authorize_action(phrase, forward)[0])
        full = {"name": "forward_wave", "duration_ms": 400, "loop": False,
                "keyframes": [
                    {"t": 0, "tracks": {"linear": 0.5}, "joints": {"right_arm_lift": 90}},
                    {"t": 400, "tracks": {"linear": 0.5}, "joints": {"right_arm_lift": 125}},
                ]}
        self.assertIs(action_policy.authorize_action(phrase, full)[0], full)
        self.assertTrue(action_policy.action_covers_intent(phrase, full))

    def test_down_head_is_direction_checked(self):
        request = "低下头"
        builtin_up = action_model.builtin_actions()["head_up"]
        self.assertIsNone(action_policy.authorize_action(request, builtin_up)[0])
        custom_down = {"name": "custom_head_lower", "duration_ms": 250,
                       "keyframes": [{"t": 0, "joints": {"head_lift": 90}},
                                     {"t": 250, "joints": {"head_lift": 55}}]}
        self.assertIs(action_policy.authorize_action(request, custom_down)[0], custom_down)
        self.assertTrue(action_policy.action_covers_intent(request, custom_down))
        self.assertIs(action_policy.authorize_action("抬头", builtin_up)[0], builtin_up)
        self.assertEqual(action_policy.authorize_action("点头", action_model.builtin_actions()["nod"])[0],
                         action_model.builtin_actions()["nod"])
        self.assertEqual(action_policy.authorize_action("把头抬起来", builtin_up)[0], builtin_up)
        neutral_head = {"name": "neutral_head", "duration_ms": 200,
                        "keyframes": [{"t": 0, "joints": {"head_lift": 90}},
                                      {"t": 200, "joints": {"head_lift": 90}}]}
        self.assertIsNone(action_policy.authorize_action("把头抬起来", neutral_head)[0])

    def test_hand_raise_phrase_requires_an_arm_and_does_not_alias_head(self):
        hand_raise = {"name": "custom_hand_raise", "duration_ms": 200,
                      "keyframes": [{"t": 0, "joints": {"right_arm_lift": 90}},
                                    {"t": 200, "joints": {"right_arm_lift": 125}}]}
        self.assertEqual(action_policy.authorize_action("把手抬起来", hand_raise)[0], hand_raise)
        self.assertFalse(action_policy.action_covers_intent("把手抬起来", action_model.builtin_actions()["head_up"]))

    def test_pain_plus_reported_exam_is_not_a_robot_spread_command(self):
        left_spread = {"name": "left_spread", "duration_ms": 200,
                       "keyframes": [{"t": 0, "joints": {"left_arm_abduct": 30}},
                                     {"t": 200, "joints": {"left_arm_abduct": 65}}]}
        phrase = "我左手疼，医生说要展开看看"
        self.assertFalse(action_policy.has_action_intent(phrase))
        self.assertIsNone(action_policy.authorize_action(phrase, left_spread)[0])

    def test_first_person_preferences_are_not_action_commands(self):
        for phrase in ("我喜欢挥手", "我最近喜欢向前走", "我平时习惯左转",
                       "请记住我喜欢向前走", "我经常向前走"):
            self.assertFalse(action_policy.has_action_intent(phrase), phrase)
        forward = action_model.builtin_actions()["forward"]
        self.assertTrue(action_policy.has_action_intent("我想让你向前走"))
        self.assertTrue(action_policy.has_action_intent("请挥手"))
        self.assertTrue(action_policy.has_action_intent("我喜欢蓝色，向前走"))
        self.assertEqual(action_policy.authorize_action("我喜欢蓝色，向前走", forward)[0], forward)

    def test_superlative_fear_prefers_explicit_most_fearful_evidence(self):
        self.store.append_turn("user", "我怕黑")
        strongest = self.store.append_turn("user", "我最害怕合成恐惧源甲")
        self.store.append_turn("user", "我也怕打雷")
        result = recall_user_facts("我最怕什么", self.store)
        self.assertEqual(result["source_turn_ids"], [strongest])
        self.assertIn("合成恐惧源甲", result["reply_text"])

    def test_unpunctuated_particle_questions_do_not_replace_facts(self):
        self.store.append_turn("user", "我的生日是合成日期甲吗")
        true_fact = self.store.append_turn("user", "我的生日是合成日期乙")
        self.store.append_turn("user", "我现在是合成职业甲吗")
        current = self.store.append_turn("user", "我生日是哪天")
        result = recall_user_facts("我生日是哪天", self.store, exclude_turn_id=current)
        self.assertEqual(result["source_turn_ids"], [true_fact])

    def test_superlative_aversion_stays_in_its_topic(self):
        strongest = self.store.append_turn("user", "我最讨厌合成厌恶对象甲")
        result = recall_user_facts("我最讨厌什么", self.store)
        self.assertEqual(result["source_turn_ids"], [strongest])

    def test_supported_head_yaw_is_distinct_from_pitch_and_track_turn(self):
        nod = action_model.builtin_actions()["nod"]
        shake = action_model.builtin_actions()["shake_head"]
        for phrase in ("摇头", "摇摇头", "左右摇头", "左右转头"):
            self.assertTrue(action_policy.has_action_intent(phrase), phrase)
            self.assertIs(action_policy.authorize_action(phrase, shake)[0], shake)
            self.assertTrue(action_policy.action_covers_intent(phrase, shake))
            candidate, reason = action_policy.authorize_action(phrase, nod)
            self.assertIsNone(candidate, phrase)
            self.assertIn("head_lift", reason)
        left_head = action_model.builtin_actions()["head_left"]
        self.assertIs(action_policy.authorize_action("把头往左转", left_head)[0], left_head)
        self.assertIsNone(action_policy.authorize_action("把头往左转", action_model.builtin_actions()["turn_left"])[0])
        turn = action_model.builtin_actions()["turn_left"]
        self.assertEqual(action_policy.authorize_action("向左转", turn)[0], turn)
        self.assertTrue(action_policy.action_covers_intent("向左转", turn))
        for phrase in ("你会摇头吗？", "他说摇头", "不要摇头"):
            self.assertFalse(action_policy.has_action_intent(phrase), phrase)

    def test_explicit_decline_finishes_truthfully_and_requires_reason(self):
        reason = "本次不执行该动作。"
        client = FakeAgentClient([assistant(tool_call(
            "decline", "finish", reply_text="已经摇头", summary="不支持",
            decline_action=True, decline_reason=reason))])
        result = AgentBrain(self.store, client=client, max_steps=4).run("摇摇头")
        self.assertEqual(result["steps"], 1)
        self.assertFalse(result["steps_exhausted"])
        self.assertIsNone(result["action"])
        self.assertEqual(result["action_status"], "not_executed")
        self.assertTrue(result["required_action_missing"])
        self.assertEqual(result["action_rejection_reason"], reason)
        self.assertEqual(result["reply_text"], "未执行：" + reason)

        invalid = AgentBrain(self.store, client=FakeAgentClient([]), max_steps=4)._tool_finish(
            {"decline_action": True, "reply_text": "不能做"})
        self.assertIn("error", invalid)
        self.assertIn("decline_reason is required", invalid["error"])

    def test_successful_finish_is_terminal_for_same_batch_tool_calls(self):
        remember = tool_call("late-write", "remember", index_path="motion/shake",
                             label="shake", description="合成测试动作",
                             title="摇头动作", keywords="摇头,左右转头,摇摇头",
                             reply_text="挥手", action="wave")
        build = tool_call("late-build", "build_action", description="挥手", name_hint="wave")
        decline = tool_call("decline", "finish", reply_text="已挥手", summary="拒绝",
                            decline_action=True, decline_reason="当前硬件不支持，未执行。")
        client = FakeAgentClient([assistant(decline, build, remember)])
        result = AgentBrain(self.store, client=client, max_steps=4).run("挥手")
        self.assertEqual(result["steps"], 1)
        self.assertTrue(result["required_action_missing"])
        self.assertIsNone(result["action"])
        self.assertEqual(result["action_status"], "not_executed")
        self.assertEqual(self.store.list_memories(limit=10), [])
        # A later build must not repopulate action, and a later write must not
        # reach storage after this successful finish.

    def test_ordinary_successful_finish_also_ignores_later_write(self):
        remember = tool_call("late-write", "remember", index_path="greeting/hello",
                             label="hello", description="招呼",
                             title="问候", keywords="你好,您好,嗨,在吗,早上好",
                             reply_text="你好")
        client = FakeAgentClient([assistant(
            tool_call("finish", "finish", reply_text="你好", summary="完成"), remember)])
        result = AgentBrain(self.store, client=client, max_steps=4).run("你好")
        self.assertEqual(result["steps"], 1)
        self.assertFalse(result["memory_created"])
        self.assertEqual(self.store.list_memories(limit=10), [])


if __name__ == "__main__":
    unittest.main()
