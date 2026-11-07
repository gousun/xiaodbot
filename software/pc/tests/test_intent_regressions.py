import os
import tempfile
import threading
import unittest

import action_model
from action_policy import action_covers_intent, authorize_action, has_action_intent, is_stop_request
import pipeline
from app_runtime import AppRuntime
from laya_client import RouteResult
from memory_store import MemoryStore
from pipeline import ProcessingPipeline


class _RuntimeStopPipeline:
    def __init__(self):
        self.entered = threading.Event()
        self.cleared = 0
        self.calls = []

    def process(self, text, *, cancel_event=None, **kwargs):
        self.calls.append(text)
        self.entered.set()
        if cancel_event is not None:
            cancel_event.wait(2)
        return {"reply_text": "已处理", "metrics": {}}

    def process_stop_result(self, text):
        return {"reply_text": "已停止", "metrics": {}, "action": None}

    def clear_pending_actions(self):
        self.cleared += 1


class _MissLaya:
    def route_text(self, text, store, config=None):
        return RouteResult(hit=False, path=None, memory=None, confidence=0.1,
                           need_agent=False, trace=[], reason="synthetic miss")


class _Reply:
    def generate_with_fallback(self, user_text, **kwargs):
        return ("好", False)


class _Agent:
    def __init__(self):
        self.calls = []

    def handle_miss(self, user_text, **kwargs):
        self.calls.append(user_text)
        return {"reply_text": "好的", "action": None, "memory_id": None,
                "expression": None, "steps": 1, "changes": []}


class V7IntentRegressionTests(unittest.TestCase):
    def test_motion_holds_stop_but_question_quote_and_personal_negation_do_not(self):
        for text in ("先别走", "请先不要走了", "别继续前进", "原地待着别动吧"):
            self.assertTrue(is_stop_request(text), text)
        for text in ("我不想走", "你为什么先别走？", "他说先别走", "不要停",
                     "停车场在哪里", "我住停车场旁"):
            self.assertFalse(is_stop_request(text), text)

    def test_point_nod_and_fact_share_pipeline_action_classifier(self):
        text = "点个头，顺便记住我喜欢的数字是九"
        nod = action_model.builtin_actions()["nod"]
        self.assertTrue(has_action_intent(text))
        self.assertTrue(pipeline._has_action_intent(text))
        self.assertEqual(authorize_action(text, nod)[0], nod)
        for phrase in ("你要点个头吗？", "他说点个头", "不要点个头"):
            self.assertFalse(has_action_intent(phrase), phrase)

    def test_runtime_stop_phrases_cancel_active_turn_and_emit_bridge_stop(self):
        for phrase in ("先别走", "原地待着别动", "站住"):
            pipe = _RuntimeStopPipeline()
            runtime = AppRuntime(pipe)
            try:
                running = runtime.submit("active animation")
                self.assertTrue(pipe.entered.wait(1))
                stopped_id = runtime.submit(phrase)
                self.assertEqual(runtime.wait_turn(stopped_id, 1)["status"], "done")
                self.assertEqual(runtime.turn_status(running), "cancelled")
                self.assertEqual(pipe.cleared, 1)
                self.assertIn("stop", [event["type"] for event in runtime.events_after(0)[0]])
                self.assertEqual(pipe.calls, ["active animation"])
            finally:
                runtime.close()

    def test_station_stop_keeps_quote_question_and_negation_guards(self):
        self.assertTrue(is_stop_request("站住"))
        for text in ("你会站住吗？", "他说‘站住’", "不要站住"):
            self.assertFalse(is_stop_request(text), text)

    def test_motion_then_station_is_a_sequential_plan_with_neutral_tail(self):
        text = "前进然后站住"
        action = {
            "name": "forward_then_station",
            "duration_ms": 900,
            "loop": False,
            "keyframes": [
                {"t": 0, "tracks": {"linear": 0.5, "turn": 0}},
                {"t": 500, "tracks": {"linear": 0.5, "turn": 0}},
                {"t": 900, "tracks": {"linear": 0, "turn": 0}},
            ],
        }
        self.assertFalse(is_stop_request(text))
        self.assertTrue(has_action_intent(text))
        self.assertTrue(action_covers_intent(text, action))
        self.assertEqual(authorize_action(text, action)[0], action)
        action["keyframes"][-1]["tracks"]["linear"] = 0.5
        self.assertIsNone(authorize_action(text, action)[0])

    def test_fact_save_with_nod_keeps_reply_first_action_pending(self):
        temp = tempfile.TemporaryDirectory()
        store = MemoryStore(os.path.join(temp.name, "synthetic.sqlite3"))
        agent = _Agent()
        runner = ProcessingPipeline(
            store, laya=_MissLaya(), reply=_Reply(), agent=agent,
            config={"pipeline": {"reply_first": True, "chat_fast_path": False,
                                 "action_wait_ms": 1000}},
        )
        try:
            runner._memorize_explicit_fact = lambda text: 99
            result = runner.process("点个头，顺便记住我喜欢的数字是九")
            self.assertNotEqual(result.route_reason, "explicit_fact_saved_reply_only")
            self.assertTrue(result.package["action_pending"])
            self.assertTrue(agent.calls)
        finally:
            for thread in runner._bg_threads:
                thread.join(1)
            store.close()
            temp.cleanup()


if __name__ == "__main__":
    unittest.main()
