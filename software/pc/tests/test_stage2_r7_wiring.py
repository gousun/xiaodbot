"""R7 wiring regressions: go through ``run_trial.build_agent_capabilities``.

These cases construct the capabilities exactly the way ``run_trial.main`` does
and drive behaviour through the *real* DeviceVoice / TrialPipeline / AgentDecider
/ IdleObserver objects (fake link, fake cloud, fake adapter only).
"""
from __future__ import annotations


import json
import os
import threading
import time
import unittest
from dataclasses import dataclass, field

import run_trial
import trial_pipeline as tp
from device_voice import DeviceVoice


# ------------------------------------------------------------------ fakes


class FakeLink:
    def status(self) -> dict:
        return {"device": {"connected": True,
                           "capabilities": ["voice", "auto_capture", "wake_word"]},
                "manual": {"enabled": False}, "maintenance": {"active": False}}

    def ota_connection(self) -> dict:
        return {"ip": "127.0.0.1", "token": "sess-1", "connection_generation": 7}


@dataclass
class FakeCameraFrame:
    """Mirror of production device_camera.CameraFrame (monotonic fetched_at)."""

    jpeg: bytes
    width: int
    height: int
    sequence: int
    frame_age_ms: int
    fetched_at: float
    connection_identity: tuple
    transport: str = "http_legacy"


class FakePipeline:
    """Only the surfaces the capabilities touch; counts every call."""

    def __init__(self, frame=None, describe_text="有人进入"):
        self.frame = frame
        self.describe_text = describe_text
        self.calls = {"vision": 0, "describe": 0}
        self.bound = {}

    def vision_snapshot(self, now=None):
        self.calls["vision"] += 1
        if self.frame is None:
            return None, {"included": False, "reason": "no_frame"}
        return self.frame, {"included": True, "reason": "fresh"}

    def describe_frame(self, image_bytes, *, cancel_event=None):
        self.calls["describe"] += 1
        return self.describe_text

    def observe_frame(self, image_bytes, *, cancel_event=None, deadline=None,
                      previous_utterance=None):
        # run_trial.direct_reply 已经改走 observe_frame（一次带图的回复模型调用），
        # 不再是 describe_frame。返回值必须是 {'speak': bool, 'text': str}，
        # 否则 idle_observer 会按 reply_unavailable 直接跳过，看不到入队播报。
        if cancel_event is not None and cancel_event.is_set():
            return None
        self.calls["describe"] += 1
        return {"speak": True, "text": self.describe_text}

    def bind_decider(self, decider, on_end_suggested=None):
        self.bound["decider"] = decider
        self.bound["on_end_suggested"] = on_end_suggested

    def bind_session_epoch_provider(self, provider):
        self.bound["epoch_provider"] = provider

    def bind_context_hooks(self, *, presence=None, retrieval=None):
        self.bound["presence"] = presence
        self.bound["retrieval"] = retrieval


@dataclass
class FakeAdapterDecision:
    answers: dict


class FakeAdapter:
    def __init__(self, answers=None, sleep_sec=0.0):
        self.answers = answers or {
            "should_speak": {"noul": 0.95}, "topic": {"choice": "person_present"}}
        self.sleep_sec = sleep_sec
        self.calls = 0
        self.seen_questions = []

    def decide(self, state, questions, *, images=None, timeout=None):
        self.calls += 1
        self.seen_questions.append(dict(questions))
        if self.sleep_sec:
            time.sleep(self.sleep_sec)
        return FakeAdapterDecision(self.answers)


class FakeStore:
    def presence_summary(self):
        return "张三在场"

    def context_snippets(self):
        return "对花生过敏"


def make_voice() -> DeviceVoice:
    voice = DeviceVoice(FakeLink(), None,
                        {"speech": {"conversation": {"session_mode": "continuous"}}})
    voice._available = lambda _mode: (True, "")
    return voice


def make_frame(clock_now: float, *, sequence=1, age_sec=0.2) -> FakeCameraFrame:
    return FakeCameraFrame(jpeg=b"\xff\xd8fake", width=640, height=480,
                           sequence=sequence, frame_age_ms=int(age_sec * 1000),
                           fetched_at=clock_now - age_sec,
                           connection_identity=("sess-1", 7))


