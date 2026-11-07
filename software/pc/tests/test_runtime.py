import dataclasses
import json
import threading
import time
import unittest
from contextlib import contextmanager
from unittest.mock import patch

from app_runtime import AppRuntime, RuntimeBusy
from ui_server import ApiRouter


@dataclasses.dataclass
class Result:
    reply_text: str
    metrics: dict


class Pipeline:
    def __init__(self, delay=0):
        self.delay = delay
        self.calls = []
    def process(self, text, **kwargs):
        self.calls.append(text)
        if self.delay: time.sleep(self.delay)
        return Result(text.upper(), {"total_ms": 1})


class PendingPipeline(Pipeline):
    def process(self, text, **kwargs):
        emit = kwargs["emit"]
        emit("action.pending", {})
        runtime = getattr(self, "runtime", None)
        def finish():
            time.sleep(0.03)
            emit("action.complete", {"agent_ms": 30})
        if runtime is not None:
            runtime.submit_background(finish)
        else:
            finish()
        return Result(text, {"total_ms": 1})


class StopPipeline(Pipeline):
    def process_stop_result(self, text):
        return {"reply_text": "已停止", "metrics": {"total_ms": 1}}


class GatedPendingPipeline(Pipeline):
    def __init__(self):
        super().__init__()
        self.entered = threading.Event()
        self.release = threading.Event()

    def process(self, text, **kwargs):
        kwargs["emit"]("action.pending", {})
        self.entered.set()
        self.release.wait(2)
        return Result(text, {"total_ms": 1})


class PlanPipeline(Pipeline):
    def process(self, text, **kwargs):
        kwargs["emit"]("action.pending", {})
        kwargs["emit"]("action.plan", {"status": "ready", "intent": "planning",
                                         "action_plan": {"status": "ready", "source": "template",
                                                         "action": {"name": "shake_head"}}})
        kwargs["emit"]("action.complete", {"status": "done"})
        return Result(text, {"total_ms": 1})


