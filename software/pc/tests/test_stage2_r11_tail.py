"""R11 observer tail capacity and host ownership regressions."""
from __future__ import annotations


import threading
import time
import unittest
from unittest import mock

import idle_observer as io
import run_trial
import trial_pipeline as tp
from device_voice import DeviceVoice


class Clock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now


def Frame():
    return io.FrameSample(sequence=1, captured_at=100.0, image=b"jpeg")


class TailCapacityTests(unittest.TestCase):
    def _observer(self, *, describe, epoch=lambda: 1, request=None, decide=None):
        clock = Clock()
        calls = {"frame": 0, "decide": 0, "describe": 0, "speak": 0}

        def request_frame(budget, *, session_epoch=None, cancel_event=None, deadline=None):
            calls["frame"] += 1
            if request:
                return request(budget, session_epoch, cancel_event, deadline)
            return Frame()

        def decision(q, frame, *, session_epoch=None, cancel_event=None, deadline=None):
            calls["decide"] += 1
            if decide:
                return decide(q, frame, session_epoch, cancel_event, deadline)
            return {"should_speak": {"noul": 0.95},
                    "topic": {"choice": "person_present"}}

        def description(frame, *, session_epoch=None, cancel_event=None, deadline=None):
            calls["describe"] += 1
            return describe(frame, session_epoch, cancel_event, deadline)

        observer = io.IdleObserver(
            request_frame=request_frame, decide=decision, describe=description,
            speak=lambda text, session_epoch=None: calls.__setitem__("speak", calls["speak"] + 1) or True,
            policy=io.ObservationPolicy(interval_sec=10, frame_budget_sec=0.2),
            clock=clock, is_current=lambda value: value == epoch())
        return observer, clock, calls

    def test_blocking_describe_keeps_one_tail_across_ticks_and_reset(self):
        started, release = threading.Event(), threading.Event()

        def describe(*_):
            started.set()
            release.wait(3)
            return "scene"

        current = {"epoch": 1}
        observer, clock, calls = self._observer(describe=describe,
                                                 epoch=lambda: current["epoch"])
        try:
            observer.tick(session_epoch=1, active=True)
            self.assertTrue(started.wait(1))
            for epoch in (1, 3, 5):
                current["epoch"] = epoch
                observer.reset()
                clock.now += 10
                observer.tick(session_epoch=epoch, active=True)
            self.assertEqual(calls["frame"], 1)
            self.assertEqual(calls["decide"], 1)
            self.assertEqual(calls["describe"], 1)
            self.assertEqual(observer.status()["tails"], 1)
            self.assertFalse(observer.close(0.02))
        finally:
            release.set()
        self.assertTrue(observer.drain(1))
        self.assertEqual(observer.status()["tails"], 1)  # lifetime count, not in-flight count
        self.assertEqual(observer._tails, 0)

    def test_stale_epoch_before_tail_runs_skips_describe(self):
        current = {"epoch": 1}
        observer, _clock, calls = self._observer(
            describe=lambda *_: "should not run", epoch=lambda: current["epoch"])
        queued = []

        class DeferredThread:
            def __init__(self, *, target, name, daemon):
                self.target = target
                self.name = name
                self.daemon = daemon

            def start(self):
                queued.append(self.target)

        with mock.patch.object(io.threading, "Thread", DeferredThread):
            observer.tick(session_epoch=1, active=True)
        current["epoch"] = 2
        self.assertEqual(len(queued), 1)
        queued.pop()()
        self.assertEqual(calls["describe"], 0)
        self.assertEqual(calls["speak"], 0)
        self.assertEqual(observer._tails, 0)

    def test_close_refuses_new_io_and_cancels_tail(self):
        started, release = threading.Event(), threading.Event()

        def describe(*_):
            started.set()
            release.wait(2)
            return "scene"

        observer, clock, calls = self._observer(describe=describe)
        observer.tick(session_epoch=1, active=True)
        self.assertTrue(started.wait(1))
        self.assertFalse(observer.close(0.01))
        clock.now += 20
        event = observer.tick(session_epoch=1, active=True)
        self.assertEqual(event[0]["reason"], "closed")
        self.assertEqual(calls["frame"], 1)
        release.set()
        self.assertTrue(observer.drain(1))
        self.assertEqual(calls["speak"], 0)

    def test_reset_cancels_an_inflight_decision_before_tail(self):
        started = threading.Event()
        observed_cancel = []

        def decide(_q, _frame, _epoch, cancel_event, _deadline):
            observed_cancel.append(cancel_event)
            started.set()
            cancel_event.wait(1)
            return {"should_speak": {"noul": 0.95}}

        observer, _clock, calls = self._observer(
            describe=lambda *_: "must not describe", decide=decide)
        result = []
        worker = threading.Thread(
            target=lambda: result.extend(observer.tick(session_epoch=1, active=True)),
            daemon=True)
        worker.start()
        self.assertTrue(started.wait(1))
        observer.reset()
        worker.join(1)
        self.assertFalse(worker.is_alive())
        self.assertTrue(observed_cancel[0].is_set())
        self.assertEqual(calls["describe"], 0)
        self.assertEqual(observer._tails, 0)

    def test_captured_epoch_is_passed_to_each_callback(self):
        seen = []

        def record(name):
            def callback(*args):
                seen.append((name, args[1] if name == "frame" else args[2]))
                return Frame() if name == "frame" else {
                    "should_speak": {"noul": 0.1}}
            return callback

        observer, _clock, _calls = self._observer(
            describe=lambda *_: None, request=record("frame"), decide=record("decide"),
            epoch=lambda: 9)
        observer.tick(session_epoch=9, active=True)
        self.assertEqual(seen, [("frame", 9), ("decide", 9)])
        observer.close(0.2)


