from __future__ import annotations

import queue
import json
import threading
import time
import unittest
from collections import deque
from types import SimpleNamespace

from app_runtime import AppRuntime
from device_voice import DeviceVoice, VoiceError, _empty_metrics
from trial_pipeline import TrialPipeline


def wait_until(predicate, timeout=2.0, interval=0.005):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


class _Cloud:
    def __init__(self, text="\u6211\u542c\u5230\u4e86\u3002"):
        self.text = text

    @property
    def chat(self):
        return SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **_kwargs):
        text = json.dumps({'reply': self.text, 'end_session': False}) if _kwargs.get('response_format') else self.text
        chunk = SimpleNamespace(choices=[SimpleNamespace(
            delta=SimpleNamespace(content=text))], usage=None)
        return _Stream([chunk])


class _Stream:
    def __init__(self, chunks):
        self.chunks = chunks
        self.response = SimpleNamespace(status_code=200)

    def __iter__(self):
        return iter(self.chunks)

    def close(self):
        pass


class _Link:
    def __init__(self, begin_result=True):
        self.owner = None
        self.begin_result = begin_result
        self.calls = []

    def camera_snapshot(self):
        return {"allowed": True, "connection": {
            "ip": "127.0.0.1", "token": "fake-token", "boot_id": "boot-a",
            "connection_generation": 9,
        }}

    def begin_action_voice_playback(self, turn_id, owner_id, generation):
        self.calls.append(("begin", turn_id, owner_id, generation))
        if not self.begin_result or self.owner is not None:
            return False
        self.owner = (turn_id, owner_id, generation)
        return True

    def end_action_voice_playback(self, turn_id, owner_id, generation, complete):
        self.calls.append(("end", turn_id, owner_id, generation, complete))
        if self.owner != (turn_id, owner_id, generation):
            return False
        self.owner = None
        return complete


class _Session:
    def __init__(self):
        self.invalid_reasons = []

    def invalidate(self, reason):
        self.invalid_reasons.append(reason)


def make_voice(runtime=None, link=None, event_queue=None):
    voice = DeviceVoice.__new__(DeviceVoice)
    voice.link = link or _Link()
    voice.runtime = runtime
    voice.asr = lambda *_args, **_kwargs: "\u8bf7\u70b9\u5934\u3002"
    voice._lock = threading.RLock()
    voice._closed = threading.Event()
    voice._generation = 1
    voice._cancel = threading.Event()
    voice._active_turn = None
    voice._active_link_generation = 9
    voice._trial_speech_states = {}
    voice._events = event_queue or queue.Queue(maxsize=64)
    voice._state = {"phase": "thinking", "busy": True, "metrics": _empty_metrics()}
    voice._voice_history = deque(maxlen=12)
    voice._idle_coordinator = None
    voice._session = _Session()
    voice._connection = lambda expected=None: {
        "ip": "127.0.0.1", "token": "fake-token", "connection_generation": 9}
    voice._history_event = lambda *_args, **_kwargs: None
    return voice