def make_caps(frame=None, *, adapter=None, store=None, describe_text="有人进入",
              config=None, credential_provider=None):
    pipeline = FakePipeline(frame=frame, describe_text=describe_text)
    voice = make_voice()
    caps = run_trial.build_agent_capabilities(
        config if config is not None else {}, pipeline=pipeline, voice=voice,
        camera=None, store=store, credential_provider=credential_provider)
    if adapter is not None:
        caps["decider"]._adapter = adapter
    return caps, pipeline, voice


def activate_session(voice: DeviceVoice):
    """Mirror what the enqueue path records for a live session task."""
    epoch = voice._session.activate()
    voice._session_epoch = epoch
    voice._session_link = ("sess-1", 7)
    voice._state.update(busy=True, phase="recording")
    return epoch


def wait_until(predicate, timeout: float = 2.0, interval: float = 0.005) -> bool:
    """Bounded synchronization for the observer's asynchronous tail."""
    deadline = time.monotonic() + timeout
    wake = threading.Event()
    while time.monotonic() < deadline:
        if predicate():
            return True
        wake.wait(min(interval, max(0.0, deadline - time.monotonic())))
    return bool(predicate())


# ------------------------------------------------------------------ tests


class ConstructionTests(unittest.TestCase):
    def test_no_credentials_degrades_and_never_claims_clef(self) -> None:
        # 只清环境变量是不够的：这台机器上 Windows DPAPI 凭据库里可能真的存着
        # Cloudflare 凭据，get_credentials() 照样能取到，测试就变成看机器状态。
        # 注入一个空提供者，才是真正的"没有凭据"。
        saved = {key: os.environ.pop(key, None)
                 for key in ("CLOUDFLARE_ACCOUNT_ID", "CLOUDFLARE_API_TOKEN")}
        try:
            caps, pipeline, voice = make_caps(credential_provider=lambda: None)
        finally:
            for key, value in saved.items():
                if value is not None:
                    os.environ[key] = value
        self.assertFalse(caps["decider_configured"])
        self.assertIsNone(caps["adapter"])
        status = caps["decider"].status()
        self.assertFalse(status["configured"])
        self.assertEqual(caps["observer"].status()["enabled"], True)
        # and a decision made through the real decider degrades visibly
        from agent_decider import TurnToken
        decision = caps["decider"].decide(TurnToken(1, "t1"), "你好")
        self.assertFalse(decision.available)
        self.assertEqual(decision.reason, "clef_not_configured")

    def test_main_style_construction_wires_everything(self) -> None:
        caps, pipeline, voice = make_caps()
        self.addCleanup(run_trial.close_agent_capabilities, caps)
        self.assertIs(pipeline.bound["decider"], caps["decider"])
        self.assertIsNotNone(pipeline.bound["on_end_suggested"])
        self.assertIsNotNone(pipeline.bound["epoch_provider"])
        self.assertEqual(voice._idle_gap_handler, caps["idle_gap_handler"])
        # the live epoch provider reflects the real voice session
        self.assertIsNone(pipeline.bound["epoch_provider"]())
        epoch = activate_session(voice)
        self.assertEqual(pipeline.bound["epoch_provider"](), epoch)

    def test_close_is_bounded_and_refuses_further_calls(self) -> None:
        caps, pipeline, voice = make_caps()
        run_trial.close_agent_capabilities(caps)
        from agent_decider import TurnToken
        decision = caps["decider"].decide(TurnToken(1, "t-after"), "你好")
        self.assertFalse(decision.available)
        self.assertEqual(decision.reason, "decider_closed")