class RuntimeTests(unittest.TestCase):
    def test_background_work_fences_idle_and_notifies_when_finished(self):
        class IdleProbe:
            def __init__(self): self.events = []
            def activity_start(self, reason):
                self.events.append(("start", reason))
                return object()
            def activity_end(self, token, reason): self.events.append(("end", reason))
            def notify_state(self, reason): self.events.append(("state", reason))

        runtime = AppRuntime(Pipeline())
        idle = IdleProbe()
        runtime.bind_idle_coordinator(idle)
        entered, release = threading.Event(), threading.Event()
        try:
            self.assertTrue(runtime.submit_background(lambda: (entered.set(), release.wait(1))))
            self.assertTrue(entered.wait(1))
            self.assertEqual(idle.events[0], ("start", "background_submit"))
            self.assertIn(("end", "background_admitted"), idle.events)
            release.set()
            deadline = time.monotonic() + 1
            while ("state", "background_completed") not in idle.events and time.monotonic() < deadline:
                time.sleep(0.005)
            self.assertIn(("state", "background_completed"), idle.events)
        finally:
            release.set()
            runtime.close()

    def test_provider_metrics_keep_zero_token_attempts_and_split_foreground_background(self):
        foreground_usage = {
            "calls": 0, "provider_attempts": 2, "provider_successes": 1,
            "provider_failures": 1, "provider_usage_known": 0,
            "provider_usage_unknown": 1,
        }
        background_usage = {
            "calls": 0, "provider_attempts": 1, "provider_successes": 0,
            "provider_failures": 1, "provider_usage_known": 0,
            "provider_usage_unknown": 1,
        }

        class UsagePipeline(Pipeline):
            def process(self, text, **kwargs):
                kwargs["emit"]("action.pending", {})
                runtime = self.runtime
                runtime.submit_background(lambda: kwargs["emit"](
                    "action.complete", {"status": "failed", "tokens": dict(background_usage)}
                ))
                return Result(text.upper(), {"total_ms": 1})

        @contextmanager
        def fake_track_turn_usage():
            yield dict(foreground_usage)

        pipeline = UsagePipeline()
        runtime = AppRuntime(pipeline)
        try:
            with patch("llm_cloud.track_turn_usage", fake_track_turn_usage):
                tid = runtime.submit("metrics")
                row = runtime.wait_turn(tid, 2)
            self.assertEqual(row["metrics"]["tokens"]["provider_attempts"], 2)
            self.assertEqual(row["metrics"]["tokens"]["provider_failures"], 1)
            self.assertEqual(row["metrics"]["agent_tokens"]["provider_attempts"], 1)
            self.assertEqual(row["metrics"]["agent_tokens"]["provider_usage_unknown"], 1)
        finally:
            runtime.close()

    def test_action_plan_survives_foreground_result_snapshot(self):
        runtime = AppRuntime(PlanPipeline())
        try:
            tid = runtime.submit("摇头")
            row = runtime.wait_turn(tid, 2)
            self.assertEqual(row["metrics"]["action_plan"]["status"], "ready")
            self.assertEqual(row["metrics"]["action_intent"], "planning")
            self.assertEqual(row["result"]["metrics"]["action_plan"]["action"]["name"], "shake_head")
        finally:
            runtime.close()

    def test_cancelled_turn_suppresses_late_action_plan_event(self):
        runtime = AppRuntime(Pipeline(delay=0.2))
        try:
            tid = runtime.submit("slow")
            deadline = time.monotonic() + 1
            while runtime.turn_status(tid) == "queued" and time.monotonic() < deadline:
                time.sleep(0.005)
            runtime.cancel(tid)
            event = runtime.emit("action.plan", tid, {"status": "ready", "intent": "planning"})
            self.assertTrue(event.get("suppressed"))
            self.assertFalse(any(e["type"] == "action.plan" for e in runtime.events_after(0)[0]))
            self.assertNotIn("action_intent", runtime.turns(1)[0]["metrics"])
        finally:
            runtime.close()

    def test_turn_order_and_events(self):
        pipe = Pipeline()
        runtime = AppRuntime(pipe)
        try:
            tid = runtime.submit("hello")
            row = runtime.wait_turn(tid, 2)
            self.assertEqual(row["status"], "done")
            self.assertEqual(row["result"]["reply_text"], "HELLO")
            types = [e["type"] for e in runtime.events_after(0)[0]]
            self.assertLess(types.index("turn.started"), types.index("reply.done"))
            self.assertLess(types.index("reply.done"), types.index("turn.done"))
        finally:
            runtime.close()

    def test_queue_capacity_is_explicit_and_stop_is_reusable(self):
        pipe = Pipeline(delay=0.15)
        runtime = AppRuntime(pipe, foreground_size=1)
        try:
            first = runtime.submit("first")
            time.sleep(0.02)
            second = runtime.submit("second")
            with self.assertRaises(RuntimeBusy):
                runtime.submit("third")
            runtime.wait_turn(first, 2); runtime.wait_turn(second, 2)
            runtime.stop()
            new = runtime.submit("after-stop")
            self.assertEqual(runtime.wait_turn(new, 2)["status"], "done")
        finally:
            runtime.close()

    def test_cancel_marks_a_running_turn_without_waiting(self):
        pipe = Pipeline(delay=0.2)
        runtime = AppRuntime(pipe)
        try:
            tid = runtime.submit("slow")
            deadline = time.monotonic() + 1
            while runtime.turns(1)[0]["status"] == "queued" and time.monotonic() < deadline:
                time.sleep(0.005)
            start = time.monotonic()
            self.assertTrue(runtime.cancel(tid))
            self.assertLess(time.monotonic() - start, 0.1)
            self.assertEqual(runtime.turns(1)[0]["status"], "cancelled")
        finally:
            runtime.close()

    def test_typed_stop_cancels_slow_turn_and_is_local(self):
        pipe = StopPipeline(delay=0.2)
        runtime = AppRuntime(pipe)
        try:
            running = runtime.submit("slow")
            deadline = time.monotonic() + 1
            while runtime.turn_status(running) == "queued" and time.monotonic() < deadline:
                time.sleep(0.005)
            stop_id = runtime.submit("停下")
            stopped = runtime.wait_turn(stop_id, 1)
            self.assertEqual(stopped["status"], "done")
            self.assertEqual(stopped["result"]["reply_text"], "已停止")
            self.assertEqual(runtime.turn_status(running), "cancelled")
            self.assertEqual(pipe.calls, ["slow"])
            self.assertIn("stop", [e["type"] for e in runtime.events_after(0)[0]])
        finally:
            runtime.close()

    def test_sequential_motion_then_stop_is_not_an_immediate_global_stop(self):
        pipe = Pipeline()
        runtime = AppRuntime(pipe)
        try:
            tid = runtime.submit("向前走三步然后停下")
            row = runtime.wait_turn(tid, 2)
            self.assertEqual(row["status"], "done")
            self.assertEqual(pipe.calls, ["向前走三步然后停下"])
            self.assertNotIn("stop", [e["type"] for e in runtime.events_after(0)[0]])
        finally:
            runtime.close()

    def test_stop_skips_cancelled_queued_background_and_idle_jobs(self):
        runtime = AppRuntime(Pipeline())
        entered, release = threading.Event(), threading.Event()
        called = []
        done = threading.Event()
        errors = []
        try:
            runtime.submit_background(lambda: (entered.set(), release.wait(2)))
            self.assertTrue(entered.wait(1))
            token = threading.Event()
            def invoke_manual():
                try:
                    runtime.call_background(lambda **_kwargs: called.append("manual"),
                                            timeout=5, cancel_event=token)
                except InterruptedError:
                    errors.append("cancelled")
                finally:
                    done.set()
            caller = threading.Thread(target=invoke_manual)
            caller.start()
            deadline = time.monotonic() + 1
            while runtime.state()["background_queue"] == 0 and time.monotonic() < deadline:
                time.sleep(0.005)
            self.assertEqual(runtime.state()["background_queue"], 1)
            runtime.stop()
            self.assertTrue(token.is_set())
            release.set()
            self.assertTrue(done.wait(2))
            caller.join(1)
            self.assertNotIn("manual", called)
            self.assertEqual(errors, ["cancelled"])

            entered.clear(); release.clear()
        finally:
            release.set()
            runtime.close()

    def test_close_has_a_deadline_for_a_noncooperative_background_call(self):
        runtime = AppRuntime(Pipeline())
        entered, release = threading.Event(), threading.Event()
        runtime.submit_background(lambda: (entered.set(), release.wait(2)))
        self.assertTrue(entered.wait(1))
        started = time.monotonic()
        with self.assertRaises(TimeoutError):
            runtime.close(timeout=0.03)
        self.assertLess(time.monotonic() - started, 0.5)
        release.set()
        deadline = time.monotonic() + 1
        while any(thread.is_alive() for thread in runtime._threads) and time.monotonic() < deadline:
            time.sleep(0.005)
        self.assertFalse(any(thread.is_alive() for thread in runtime._threads))

    def test_legacy_input_returns_before_background_action_finishes(self):
        runtime = AppRuntime(PendingPipeline())
        try:
            tid = runtime.submit("hello")
            row = runtime.wait_foreground(tid, 1)
            self.assertEqual(row["status"], "waiting_action")
            self.assertIsNotNone(row["result"])
            self.assertEqual(runtime.wait_turn(tid, 1)["status"], "done")
        finally:
            runtime.close()

    def test_cancel_http_route(self):
        runtime = AppRuntime(Pipeline(delay=0.2))
        try:
            tid = runtime.submit("slow")
            status, body = ApiRouter().handle("POST", f"/api/turns/{tid}/cancel", {}, b"{}", {"runtime": runtime})
            self.assertEqual(status, 200)
            self.assertTrue(body["ok"])
        finally:
            runtime.close()

    def test_legacy_input_waits_for_shared_worker_and_keeps_200_shape(self):
        pipe = Pipeline()
        runtime = AppRuntime(pipe)
        try:
            status, payload = ApiRouter().handle(
                "POST", "/api/input", {}, json.dumps({"text": "hello", "history": []}).encode(),
                {"pipeline": pipe, "runtime": runtime})
            self.assertEqual(status, 200)
            self.assertEqual(payload["result"]["reply_text"], "HELLO")
            self.assertEqual(pipe.calls, ["hello"])
        finally:
            runtime.close()

    def test_event_cursor_resync(self):
        runtime = AppRuntime(Pipeline(), journal_size=2)
        try:
            for _ in range(4): runtime.emit("x")
            events, stale = runtime.events_after(0)
            self.assertTrue(stale)
            self.assertEqual(events[0]["type"], "resync")
        finally:
            runtime.close()

    def test_reply_and_background_completion_are_ordered(self):
        runtime = AppRuntime(PendingPipeline())
        try:
            tid = runtime.submit("hello")
            row = runtime.wait_turn(tid, 2)
            self.assertEqual(row["status"], "done")
            self.assertEqual(row["metrics"]["agent_ms"], 30)
            types = [e["type"] for e in runtime.events_after(0)[0]]
            self.assertLess(types.index("reply.done"), types.index("turn.done"))
        finally:
            runtime.close()

    def test_action_diagnostics_survive_turn_done_in_snapshot(self):
        pipe = GatedPendingPipeline()
        runtime = AppRuntime(pipe)
        try:
            tid = runtime.submit("向右转")
            self.assertTrue(pipe.entered.wait(1))
            ready = {"action": None, "status": "refused", "action_status": "not_executed",
                     "reason": "unsupported joint: head_yaw", "action_rejection_reason": "unsupported joint: head_yaw",
                     "required_action_missing": True, "action_rejections": 2, "steps_exhausted": False}
            runtime.emit("action.ready", tid, ready)
            runtime.emit("action.complete", tid, {"status": "refused", **ready})
            pipe.release.set()
            row = runtime.wait_turn(tid, 2)
            self.assertEqual(row["status"], "done")
            snapshot = next(item for item in runtime.turns() if item["turn_id"] == tid)
            for key in ("action_status", "action_rejection_reason", "required_action_missing",
                        "action_rejections", "steps_exhausted", "reason", "action_result_status"):
                self.assertIn(key, snapshot["metrics"])
                self.assertIn(key, snapshot["result"]["metrics"])
            self.assertEqual(snapshot["metrics"]["action_result_status"], "refused")
            self.assertEqual(snapshot["metrics"]["reason"], "unsupported joint: head_yaw")
        finally:
            pipe.release.set()
            runtime.close()

    def test_late_action_diagnostics_cannot_overwrite_cancelled_turn(self):
        pipe = GatedPendingPipeline()
        runtime = AppRuntime(pipe)
        try:
            tid = runtime.submit("向右转")
            self.assertTrue(pipe.entered.wait(1))
            self.assertTrue(runtime.cancel(tid))
            runtime.emit("action.ready", tid, {"status": "ready", "action_status": "ready",
                                                  "action_rejection_reason": "late", "action_rejections": 9})
            emitted = runtime.emit("action.complete", tid, {"status": "done", "action_status": "ready",
                                                              "reason": "late completion", "agent_ms": 4})
            pipe.release.set()
            deadline = time.monotonic() + 1
            while runtime.turn_status(tid) != "cancelled" and time.monotonic() < deadline:
                time.sleep(0.005)
            snapshot = next(item for item in runtime.turns() if item["turn_id"] == tid)
            self.assertEqual(snapshot["status"], "cancelled")
            self.assertNotIn("action_status", snapshot["metrics"])
            self.assertNotIn("reason", snapshot["metrics"])
            self.assertTrue(emitted["suppressed"])
        finally:
            pipe.release.set()
            runtime.close()


if __name__ == "__main__":
    unittest.main()
