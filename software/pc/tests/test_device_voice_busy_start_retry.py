import json
import threading
import unittest
from collections import deque
from unittest.mock import patch

from device_voice import DeviceVoice, VoiceError, _empty_metrics


STREAM_ID = "0123456789abcdef0123456789abcdef"
PCM = b"\x01\x00" * 2048


class OneChunkTTS:
    def __init__(self):
        self.calls = 0
        self.pulls = 0

    def iter_pcm_chunks(self, text, **kwargs):
        self.calls += 1
        self.pulls += 1
        yield PCM
        self.pulls += 1


class IdleCoordinator:
    def __init__(self):
        self.played = []
        self.failed = []

    def voice_played(self, turn_id):
        self.played.append(turn_id)

    def voice_failed(self, turn_id):
        self.failed.append(turn_id)


class FakeSession:
    def __init__(self):
        self.active = True
        self.invalid_reasons = []

    def is_current(self, _epoch):
        return self.active

    def invalidate(self, reason):
        self.invalid_reasons.append(reason)
        self.active = False

    def invalidate_if_current(self, _epoch, reason):
        if not self.active:
            return False
        self.invalidate(reason)
        return True


class FakeHandoffLink:
    def __init__(self, results, events):
        self.results = list(results)
        self.events = events
        self.calls = []

    def status(self):
        return {"device": {"capabilities": ["auto_capture"]}}

    def wait_for_action_handoff(self, cancel_event, connection_generation, *, timeout):
        self.events.append("handoff")
        self.calls.append((cancel_event, connection_generation, timeout))
        return self.results.pop(0)


class FakeActionVoiceOwner:
    def __init__(self):
        self.events = []

    def begin_action_voice_playback(self, turn_id, owner_id, connection_generation):
        self.events.append(("begin", turn_id, owner_id, connection_generation))
        return True

    def end_action_voice_playback(self, turn_id, owner_id, connection_generation,
                                 playback_complete):
        self.events.append(("end", turn_id, owner_id, connection_generation, playback_complete))
        return playback_complete


def make_voice(start_responses):
    voice = DeviceVoice.__new__(DeviceVoice)
    voice._lock = threading.RLock()
    voice._closed = threading.Event()
    voice._generation = 7
    voice._state = {"phase": "synthesizing", "busy": True, "metrics": _empty_metrics()}
    voice._device_maybe_busy = False
    voice._active_token = None
    voice._active_link_generation = None
    voice.tts = OneChunkTTS()
    connection = {"ip": "127.0.0.1", "token": "fake-token", "connection_generation": 3}
    voice._connection = lambda expected=None: connection
    voice.cancel_stream_calls = 0
    voice._cancel_stream = lambda _connection: setattr(voice, "cancel_stream_calls", voice.cancel_stream_calls + 1)
    voice.requests = []
    pending_starts = list(start_responses)

    def request(_connection, existing, method, path, *, body=b"", content_type=None, timeout=5.0,
                max_response=8192):
        del content_type, timeout, max_response
        voice.requests.append((method, path, bytes(body)))
        if path == "/voice/stream/start":
            response = pending_starts.pop(0) if pending_starts else (409, {"ok": False, "error": "busy"})
        elif path.startswith("/voice/stream/chunk?"):
            response = (200, {"ok": True, "next_seq": 1, "accepted_bytes": len(body)})
        elif path.startswith("/voice/stream/end?"):
            response = (200, {"ok": True, "phase": "draining"})
        elif path == "/voice/status":
            response = (200, {"ok": True, "stream_id": STREAM_ID, "stream_error": None,
                              "busy": False, "producer_done": True, "received_bytes": len(PCM),
                              "played_bytes": len(PCM), "received_chunks": 1})
        else:
            raise AssertionError(f"unexpected fake device request: {method} {path}")
        status, payload = response
        return status, json.dumps(payload).encode("utf-8"), existing

    voice._stream_http = request
    return voice


def start_ok():
    return (200, {"ok": True, "stream_id": STREAM_ID, "max_chunk_bytes": 4096, "next_seq": 0})