class IdleObservationWiringTests(unittest.TestCase):
    def test_silence_gap_takes_a_frame_decides_describes_and_queues(self) -> None:
        clock_now = time.monotonic()
        adapter = FakeAdapter()
        caps, pipeline, voice = make_caps(frame=make_frame(clock_now), adapter=adapter)
        self.addCleanup(run_trial.close_agent_capabilities, caps)
        epoch = activate_session(voice)
        caps["idle_gap_handler"](1.0)             # what the voice worker calls
        self.assertTrue(wait_until(lambda: voice.proactive_status()["queued"] == 1),
                        "the bounded observer tail should finish and enqueue")
        self.assertEqual(pipeline.calls["vision"], 1, "must really request a frame")
        # direct_llm 模式下"要不要开口"由回复模型在 observe_frame 的返回里自己决定
        # （speak 字段），idle_observer 直接跳到 finish_tail，不再经过独立的
        # decider adapter —— 所以这里应当是 0 次，而不是旧的 1 次。
        self.assertEqual(adapter.calls, 0, "direct_llm 模式不经过 decider adapter")
        self.assertEqual(pipeline.calls["describe"], 1, "cloud description on demand")
        status = voice.proactive_status()
        self.assertEqual(status["queued"], 1, "the proactive line is queued")

    def test_no_new_frame_never_speaks(self) -> None:
        adapter = FakeAdapter()
        caps, pipeline, voice = make_caps(frame=None, adapter=adapter)
        self.addCleanup(run_trial.close_agent_capabilities, caps)
        activate_session(voice)
        caps["idle_gap_handler"](1.0)
        self.assertEqual(voice.proactive_status()["queued"], 0)
        self.assertEqual(adapter.calls, 0)

    def test_proactive_plays_via_serial_owner_not_speak(self) -> None:
        clock_now = time.monotonic()
        adapter = FakeAdapter()
        caps, pipeline, voice = make_caps(frame=make_frame(clock_now), adapter=adapter)
        self.addCleanup(run_trial.close_agent_capabilities, caps)
        epoch = activate_session(voice)
        played: list[str] = []
        voice._stream_play = lambda text, *a, **k: played.append(text)
        speak_calls = []
        voice.speak = lambda text: (speak_calls.append(text), (409, {"ok": False}))[1]
        caps["idle_gap_handler"](1.0)
        self.assertTrue(wait_until(lambda: voice.proactive_status()["queued"] == 1),
                        "the observer tail should enqueue before playback is driven")
        cancel = threading.Event()
        voice._maybe_play_proactive(cancel, voice._generation, 7, epoch)
        self.assertEqual(played, ["有人进入"],
                         "playback must go through the serial _stream_play path")
        self.assertEqual(speak_calls, [], "the rejected speak() path is never used")
        self.assertEqual(voice.proactive_status()["played"], 1)

    def test_user_speech_first_drops_the_proactive_line(self) -> None:
        clock_now = time.monotonic()
        adapter = FakeAdapter()
        caps, pipeline, voice = make_caps(frame=make_frame(clock_now), adapter=adapter)
        self.addCleanup(run_trial.close_agent_capabilities, caps)
        epoch = activate_session(voice)
        caps["idle_gap_handler"](1.0)
        self.assertTrue(wait_until(lambda: voice.proactive_status()["queued"] == 1),
                        "the observer tail should enqueue before speech preempts it")
        self.assertEqual(voice.proactive_status()["pending"], True)
        played: list[str] = []
        voice._stream_play = lambda text, *a, **k: played.append(text)
        # the session loop's user-speech branch drops pending proactive speech
        voice._drop_proactive("user_speech")
        voice._maybe_play_proactive(threading.Event(), voice._generation, 7, epoch)
        self.assertEqual(played, [], "nothing may play after the user spoke first")
        self.assertEqual(voice.proactive_status()["dropped"], 1)

    def test_user_turn_active_refuses_a_proactive_request(self) -> None:
        caps, pipeline, voice = make_caps()
        self.addCleanup(run_trial.close_agent_capabilities, caps)
        epoch = activate_session(voice)
        voice._active_turn = "t-user"
        ok, reason = voice.request_proactive_speech("你好", session_epoch=epoch)
        self.assertFalse(ok)
        self.assertEqual(reason, "user_turn_active")

    def test_observer_gives_way_while_the_user_is_talking(self) -> None:
        clock_now = time.monotonic()
        adapter = FakeAdapter()
        caps, pipeline, voice = make_caps(frame=make_frame(clock_now), adapter=adapter)
        self.addCleanup(run_trial.close_agent_capabilities, caps)
        epoch = activate_session(voice)
        voice._active_turn = "t-user"             # busy() sees the user turn
        caps["idle_gap_handler"](1.0)
        self.assertEqual(voice.proactive_status()["queued"], 0,
                         "no proactive line while the user holds the floor")
        self.assertEqual(pipeline.calls["vision"], 0,
                         "busy means not even a frame request")

    def test_exit_leaves_zero_observation(self) -> None:
        clock_now = time.monotonic()
        adapter = FakeAdapter()
        caps, pipeline, voice = make_caps(frame=make_frame(clock_now), adapter=adapter)
        self.addCleanup(run_trial.close_agent_capabilities, caps)
        epoch = activate_session(voice)
        self.assertTrue(voice.end_session_from_model(epoch, "t-1"))
        caps["idle_gap_handler"](1.0)             # epoch is gone
        self.assertEqual(pipeline.calls["vision"], 0)
        self.assertEqual(adapter.calls, 0)
        self.assertEqual(voice.proactive_status()["queued"], 0)
        self.assertEqual(voice.proactive_status()["played"], 0)


