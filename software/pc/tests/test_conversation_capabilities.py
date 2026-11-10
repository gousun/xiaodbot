import base64
import asyncio
import json
import queue
import socket
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock

from conversation_capabilities import (
    answer_device_speech_capability_question,
    answer_hardware_capability_question,
    detect_singing_request,
)
from mimo_api import MAX_TTS_EVENT_BYTES, MiMoError, MiMoTTS
from device_voice import DeviceVoice, VoiceError
from llm_reply import ReplyGenerator


class SingingIntentTests(unittest.TestCase):
    def test_direct_requests_enable_singing(self):
        for text in ("给我唱首歌", "给我唱歌", "唱歌", "唱一段", "唱一下",
                     "我想听你唱歌", "请你唱一段", "再唱几句"):
            with self.subTest(text=text):
                self.assertTrue(detect_singing_request(text))

    def test_capability_questions_and_mentions_do_not_enable_singing(self):
        for text in ("你会唱歌吗", "你可以唱歌吗", "你能不能唱歌", "你能不能唱一首歌？",
                     "我朋友会唱歌", "你觉得唱歌怎么样", "唱歌是什么", "教我唱歌",
                     "不要唱歌就讲故事", "唱歌也拒绝", "他说唱歌"):
            with self.subTest(text=text):
                self.assertFalse(detect_singing_request(text))

    def test_negated_and_quoted_requests_do_not_enable_singing(self):
        for text in ("别唱歌", "我不想听你唱歌", "不要唱", "他说‘给我唱首歌’"):
            with self.subTest(text=text):
                self.assertFalse(detect_singing_request(text))

    def test_concise_continuation_uses_recent_user_request(self):
        history = [{"role": "user", "content": "给我唱首歌"}]
        self.assertTrue(detect_singing_request("再来一段", history=history))
        self.assertTrue(detect_singing_request("再来一段", history=[
            {"role": "user", "content": "给我唱首歌"},
            {"role": "assistant", "content": "原创歌词"},
            {"role": "user", "content": "再来一段"},
        ]))
        self.assertFalse(detect_singing_request("再来一段", history=[{"role": "assistant", "content": "唱歌"}]))


class HardwareCapabilityAnswerTests(unittest.TestCase):
    def test_explicit_robot_head_capability_questions_use_canonical_specs(self):
        for text in ("你能左右转头吗？", "你的头能左右转吗？", "小a的头支持上下俯仰吗？"):
            with self.subTest(text=text):
                answer = answer_hardware_capability_question(text)
                self.assertIsNotNone(answer)
                self.assertIn("左右转动", answer)
                self.assertIn("上下俯仰", answer)

    def test_screen_capability_question_uses_current_debug_display_state(self):
        self.assertEqual(
            answer_hardware_capability_question("圆屏能跟着歌眨眼吗？"),
            "圆屏当前显示调试信息，没有接入表情动画控制。",
        )
        self.assertEqual(
            answer_hardware_capability_question("屏幕现在显示什么？"),
            "圆屏当前显示调试信息。",
        )

    def test_nonquestions_commands_and_personal_questions_are_not_overridden(self):
        for text in (
            "你能左右转头", "请你转头看看", "你能帮我左右转头一下吗？",
            "我的头能左右转吗？", "我朋友的头能左右转吗？",
            "唱歌时圆屏眨着光，好可爱。",
        ):
            with self.subTest(text=text):
                self.assertIsNone(answer_hardware_capability_question(text))

    def test_speaker_and_singing_capability_questions_answer_without_synthesis(self):
        for text in ("你没有嘴怎么说话？", "你没嘴如何发声？"):
            with self.subTest(text=text):
                self.assertEqual(
                    answer_device_speech_capability_question(text),
                    "我通过扬声器说话。",
                )
        for text in ("你可以唱歌吗", "你可以唱歌吗？", "你会唱歌吗？", "你能不能唱一首歌？"):
            with self.subTest(text=text):
                self.assertEqual(
                    answer_device_speech_capability_question(text),
                    "可以，我能通过扬声器唱歌。",
                )
                self.assertFalse(detect_singing_request(text))

    def test_speech_capability_helper_does_not_handle_requests_mentions_or_other_people(self):
        for text in (
            "给我唱歌", "请你唱一段", "我朋友会唱歌吗？", "他说‘你可以唱歌吗’",
            "我怎么才能学唱歌？",
        ):
            with self.subTest(text=text):
                self.assertIsNone(answer_device_speech_capability_question(text))
        self.assertTrue(detect_singing_request("给我唱歌"))