class DeviceVoiceBusyStartRetryTests(unittest.TestCase):
    def test_busy_then_success_reuses_first_pcm_and_requires_full_playback(self):
        voice = make_voice([(409, {"ok": False, "error": "busy"}), start_ok()])
        coordinator = IdleCoordinator()
        voice._idle_coordinator = coordinator
        cancel = threading.Event()

        voice._stream_play("测试回复", cancel, 7, 3)

        metrics = voice._playback_metrics(7)
        start_requests = [r for r in voice.requests if r[1] == "/voice/stream/start"]
        chunk_requests = [r for r in voice.requests if r[1].startswith("/voice/stream/chunk?")]
        self.assertEqual(len(start_requests), 2)
        self.assertEqual(len(chunk_requests), 1)
        self.assertEqual(chunk_requests[0][2], PCM)
        self.assertEqual(voice.tts.calls, 1)
        self.assertEqual(metrics["first_tts_pcm_bytes"], len(PCM))
        self.assertEqual(metrics["tts_pcm_bytes_produced"], len(PCM))
        self.assertEqual(metrics["stream_start_retries"], 1)
        self.assertEqual(metrics["stream_start_last_http_status"], 200)
        self.assertEqual(metrics["stream_start_error"], None)
        self.assertEqual(metrics["sent_audio_bytes"], len(PCM))
        self.assertEqual(metrics["played_audio_bytes"], len(PCM))
        self.assertEqual(voice.cancel_stream_calls, 0)
        # Idle50 accounting still requires a nonempty stream and exact played-byte confirmation.
        voice._generation = 7
        voice._state.update(phase="thinking", busy=True)
        voice._voice_history = deque(maxlen=12)
        voice.runtime = type("Runtime", (), {"submit": lambda _self, *_a, **_kw: "turn-1"})()
        voice.asr = lambda *_a, **_kw: "请求动作"
        voice._wait_reply_result = lambda *_a, **_kw: ("已执行。", "speech")
        voice._stream_play = lambda *_a, **_kw: None
        voice._playback_metrics = lambda _generation: {
            "sent_audio_bytes": len(PCM), "played_audio_bytes": len(PCM)}
        voice._set = lambda _generation, phase, **fields: True
        voice.link = FakeActionVoiceOwner()
        task = {"generation": 7, "cancel": cancel, "mode": "conversation"}
        voice._voice_turn(b"capture", task, 3)
        self.assertEqual(coordinator.played, ["turn-1"])
        self.assertEqual(coordinator.failed, [])
        self.assertEqual([event[0] for event in voice.link.events], ["begin", "end"])
        self.assertTrue(voice.link.events[-1][-1])
        voice._voice_history = deque(maxlen=12)
        voice.link = FakeHandoffLink(["timeout"], [])
        voice._session = FakeSession()
        self.assertEqual(voice._wait_for_action_handoff(task, cancel, 3), "timeout")
        self.assertEqual(coordinator.played, ["turn-1"])
        self.assertEqual(voice._voice_history[-1]["action_handoff_status"], "timeout")
        self.assertEqual(voice._session.invalid_reasons, ["action_handoff_timeout"])

    def test_persistent_busy_times_out_without_sending_or_stopping_device_voice(self):
        voice = make_voice([])
        cancel = threading.Event()

        with patch("device_voice.STREAM_START_BUSY_WAIT_SECONDS", 0.13):
            with self.assertRaisesRegex(VoiceError, "remained busy"):
                voice._stream_play("测试回复", cancel, 7, 3)

        metrics = voice._playback_metrics(7)
        start_requests = [r for r in voice.requests if r[1] == "/voice/stream/start"]
        self.assertGreaterEqual(len(start_requests), 2)
        self.assertLessEqual(len(start_requests), 4)
        self.assertFalse(any(r[1].startswith("/voice/stream/chunk?") for r in voice.requests))
        self.assertEqual(metrics["first_tts_pcm_bytes"], len(PCM))
        self.assertEqual(metrics["sent_audio_bytes"], 0)
        self.assertEqual(metrics["played_audio_bytes"], 0)
        self.assertEqual(metrics["stream_start_error"], "busy_timeout")
        self.assertEqual(metrics["stream_start_last_http_status"], 409)
        self.assertGreaterEqual(metrics["stream_start_wait_ms"], 100)
        self.assertEqual(voice.cancel_stream_calls, 0)

    def test_nonbusy_http_error_is_not_retried(self):
        voice = make_voice([(503, {"ok": False, "error": "stream_unavailable"})])

        with self.assertRaisesRegex(VoiceError, "could not start"):
            voice._stream_play("测试回复", threading.Event(), 7, 3)

        self.assertEqual(len([r for r in voice.requests if r[1] == "/voice/stream/start"]), 1)
        self.assertEqual(voice._playback_metrics(7)["stream_start_last_http_status"], 503)
        self.assertEqual(voice._playback_metrics(7)["stream_start_error"], "http_error")

    def test_cancel_or_generation_change_after_busy_response_prevents_retry(self):
        for fence in ("cancel", "generation", "connection"):
            with self.subTest(fence=fence):
                voice = make_voice([(409, {"ok": False, "error": "busy"}), start_ok()])
                cancel = threading.Event()

                def request(_connection, existing, method, path, **kwargs):
                    voice.requests.append((method, path, bytes(kwargs.get("body", b""))))
                    if path == "/voice/stream/start":
                        if fence == "cancel":
                            cancel.set()
                        elif fence == "generation":
                            voice._generation += 1
                        else:
                            voice._connection = lambda _expected=None: (_ for _ in ()).throw(
                                VoiceError("device session changed"))
                        return 409, b'{"ok":false,"error":"busy"}', existing
                    raise AssertionError("a fenced voice turn must not send another request")

                voice._stream_http = request
                expected_error = "device session changed" if fence == "connection" else "cancelled"
                with self.assertRaisesRegex(VoiceError, expected_error):
                    voice._stream_play("测试回复", cancel, 7, 3)
                self.assertEqual(len(voice.requests), 1)
                self.assertEqual(voice.cancel_stream_calls, 0)

    def test_idle50_never_counts_partial_or_unconfirmed_playback(self):
        for sent, played in ((0, 0), (len(PCM), len(PCM) - 2), (len(PCM), None)):
            with self.subTest(sent=sent, played=played):
                voice = make_voice([start_ok()])
                coordinator = IdleCoordinator()
                voice._idle_coordinator = coordinator
                voice._generation = 7
                voice._state.update(phase="thinking", busy=True)
                voice._voice_history = deque(maxlen=12)
                voice.runtime = type("Runtime", (), {"submit": lambda _self, *_a, **_kw: "turn-2"})()
                voice.asr = lambda *_a, **_kw: "请求"
                voice._wait_reply_result = lambda *_a, **_kw: ("回复。", "speech")
                voice._stream_play = lambda *_a, **_kw: None
                voice._playback_metrics = lambda _generation: {
                    "sent_audio_bytes": sent, "played_audio_bytes": played}
                voice._set = lambda _generation, phase, **fields: True
                voice.link = FakeActionVoiceOwner()
                task = {"generation": 7, "cancel": threading.Event(), "mode": "conversation"}

                voice._voice_turn(b"capture", task, 3)

                self.assertEqual(coordinator.played, [])
                self.assertEqual(coordinator.failed, ["turn-2"])
                self.assertEqual([event[0] for event in voice.link.events], ["begin", "end"])
                self.assertFalse(voice.link.events[-1][-1])

    def test_continuous_capture_waits_before_recapture_and_stops_on_timeout(self):
        for handoff_result, expected_captures in (("completed", 2), ("no_pending", 2),
                                                  ("dropped", 2), ("timeout", 1),
                                                  ("cancelled", 1), ("disconnected", 1)):
            with self.subTest(handoff_result=handoff_result):
                voice = DeviceVoice.__new__(DeviceVoice)
                voice._lock = threading.RLock()
                voice._closed = threading.Event()
                voice._generation = 7
                voice._state = {"phase": "idle", "busy": True, "metrics": _empty_metrics()}
                voice._cancel = None
                voice._idle_coordinator = None
                voice._voice_history = deque(maxlen=12)
                voice._config = {"speech": {"conversation": {"enabled": True}}}
                voice._endpoint_detector = type("Detector", (), {
                    "status": lambda _self: {"enabled": True, "ready": True}
                })()
                voice._session = FakeSession()
                events = []
                voice.link = FakeHandoffLink([handoff_result], events)
                connection = {"connection_generation": 11}
                voice._connection = lambda _expected=None, *, expected_token=None: connection
                capture_count = 0

                def capture_auto(*_args):
                    nonlocal capture_count
                    capture_count += 1
                    events.append("capture")
                    if capture_count > 1:
                        voice._session.invalidate("fake_second_capture")
                        return None
                    return b"captured-pcm"

                def voice_turn(_pcm, task, _link_generation):
                    events.append("played")
                    task["history_capture_id"] = "capture-1"
                    task["completed_turn_id"] = "turn-1"
                    return False

                voice._capture_auto = capture_auto
                voice._voice_turn = voice_turn
                task = {"kind": "session", "generation": 7, "cancel": threading.Event(),
                        "session_epoch": 5, "duration_ms": 3000, "job_id": "job-1"}

                voice._do_task(task)

                self.assertEqual(capture_count, expected_captures)
                if expected_captures == 2:
                    self.assertLess(events.index("handoff"), events.index("capture", events.index("handoff") + 1))
                else:
                    self.assertEqual(events, ["capture", "played", "handoff"])
                self.assertEqual(voice._voice_history[0]["action_handoff_status"], handoff_result)
                self.assertEqual(voice.link.calls[0][1:], (11, 15.0))


if __name__ == "__main__":
    unittest.main()
