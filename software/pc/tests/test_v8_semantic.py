import os
import tempfile
import unittest

import action_policy
import action_model
import fact_recall
from action_model import builtin_actions
from fact_recall import recall_user_facts
from laya_client import RouteResult
from memory_store import MemoryStore
from pipeline import ProcessingPipeline


def turn_action(*directions):
    names = {"left": 0.6, "right": -0.6}
    keyframes = []
    for index, direction in enumerate(directions):
        keyframes.append({"t": index * 400, "tracks": {"linear": 0, "turn": names[direction]}})
    return {"name": "synthetic_turn_sequence", "duration_ms": max(1, (len(directions) - 1) * 400),
            "loop": False, "keyframes": keyframes}


class _MissLaya:
    def __init__(self):
        self.calls = []

    def route_text(self, text, store, config=None):
        self.calls.append(text)
        return RouteResult(hit=False, path=None, memory=None, confidence=0.1,
                           need_agent=False, trace=[], reason="synthetic miss")


class _Reply:
    def __init__(self):
        self.calls = []

    def generate_with_fallback(self, user_text, memory=None, **kwargs):
        self.calls.append(memory)
        return ((memory or {}).get("reply_text") or "好", False)


class _Agent:
    def __init__(self):
        self.calls = []

    def handle_miss(self, text, **kwargs):
        self.calls.append(text)
        return {"reply_text": "好的", "action": None, "memory_id": None,
                "expression": None, "steps": 1, "changes": []}