class ModelEndTokenFenceTests(unittest.TestCase):
    def test_stale_suggestion_cannot_kill_the_new_session(self) -> None:
        caps, pipeline, voice = make_caps()
        self.addCleanup(run_trial.close_agent_capabilities, caps)
        old_epoch = activate_session(voice)
        voice._session.invalidate("user_exit")
        voice._session_epoch = None
        voice._session_link = None
        new_epoch = activate_session(voice)
        self.assertNotEqual(old_epoch, new_epoch)
        fired = voice.end_session_from_model(old_epoch, "t-old")
        self.assertFalse(fired, "the old suggestion must not act on the new session")
        self.assertTrue(voice._session.status()["active"])

    def test_matching_suggestion_ends_its_own_session(self) -> None:
        caps, pipeline, voice = make_caps()
        self.addCleanup(run_trial.close_agent_capabilities, caps)
        epoch = activate_session(voice)
        fired = voice.end_session_from_model(epoch, "t-1")
        self.assertTrue(fired)
        self.assertFalse(voice._session.status()["active"])


class StateApiTests(unittest.TestCase):
    def test_agent_block_is_sanitised_and_serialisable(self) -> None:
        clock_now = time.monotonic()
        adapter = FakeAdapter()
        caps, pipeline, voice = make_caps(frame=make_frame(clock_now), adapter=adapter)
        self.addCleanup(run_trial.close_agent_capabilities, caps)
        activate_session(voice)
        caps["idle_gap_handler"](1.0)
        self.assertTrue(wait_until(lambda: voice.proactive_status()["queued"] == 1),
                        "the observer tail should enqueue before querying state")
        ctx = {"runtime": None, "pipeline": pipeline, "device_camera": None,
               "device_voice": voice, "device_link": FakeLink(),
               "agent": caps["decider"], "agent_observer": caps["observer"]}
        status, payload = tp.TrialApiRouter().handle("GET", "/api/state", {}, b"", ctx)
        self.assertEqual(status, 200)
        agent = payload["agent"]
        self.assertIn("configured", agent)
        self.assertIn("observer", agent)
        self.assertIn("proactive", agent)
        self.assertEqual(agent["proactive"]["queued"], 1)
        blob = json.dumps(payload, ensure_ascii=False)
        for secret in ("sess-1", "token", "jpeg", "ffd8", "对花生过敏", "张三"):
            self.assertNotIn(secret, blob, f"state leaked {secret!r}")


class ContextHookTests(unittest.TestCase):
    def test_presence_and_retrieval_are_system_notes_not_turns(self) -> None:
        caps, pipeline, voice = make_caps(store=FakeStore())
        self.addCleanup(run_trial.close_agent_capabilities, caps)
        real = tp.TrialPipeline({}, action_base_url="http://127.0.0.1:1/v1")
        real.bind_context_hooks(presence=pipeline.bound["presence"],
                                retrieval=pipeline.bound["retrieval"])
        system = real._compose_system("我是测试人格。")
        self.assertIn("[人物在场] 张三在场", system)
        self.assertIn("[相关记忆] 对花生过敏", system)
        self.assertIn("我是测试人格。", system)

    def test_hooks_do_not_create_chat_turns(self) -> None:
        caps, pipeline, voice = make_caps(store=FakeStore())
        self.addCleanup(run_trial.close_agent_capabilities, caps)
        real = tp.TrialPipeline({}, action_base_url="http://127.0.0.1:1/v1")
        real.bind_context_hooks(presence=pipeline.bound["presence"],
                                retrieval=pipeline.bound["retrieval"])
        real._remember_turn("你好", "好的")
        with real._history_lock:
            history = list(real._history)
        self.assertEqual([row["role"] for row in history], ["user", "assistant"])
        self.assertNotIn("张三", "".join(row["content"] for row in history))

    def test_missing_store_keeps_the_hooks_silent(self) -> None:
        caps, pipeline, voice = make_caps(store=None)
        self.addCleanup(run_trial.close_agent_capabilities, caps)
        self.assertIsNone(pipeline.bound["presence"]())
        self.assertIsNone(pipeline.bound["retrieval"]())


if __name__ == "__main__":
    unittest.main()