class HostEpochBoundaryTests(unittest.TestCase):
    class Link:
        def status(self):
            return {"device": {"connected": True,
                                "capabilities": ["voice", "auto_capture"]},
                    "manual": {"enabled": False}, "maintenance": {"active": False}}

        def ota_connection(self):
            return {"ip": "127.0.0.1", "token": "session", "connection_generation": 1}

    class Pipeline:
        def __init__(self):
            self.calls = {"vision": 0, "describe": 0}
            self.description_args = None
            self.describe_hook = None

        def vision_snapshot(self):
            self.calls["vision"] += 1
            frame = type("HostFrame", (), {})()
            frame.jpeg = b"jpeg"
            frame.sequence = self.calls["vision"]
            frame.frame_age_ms = 0
            frame.fetched_at = time.monotonic()
            return frame, {}

        def describe_frame(self, image, *, cancel_event=None, deadline=None):
            self.calls["describe"] += 1
            self.description_args = (image, cancel_event, deadline)
            if self.describe_hook is not None:
                return self.describe_hook(image, cancel_event, deadline)
            return "scene"

        def bind_decider(self, *args, **kwargs): pass
        def bind_session_epoch_provider(self, *args, **kwargs): pass
        def bind_context_hooks(self, *args, **kwargs): pass

    def _host(self, pipeline):
        voice = DeviceVoice(self.Link(), None,
                            {"speech": {"conversation": {"session_mode": "continuous"}}})
        voice._available = lambda _mode: (True, "")
        old = voice._session.activate()
        voice._session_epoch = old
        voice._session_link = ("session", 1)
        voice._state.update(busy=True, phase="recording")
        caps = run_trial.build_agent_capabilities(
            {}, pipeline=pipeline, voice=voice, camera=None,
            adapter_factory=lambda _timeout: object(),
            credential_provider=lambda: (_ for _ in ()).throw(RuntimeError("none")))
        # 这一组用例验证的是 decision_then_describe 路径上的取消/截止时间传递：
        # host 的 decide 和 describe 必须收到同一个 cancel 与 deadline。
        # 生产装配现在走 direct_reply（一次带图的回复模型调用，把"要不要说"
        # 和"说什么"合成一步），observer 会直接跳到 finish_tail、不再调 decide
        # 和 describe。生产路径的入队行为由 test_stage2_r7_wiring 的
        # IdleObservationWiringTests 覆盖（那个用例不置 None，走的就是 direct_reply）。
        # 这里显式退回旧路径，否则这五个用例两边都测不到。
        caps["observer"]._direct_reply = None
        from agent_decider import TurnDecision

        decisions = []

        def decide(token, text, **kwargs):
            decisions.append((token, kwargs))
            return TurnDecision(token, configured=True, available=True,
                                confidence={"should_speak": {"noul": 0.95},
                                            "topic": {"choice": "person_present"}})

        caps["decider"].decide = decide
        return voice, old, caps, decisions

    def test_last_fence_session_change_stops_host_description(self):
        pipeline = self.Pipeline()
        voice, old, caps, decisions = self._host(pipeline)
        queued = []

        class DeferredThread:
            def __init__(self, *, target, name, daemon):
                self.target = target

            def start(self):
                queued.append(self.target)

        try:
            with mock.patch.object(io.threading, "Thread", DeferredThread):
                caps["observer"].tick(session_epoch=old, active=True,
                                       deadline=time.monotonic() + 3)
            self.assertEqual(pipeline.calls["vision"], 1)
            self.assertEqual([row[0].session_epoch for row in decisions], [old])
            observed_cancel = next(iter(caps["observer"]._tail_cancels))
            self.assertIs(decisions[0][1]["cancel_event"], observed_cancel)
            self.assertEqual(len(queued), 1)
            voice._session.invalidate("user_exit")
            voice._session_epoch = None
            new = voice._session.activate()
            voice._session_epoch = new
            queued.pop()()
            self.assertEqual(pipeline.calls["describe"], 0)
            self.assertEqual(voice.proactive_status()["queued"], 0)
        finally:
            run_trial.close_agent_capabilities(caps)

    def test_host_describe_gets_original_cancel_and_deadline(self):
        pipeline = self.Pipeline()
        _voice, epoch, caps, _decisions = self._host(pipeline)
        try:
            queued = []

            class DeferredThread:
                def __init__(self, *, target, name, daemon):
                    self.target = target

                def start(self):
                    queued.append(self.target)

            with mock.patch.object(io.threading, "Thread", DeferredThread):
                caps["observer"].tick(session_epoch=epoch, active=True,
                                       deadline=time.monotonic() + 3)
            self.assertEqual(len(queued), 1)
            expected_cancel = next(iter(caps["observer"]._tail_cancels))
            self.assertIs(_decisions[0][1]["cancel_event"], expected_cancel)
            self.assertIsInstance(_decisions[0][1]["deadline"], float)
            queued.pop()()
            self.assertEqual(pipeline.calls["describe"], 1)
            self.assertIs(pipeline.description_args[1], expected_cancel)
            self.assertGreater(pipeline.description_args[2], time.monotonic())
        finally:
            run_trial.close_agent_capabilities(caps)

    def test_epoch_change_just_before_host_vision_calls_no_io(self):
        pipeline = self.Pipeline()
        voice, epoch, caps, _decisions = self._host(pipeline)
        original = voice.current_session_epoch
        reads = {"count": 0}

        def flip_on_request_boundary():
            reads["count"] += 1
            if reads["count"] == 3:  # observer fence passed; host callback begins
                return epoch + 1
            return original()

        voice.current_session_epoch = flip_on_request_boundary
        try:
            result = caps["observer"].tick(session_epoch=epoch, active=True)
            self.assertEqual(result[0]["reason"], "no_frame")
            self.assertEqual(pipeline.calls["vision"], 0)
            self.assertEqual(_decisions, [])
            self.assertEqual(pipeline.calls["describe"], 0)
        finally:
            voice.current_session_epoch = original
            run_trial.close_agent_capabilities(caps)

    def test_reset_cancels_host_decision_with_same_event(self):
        pipeline = self.Pipeline()
        _voice, epoch, caps, _decisions = self._host(pipeline)
        started = threading.Event()
        seen = []

        def blocked_decision(token, _text, **kwargs):
            cancel = kwargs.get("cancel_event")
            seen.append((token.session_epoch, cancel))
            started.set()
            cancel.wait(1)
            from agent_decider import TurnDecision
            return TurnDecision(token, configured=True, available=True,
                                confidence={"should_speak": {"noul": 0.95}})

        caps["decider"].decide = blocked_decision
        try:
            worker = threading.Thread(
                target=lambda: caps["observer"].tick(session_epoch=epoch, active=True),
                daemon=True)
            worker.start()
            self.assertTrue(started.wait(1))
            expected = next(iter(caps["observer"]._tail_cancels))
            self.assertEqual(seen[0][0], epoch)
            self.assertIs(seen[0][1], expected)
            caps["observer"].reset()
            worker.join(1)
            self.assertFalse(worker.is_alive())
            self.assertTrue(expected.is_set())
            self.assertEqual(pipeline.calls["describe"], 0)
        finally:
            run_trial.close_agent_capabilities(caps)

    def test_voice_task_cancel_reaches_host_decision(self):
        pipeline = self.Pipeline()
        voice, epoch, caps, _decisions = self._host(pipeline)
        started = threading.Event()
        seen = []

        def blocked_decision(token, _text, **kwargs):
            cancel = kwargs["cancel_event"]
            seen.append((token.session_epoch, cancel))
            started.set()
            while not cancel.is_set():
                time.sleep(0.005)
            from agent_decider import TurnDecision
            return TurnDecision(token, configured=True, available=False,
                                reason="decision_cancelled")

        caps["decider"].decide = blocked_decision
        voice_cancel = threading.Event()
        try:
            worker = threading.Thread(
                target=voice._run_idle_gap, args=(voice_cancel, epoch), daemon=True)
            worker.start()
            self.assertTrue(started.wait(1))
            voice_cancel.set()
            worker.join(1)
            self.assertFalse(worker.is_alive())
            self.assertEqual(seen[0][0], epoch)
            self.assertTrue(seen[0][1].is_set())
            self.assertEqual(pipeline.calls["describe"], 0)
        finally:
            run_trial.close_agent_capabilities(caps)

    def test_voice_task_cancel_reaches_host_description(self):
        pipeline = self.Pipeline()
        voice, epoch, caps, _decisions = self._host(pipeline)
        started = threading.Event()

        def blocked_description(_image, cancel, _deadline):
            started.set()
            while not cancel.is_set():
                time.sleep(0.005)
            return None

        pipeline.describe_hook = blocked_description
        voice_cancel = threading.Event()
        try:
            voice._run_idle_gap(voice_cancel, epoch)
            self.assertTrue(started.wait(1))
            passed_cancel = pipeline.description_args[1]
            voice_cancel.set()
            self.assertTrue(caps["observer"].drain(1))
            self.assertTrue(passed_cancel.is_set())
            self.assertEqual(caps["observer"].status()["spoken"], 0)
            self.assertEqual(voice.proactive_status()["queued"], 0)
        finally:
            run_trial.close_agent_capabilities(caps)

    def test_old_model_end_cannot_cancel_new_same_connection_epoch(self):
        voice, old, caps, _decisions = self._host(self.Pipeline())
        original_cancel = voice._cancel_conversation
        changed = {}

        def switch_before_atomic_cancel(reason, **kwargs):
            # Simulates a new session becoming current after the callback
            # starts but before the ownership-checked invalidation.
            with voice._lock:
                voice._session.invalidate("session_replaced")
                new_epoch = voice._session.activate()
                voice._session_epoch = new_epoch
                voice._session_link = ("session", 1)  # same connection identity
                changed["epoch"] = new_epoch
            return original_cancel(reason, **kwargs)

        voice._cancel_conversation = switch_before_atomic_cancel
        try:
            self.assertFalse(voice.end_session_from_model(old, "old-turn"))
            self.assertGreater(changed["epoch"], old)
            self.assertEqual(voice.current_session_epoch(), changed["epoch"])
            self.assertTrue(voice._session.status()["active"])
        finally:
            voice._cancel_conversation = original_cancel
            run_trial.close_agent_capabilities(caps)

    def test_close_agent_capabilities_calls_observer_close(self):
        pipeline = self.Pipeline()
        _voice, _epoch, caps, _decisions = self._host(pipeline)
        called = []
        caps["observer"].close = lambda timeout=0.2: called.append(timeout) or True
        try:
            run_trial.close_agent_capabilities(caps)
            self.assertEqual(called, [0.2])
        finally:
            caps["decider"].close()

    def test_pipeline_describe_accepts_cancel_and_deadline(self):
        pipeline = tp.TrialPipeline({}, action_base_url="http://127.0.0.1:1/v1")
        cancel = threading.Event()
        seen = {}

        def fake_reply(_prompt, _frame, done, _emit):
            seen["cancel"] = done
            return "scene"

        pipeline._cloud_reply = fake_reply
        result = pipeline.describe_frame(b"jpeg", cancel_event=cancel,
                                         deadline=time.monotonic() + 1)
        self.assertEqual(result, "scene")
        self.assertIs(seen["cancel"], cancel)


if __name__ == "__main__":
    unittest.main()