class _SseResponse:
    def __init__(self, lines=None, on_read=None):
        if lines is None:
            audio = base64.b64encode(b"\x00\x00" * 24).decode("ascii")
            event = {"choices": [{"delta": {"audio": {"data": audio}}}]}
            lines = [b"data: " + json.dumps(event).encode() + b"\n", b"\n", b"data: [DONE]\n"]
        self.lines = iter(lines)
        self.on_read = on_read
        self.read_sizes = []

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def readline(self, size=-1):
        self.read_sizes.append(size)
        if self.on_read:
            self.on_read()
        line = next(self.lines, b"")
        return line[:size] if size >= 0 else line


class _CaptureOpener:
    def __init__(self, response=None):
        self.request = None
        self.response = response

    def open(self, request, timeout=None):
        self.request = request
        return self.response or _SseResponse()


class MiMoSingingModeTests(unittest.TestCase):
    def test_everyday_taste_prompt_encourages_direct_content_first(self):
        class Client:
            prompt = ""

            async def stream_chat(self, prompt):
                self.prompt = prompt
                yield "外脆里软，咸香明显。"

        client = Client()
        reply = asyncio.run(ReplyGenerator(client=client).generate("麦当劳薯条好吃吗？"))
        self.assertIn("外脆里软", reply)
        self.assertIn("直接聊具体风味、质感或审美角度", client.prompt)
        self.assertIn("不必先解释没嘴、没法品尝", client.prompt)
        self.assertIn("只有用户明确问你是否亲自吃过或经历过时，才说明没有真实经历", client.prompt)

    def test_reply_prompt_requests_short_lyrics_without_control_tag(self):
        class Client:
            prompt = ""

            async def stream_chat(self, prompt):
                self.prompt = prompt
                yield "夜风轻轻吹"

        client = Client()
        reply = asyncio.run(ReplyGenerator(client=client).generate(
            "给我唱首歌", speech_mode="singing"))
        self.assertEqual(reply, "夜风轻轻吹")
        self.assertIn("原创中文歌词", client.prompt)
        self.assertNotIn("(唱歌)", client.prompt)

    def test_only_singing_mode_adds_official_prefix_to_assistant_text(self):
        for mode, expected in (("speech", "你好"), ("singing", "(唱歌)你好")):
            with self.subTest(mode=mode):
                tts = MiMoTTS(api_key="test", network_mode="direct")
                opener = _CaptureOpener()
                tts.opener = opener
                list(tts.iter_pcm_chunks("你好", mode=mode))
                payload = json.loads(opener.request.data)
                self.assertEqual(payload["messages"][0]["role"], "assistant")
                self.assertEqual(payload["messages"][0]["content"], expected)
                self.assertEqual(payload["audio"]["format"], "pcm16")
                self.assertTrue(payload["stream"])

    def test_singing_accepts_large_bounded_sse_event_and_still_yields_small_chunks(self):
        pcm24 = b"\x01\x00" * 60_000
        encoded = base64.b64encode(pcm24).decode("ascii")
        event = {"choices": [{"delta": {"audio": {"data": encoded}}}]}
        response = _SseResponse([b"data: " + json.dumps(event).encode() + b"\n", b"data: [DONE]\n"])
        tts = MiMoTTS(api_key="test", network_mode="direct")
        tts.opener = _CaptureOpener(response)
        chunks = list(tts.iter_pcm_chunks("lyrics", mode="singing"))
        self.assertGreater(response.read_sizes[0], 64 * 1024)
        self.assertLessEqual(max(map(len, chunks)), 4096)
        self.assertGreater(sum(map(len, chunks)), 0)

    def test_singing_rejects_event_larger_than_finite_line_cap(self):
        response = _SseResponse([b"data: " + b"x" * MAX_TTS_EVENT_BYTES + b"\n"])
        tts = MiMoTTS(api_key="test", network_mode="direct")
        tts.opener = _CaptureOpener(response)
        with self.assertRaisesRegex(MiMoError, "event exceeded the size limit"):
            list(tts.iter_pcm_chunks("lyrics", mode="singing"))
        self.assertEqual(response.read_sizes[0], MAX_TTS_EVENT_BYTES + 1)

    def test_decoded_audio_and_device_output_caps_remain_enforced(self):
        too_much_pcm = b"\x00\x00" * (1_000_001)
        encoded = base64.b64encode(too_much_pcm).decode("ascii")
        event = {"choices": [{"delta": {"audio": {"data": encoded}}}]}
        tts = MiMoTTS(api_key="test", network_mode="direct")
        tts.opener = _CaptureOpener(_SseResponse([b"data: " + json.dumps(event).encode() + b"\n"]))
        with self.assertRaisesRegex(MiMoError, "audio exceeded the size limit"):
            list(tts.iter_pcm_chunks("lyrics", mode="singing"))

        encoded = base64.b64encode(b"\x00\x00" * 6_000).decode("ascii")
        event = {"choices": [{"delta": {"audio": {"data": encoded}}}]}
        tts.opener = _CaptureOpener(_SseResponse([b"data: " + json.dumps(event).encode() + b"\n", b"data: [DONE]\n"]))
        with self.assertRaisesRegex(MiMoError, "device size limit"):
            list(tts.iter_pcm_chunks("lyrics", mode="singing", max_output_bytes=64))

    def test_cancellation_and_total_deadline_are_preserved(self):
        encoded = base64.b64encode(b"\x00\x00" * 12_000).decode("ascii")
        event = {"choices": [{"delta": {"audio": {"data": encoded}}}]}
        tts = MiMoTTS(api_key="test", network_mode="direct")
        tts.opener = _CaptureOpener(_SseResponse([b"data: " + json.dumps(event).encode() + b"\n", b"data: [DONE]\n"]))
        cancel = threading.Event()
        chunks = tts.iter_pcm_chunks("lyrics", mode="singing", cancel_event=cancel)
        self.assertTrue(next(chunks))
        cancel.set()
        with self.assertRaisesRegex(MiMoError, "cancelled"):
            next(chunks)

        clock = [0.0]
        timeout_tts = MiMoTTS(api_key="test", timeout=2.0, network_mode="direct")
        timeout_response = _SseResponse([b": heartbeat\n", b"data: [DONE]\n"],
                                        on_read=lambda: clock.__setitem__(0, 3.0))
        timeout_tts.opener = _CaptureOpener(timeout_response)
        with mock.patch("mimo_api.time.monotonic", side_effect=lambda: clock[0]):
            with self.assertRaisesRegex(MiMoError, "request timed out"):
                list(timeout_tts.iter_pcm_chunks("lyrics", mode="singing"))

        clock = [0.0]

        def wait_past_first_audio_deadline():
            clock[0] = 21.0
            raise TimeoutError()

        first_audio_tts = MiMoTTS(api_key="test", network_mode="direct")
        first_audio_tts.opener = _CaptureOpener(_SseResponse([], on_read=wait_past_first_audio_deadline))
        with mock.patch("mimo_api.time.monotonic", side_effect=lambda: clock[0]):
            with self.assertRaisesRegex(MiMoError, "first audio timed out"):
                list(first_audio_tts.iter_pcm_chunks("lyrics", mode="singing"))

    def test_cancel_interrupts_blocked_first_audio_read_and_next_call_is_independent(self):
        client_sock, peer_sock = socket.socketpair()

        class BlockingResponse:
            def __init__(self):
                self.fp = SimpleNamespace(raw=SimpleNamespace(_sock=client_sock))

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def readline(self, size=-1):
                data = bytearray()
                while len(data) <= size:
                    part = client_sock.recv(min(4096, size + 1 - len(data)))
                    if not part:
                        if data:
                            return bytes(data)
                        return b""
                    data.extend(part)
                    if b"\n" in part:
                        return bytes(data[:data.index(b"\n") + 1])
                return bytes(data[:size])

        tts = MiMoTTS(api_key="test", network_mode="direct")
        tts.opener = _CaptureOpener(BlockingResponse())
        cancel = threading.Event()
        outcome = []

        def consume():
            try:
                outcome.extend(tts.iter_pcm_chunks("lyrics", mode="singing", cancel_event=cancel))
            except Exception as exc:  # capture the worker result for assertions
                outcome.append(exc)

        worker = threading.Thread(target=consume)
        try:
            worker.start()
            time.sleep(0.05)  # let readline enter its blocking socket read
            started = time.monotonic()
            cancel.set()
            worker.join(timeout=0.8)
            self.assertFalse(worker.is_alive(), "cancel did not interrupt socket read promptly")
            self.assertLess(time.monotonic() - started, 0.8)
            self.assertEqual(len(outcome), 1)
            self.assertIsInstance(outcome[0], MiMoError)
            self.assertIn("cancelled", str(outcome[0]))
        finally:
            peer_sock.close()
            client_sock.close()

        # A shutdown is scoped to the cancelled response and does not poison
        # a later independent request using the same adapter instance.
        tts.opener = _CaptureOpener()
        self.assertTrue(list(tts.iter_pcm_chunks("你好", mode="speech")))

    def test_device_voice_receives_mode_as_metadata_separate_from_text(self):
        voice = DeviceVoice.__new__(DeviceVoice)
        voice._events = queue.Queue()
        # on_runtime_event 全程在 self._lock 下改状态（__init__ 里建的就是它）。
        # 用 __new__ 绕过构造就要把依赖补齐，否则测到的是"对象没造好"而不是
        # 这个用例想验的"mode 作为独立 metadata 传下去"。
        voice._lock = threading.RLock()
        voice.on_runtime_event({
            "type": "reply.done",
            "turn_id": "turn-1",
            "data": {"result": {"reply_text": "原创歌词", "speech_mode": "singing"}},
        })
        self.assertEqual(voice._events.get_nowait(), ("turn-1", "原创歌词", "singing"))

    def test_device_voice_wait_handles_only_matching_runtime_terminal_events(self):
        voice = DeviceVoice.__new__(DeviceVoice)
        voice._events = queue.Queue()
        voice._events.put_nowait(("other-turn", "", "speech", "turn.error"))
        voice._events.put_nowait(("turn-1", "", "speech", "turn.error"))
        with self.assertRaisesRegex(VoiceError, "runtime turn failed"):
            voice._wait_reply_result("turn-1", threading.Event())

        voice._events = queue.Queue()
        voice._events.put_nowait(("turn-2", "", "speech", "turn.cancelled"))
        cancel = threading.Event()
        with self.assertRaisesRegex(VoiceError, "runtime turn cancelled"):
            voice._wait_reply_result("turn-2", cancel)

        voice._events = queue.Queue()
        voice._events.put_nowait(("turn-3", "stale reply", "speech"))
        cancel = threading.Event()
        cancel.set()
        with self.assertRaisesRegex(VoiceError, "voice task cancelled"):
            voice._wait_reply_result("turn-3", cancel)

    def test_device_voice_cancel_preserves_original_session_reason(self):
        class Session:
            def __init__(self):
                self.invalidations = []

            def invalidate(self, reason):
                self.invalidations.append(reason)

        voice = DeviceVoice.__new__(DeviceVoice)
        cancel = threading.Event()
        cancel.set()
        session = Session()
        voice._generation = 1
        voice._lock = threading.RLock()
        voice._cancel = cancel
        voice._active_turn = None
        voice._state = {"phase": "thinking"}
        voice._session = session
        voice._idle_coordinator = None
        voice._set = lambda _generation, phase, **fields: voice._state.update(
            phase=phase, **fields)
        voice._playback_metrics = lambda _generation: {}

        def disconnected():
            raise VoiceError("device disconnected")

        voice._connection = disconnected
        voice._do_task({"generation": 1, "cancel": cancel, "kind": "session",
                        "session_epoch": 3})
        self.assertEqual(voice._state["phase"], "cancelled")
        self.assertEqual(session.invalidations, [])

    def test_legacy_tts_without_mode_is_rejected_before_synthesis(self):
        class LegacyTTS:
            called = False

            def iter_pcm_chunks(self, text, *, cancel_event=None,
                                max_output_bytes=0, chunk_bytes=0):
                self.called = True
                return iter((b"pcm",))

        voice = DeviceVoice.__new__(DeviceVoice)
        voice.tts = LegacyTTS()
        with self.assertRaisesRegex(VoiceError, "does not support singing"):
            voice._stream_play("原创歌词", threading.Event(), 1, 1, speech_mode="singing")
        self.assertFalse(voice.tts.called)


if __name__ == "__main__":
    unittest.main()