class V8SemanticTests(unittest.TestCase):
    def test_numeric_question_recalls_user_source_not_favorite_number_memory(self):
        with tempfile.TemporaryDirectory() as temp:
            store = MemoryStore(os.path.join(temp, "synthetic.sqlite3"))
            try:
                store.ensure_path("user_info/numbers", description="synthetic number facts")
                store.create_memory("user_info/numbers", "喜欢的数字十三", keywords="喜欢数字,数字十三",
                                    reply_text="喜欢数字是十三")
                source_id = store.append_turn("user", "我的幸运数字是42")
                before = store.stats()
                for query in ("我的幸运数字是几", "我的幸运数字为几呢",
                              "我的幸运数字是几。", "我的幸运数字为几！"):
                    result = recall_user_facts(query, store)
                    self.assertIsNotNone(result, query)
                    self.assertIn("幸运数字是42", result["reply_text"])
                    self.assertNotIn("十三", result["reply_text"])
                    self.assertEqual(result["source_turn_ids"], [source_id])
                    self.assertIsNone(result["action"])
                    self.assertEqual(store.stats(), before)  # recall is read-only
                self.assertTrue(fact_recall._is_user_assertion("我的幸运数字是42！"))
            finally:
                store.close()

    def test_numeric_recall_pipeline_is_read_only_and_never_dispatches_decoy_action(self):
        with tempfile.TemporaryDirectory() as temp:
            store = MemoryStore(os.path.join(temp, "synthetic.sqlite3"))
            try:
                store.ensure_path("user_info/numbers", description="synthetic number facts")
                store.create_memory("user_info/numbers", "喜欢的数字十三", keywords="幸运数字,喜欢数字",
                                    reply_text="幸运数字是十三", action=None)
                source_id = store.append_turn("user", "我的幸运数字是42")
                memory_count = store.stats()["memories"]
                laya, reply, agent = _MissLaya(), _Reply(), _Agent()
                runner = ProcessingPipeline(store, laya=laya, reply=reply, agent=agent)
                result = runner.process("我的幸运数字是几")
                self.assertIn("幸运数字是42", result.reply_text)
                self.assertNotIn("十三", result.reply_text)
                self.assertIsNone(result.memory_id)
                self.assertIsNone(result.action)
                self.assertFalse(laya.calls)
                self.assertFalse(agent.calls)
                self.assertEqual(store.stats()["memories"], memory_count)
                self.assertIn(str(source_id), reply.calls[0]["notes"])
            finally:
                store.close()

    def test_turn_sequence_must_match_real_track_order(self):
        left_then_right = turn_action("left", "right")
        right_then_left = turn_action("right", "left")
        no_loop = dict(left_then_right)
        no_loop.pop("loop")  # absent loop defaults to false for custom specs
        self.assertEqual(action_policy.authorize_action("先左转再右转", no_loop)[0], no_loop)
        self.assertTrue(action_policy.action_covers_intent("先左转再右转", no_loop))
        for phrase, correct, wrong in (
            ("先左转再右转", left_then_right, right_then_left),
            ("先左转然后右转", left_then_right, right_then_left),
            ("先右转再左转", right_then_left, left_then_right),
            ("先右转然后左转", right_then_left, left_then_right),
        ):
            selected, reason = action_policy.authorize_action(phrase, wrong)
            self.assertIsNone(selected, phrase)
            self.assertIn("turn order", reason)
            self.assertFalse(action_policy.action_covers_intent(phrase, wrong))
            self.assertEqual(action_policy.authorize_action(phrase, correct)[0], correct)
            self.assertTrue(action_policy.action_covers_intent(phrase, correct))

    def test_sequencing_gate_does_not_apply_to_other_or_nonaffirmative_text(self):
        self.assertEqual(action_policy._requested_turn_sequence("左转 右转"), [])
        self.assertEqual(action_policy._requested_turn_sequence("点个头"), [])
        self.assertEqual(action_policy._requested_turn_sequence("讲个笑话"), [])
        self.assertEqual(action_policy._requested_turn_sequence("一边左转一边点头"), [])
        parallel = {"name": "turn_and_nod", "duration_ms": 200, "loop": False,
                    "keyframes": [
                        {"t": 0, "tracks": {"turn": 0.5}, "joints": {"head_lift": 90}},
                        {"t": 100, "tracks": {"turn": 0.5}, "joints": {"head_lift": 120}},
                        {"t": 200, "tracks": {"turn": 0.5}, "joints": {"head_lift": 90}},
                    ]}
        self.assertEqual(action_policy.authorize_action("一边左转一边点头", parallel)[0], parallel)
        turn = turn_action("left", "right")
        for text in ("你先左转再右转吗？", "他说先左转再右转", "不要先左转再右转"):
            self.assertFalse(action_policy.has_action_intent(text), text)
            self.assertIsNone(action_policy.authorize_action(text, turn)[0], text)
        nod = builtin_actions()["nod"]
        self.assertEqual(action_policy.authorize_action("点个头", nod)[0], nod)

    def test_six_axis_model_and_head_yaw_authorization(self):
        import action_model
        from laya_client import _action_driven_parts

        self.assertIn("head_yaw", action_model.JOINTS)
        valid_yaw = {"name": "yaw_range", "duration_ms": 500, "loop": False,
                     "keyframes": [{"t": 0, "joints": {"head_yaw": 90}},
                                   {"t": 500, "joints": {"head_yaw": 180}}]}
        invalid_yaw = {"name": "yaw_out_of_range", "duration_ms": 500,
                       "keyframes": [{"t": 0, "joints": {"head_yaw": 181}}]}
        self.assertEqual(action_model.validate_action(valid_yaw), [])
        self.assertTrue(action_model.validate_action(invalid_yaw))
        builtins = builtin_actions()
        self.assertEqual(action_model.validate_action(builtins["shake_head"]), [])
        self.assertEqual(_action_driven_parts(builtins["head_left"]), (False, True))
        self.assertEqual(_action_driven_parts(builtins["head_right"]), (False, True))
        from llm_reply import HARDWARE_RULES
        self.assertIn("head_yaw", HARDWARE_RULES)
        self.assertNotIn("设备没有 head_yaw", HARDWARE_RULES)
        yaw_memory = {"action": builtins["head_left"], "title": "向左看", "keywords": "向左看",
                      "reply_text": "向左看"}
        from laya_client import judge_hit
        self.assertTrue(judge_hit("看向左边", yaw_memory)[0])
        self.assertEqual(judge_hit("挥手", yaw_memory)[1], "part_mismatch_arm")
        self.assertEqual(action_policy.authorize_action("摇头", builtins["shake_head"])[0], builtins["shake_head"])
        self.assertEqual(action_policy.authorize_action("摇摇头表示不知道", builtins["shake_head"])[0], builtins["shake_head"])
        self.assertTrue(action_policy.has_action_intent("摇摇头表示不然后往前走"))
        self.assertEqual(action_policy.authorize_action("看向左边", builtins["head_left"])[0], builtins["head_left"])
        self.assertEqual(action_policy.authorize_action("往右边看看", builtins["head_right"])[0], builtins["head_right"])
        self.assertEqual(action_policy.authorize_action("向左转头", builtins["head_left"])[0], builtins["head_left"])
        self.assertEqual(action_policy.authorize_action("头转向左边", builtins["head_left"])[0], builtins["head_left"])
        self.assertEqual(action_policy.authorize_action("头转向左", builtins["head_left"])[0], builtins["head_left"])
        self.assertEqual(action_policy.authorize_action("把头转向右边", builtins["head_right"])[0], builtins["head_right"])
        neutral_yaw = {"name": "neutral_yaw", "duration_ms": 100,
                       "keyframes": [{"t": 0, "joints": {"head_yaw": 90}}]}
        self.assertIsNone(action_policy.authorize_action("摇头", neutral_yaw)[0])
        self.assertEqual(action_policy.authorize_action("看向左边", builtins["look_left"])[0], builtins["look_left"])
        self.assertEqual(action_policy.authorize_action("看向右边", builtins["look_right"])[0], builtins["look_right"])
        self.assertIsNone(action_policy.authorize_action("向左转头", turn_action("left"))[0])
        self.assertIsNone(action_policy.authorize_action("看向左边", turn_action("left"))[0])
        self.assertIsNone(action_policy.authorize_action("摇头", builtins["nod"])[0])
        self.assertIsNone(action_policy.authorize_action("点头", builtins["shake_head"])[0])
        self.assertFalse(action_policy.has_action_intent("他刚才说摇头"))
        self.assertFalse(action_policy.has_action_intent("摇头吗？"))
        self.assertFalse(action_policy.has_action_intent("不要摇头"))
        self.assertIsNone(action_policy.authorize_action("请不要摇头表示不知道", builtins["shake_head"])[0])
        self.assertIsNone(action_policy.authorize_action("转头", {"name": "invalid", "keyframes": []})[0])
        for text, side in (("向左转", "left"), ("往左拐", "left"), ("朝右边拐", "right")):
            self.assertIsNone(action_policy._head_yaw_request(text), text)
            self.assertEqual(action_policy.authorize_action(text, turn_action(side))[0], turn_action(side))

    def test_yaw_and_tracks_compound_requires_both_channels(self):
        yaw_only = builtin_actions()["shake_head"]
        combo = {"name": "forward_shake_head", "duration_ms": 900, "loop": False,
                 "keyframes": []}
        for frame in yaw_only["keyframes"]:
            combo["keyframes"].append({"t": frame["t"], "tracks": {"linear": 0.4, "turn": 0},
                                        "joints": dict(frame.get("joints", {}))})
        self.assertIsNone(action_policy.authorize_action("摇摇头，然后往前走", yaw_only)[0])
        self.assertEqual(action_policy.authorize_action("摇摇头，然后往前走", combo)[0], combo)
        self.assertEqual(action_policy.authorize_action("摇摇头表示不然后往前走", combo)[0], combo)
        self.assertEqual(action_policy.authorize_action("摇头表示不，然后前进", combo)[0], combo)
        pitch_only = builtin_actions()["nod"]
        self.assertFalse(action_policy.action_covers_intent("摇头", pitch_only))
        self.assertTrue(action_policy.action_covers_intent("点头", pitch_only))
        head_and_track = {"name": "head_left_track_right", "duration_ms": 500, "loop": False,
            "keyframes": [{"t": 0, "tracks": {"linear": 0, "turn": -0.5}, "joints": {"head_yaw": 90}},
                          {"t": 500, "tracks": {"linear": 0, "turn": -0.5}, "joints": {"head_yaw": 120}}]}
        opposite_track = {"name": "head_left_track_left", "duration_ms": 500, "loop": False,
            "keyframes": [{"t": 0, "tracks": {"linear": 0, "turn": 0.5}, "joints": {"head_yaw": 90}},
                          {"t": 500, "tracks": {"linear": 0, "turn": 0.5}, "joints": {"head_yaw": 120}}]}
        no_yaw = turn_action("right")
        command = "向左转头，履带向右转"
        self.assertEqual(action_policy.authorize_action(command, head_and_track)[0], head_and_track)
        self.assertFalse(action_policy.action_covers_intent(command, opposite_track))
        self.assertIsNone(action_policy.authorize_action(command, no_yaw)[0])
        self.assertTrue(action_model.validate_action({"name": "bad", "duration_ms": 1,
            "keyframes": [{"t": 0, "joints": {"waist_yaw": 90}}]}))


if __name__ == "__main__":
    unittest.main()