class TrialVoiceParallelBoundaryTests(unittest.TestCase):
    def test_owner_rejection_completes_owner_wait_without_queueing_or_hanging(self):
        link = _Link(begin_result=False)
        voice = make_voice(link=link)
        voice._active_turn = "turn-owner-rejected"
        event = {"type": "reply.speech_ready", "turn_id": voice._active_turn,
                 "data": {"reply_text": "\u56de\u590d"}}

        voice.on_runtime_event(event)

        state = voice._trial_speech_states[voice._active_turn]
        self.assertTrue(state["owner_ready"].is_set())
        self.assertFalse(state["owner_ok"])
        self.assertFalse(state["early"])
        self.assertTrue(voice._events.empty())
        self.assertFalse(voice.wait_for_trial_speech(
            voice._active_turn, "owner", threading.Event(), 0.05))
        self.assertEqual([call[0] for call in link.calls], ["begin"])

    def test_full_speech_queue_cancels_turn_and_releases_reserved_owner(self):
        link = _Link()
        runtime = SimpleNamespace(cancel_calls=[], cancel=lambda turn_id: (
            runtime.cancel_calls.append(turn_id) or True))
        events = queue.Queue(maxsize=1)
        events.put_nowait(("occupied", "", "speech"))
        voice = make_voice(runtime=runtime, link=link, event_queue=events)
        voice._active_turn = "turn-queue-full"

        voice.on_runtime_event({"type": "reply.speech_ready", "turn_id": voice._active_turn,
                                "data": {"reply_text": "\u56de\u590d"}})

        state = voice._trial_speech_states[voice._active_turn]
        self.assertEqual(runtime.cancel_calls, [voice._active_turn])
        self.assertFalse(state["early"])
        self.assertFalse(state["owner_ok"])
        self.assertTrue(state["owner_ready"].is_set())
        self.assertTrue(state["speech_done"].is_set())
        self.assertIsNone(link.owner)
        self.assertEqual([call[0] for call in link.calls], ["begin", "end"])
        self.assertEqual(events.get_nowait()[0], "occupied")

    def test_runtime_stop_after_early_playback_exits_voice_without_late_action(self):
        pipeline = TrialPipeline({"llm": {"model": "vision-model"}},
                                 action_base_url="http://127.0.0.1:8081/v1",
                                 cloud_client=_Cloud())
        action_started, release_action = threading.Event(), threading.Event()
        tts_started, finish_tts = threading.Event(), threading.Event()
        pipeline._local_action = lambda _text, _cancel: (
            action_started.set(), release_action.wait(3), None)[2]
        runtime = AppRuntime(pipeline)
        link = _Link()
        voice = make_voice(runtime=runtime, link=link)

        def stream_play(_text, _cancel, generation, _link_generation, **_kwargs):
            tts_started.set()
            if not finish_tts.wait(2):
                raise VoiceError("test TTS gate timed out")
            voice._update_metrics(generation, sent_audio_bytes=4, played_audio_bytes=4,
                                  first_audio_ms=1)

        voice._stream_play = stream_play
        pipeline.bind_sources(device_link=link, voice=voice)
        runtime.add_event_listener(voice.on_runtime_event)
        emitted = []
        runtime.add_event_listener(lambda event: emitted.append(event.get("type"))
                                   if event.get("type") in ("reply.speech_ready", "action.ready") else None)
        errors = []

        def run_turn():
            try:
                voice._voice_turn(b"fake pcm", {"generation": 1, "cancel": voice._cancel,
                                  "mode": "conversation", "job_id": "job-stop"}, 9)
            except Exception as exc:
                errors.append(exc)

        worker = threading.Thread(target=run_turn, daemon=True)
        try:
            worker.start()
            self.assertTrue(wait_until(lambda: voice._active_turn is not None))
            turn_id = voice._active_turn
            self.assertTrue(action_started.wait(1))
            self.assertTrue(tts_started.wait(1))
            finish_tts.set()
            self.assertTrue(wait_until(lambda: voice._trial_speech_states.get(turn_id, {}).get(
                "speech_done", threading.Event()).is_set()))
            self.assertTrue(worker.is_alive(), "voice should be waiting for action terminal")

            runtime.stop()
            worker.join(1)
            self.assertFalse(worker.is_alive(), "stop should release the voice terminal wait")
            release_action.set()
            runtime.wait_turn(turn_id, timeout=2)
            self.assertNotIn("action.ready", emitted)
            self.assertIn("reply.speech_ready", emitted)
            self.assertEqual(len(errors), 1)
            self.assertIsInstance(errors[0], VoiceError)
            self.assertTrue(voice._cancel.is_set())
            self.assertIsNone(link.owner)
        finally:
            finish_tts.set()
            release_action.set()
            voice._cancel.set()
            worker.join(1)
            runtime.close()

    def test_process_waits_for_frames_only_for_visual_and_contextual_followup(self):
        pipeline = TrialPipeline({"llm": {"model": "vision-model"}},
                                 action_base_url="http://127.0.0.1:8081/v1",
                                 cloud_client=_Cloud())
        pipeline._local_action = lambda *_args: None

        class SessionVoice:
            def status(self):
                return {"voice": {"session": {"active": True, "epoch": 3}}}

        class Frame:
            jpeg = b"\xff\xd8fake\xff\xd9"
            width = 32
            height = 24
            sequence = 1
            frame_age_ms = 0
            fetched_at = time.monotonic()
            connection_identity = ("127.0.0.1", "boot-a", 9, b"token-digest")
            transport = "http_jpeg"

        link = _Link()
        pipeline.bind_sources(device_link=link, voice=SessionVoice())
        pipeline.on_frame(Frame())
        original_wait = pipeline._wait_for_session_frame
        waits = []

        def record_wait(*args, **kwargs):
            waits.append(1)
            return original_wait(*args, **kwargs)

        pipeline._wait_for_session_frame = record_wait
        pipeline.process("\u4f60\u597d\u3002")
        self.assertEqual(waits, [], "ordinary chat should not wait for a camera frame")

        pipeline.process("\u4f60\u770b\u5230\u4e86\u4ec0\u4e48\uff1f")
        self.assertEqual(len(waits), 1, "visual requests should use the session frame wait")
        pipeline.process("\u8fd9\u4e2a\u5462\uff1f")
        self.assertEqual(len(waits), 2, "contextual visual followups should also wait")


if __name__ == "__main__":
    unittest.main()
