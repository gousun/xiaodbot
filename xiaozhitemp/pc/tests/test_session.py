"""Session pipeline tests (S2.7 / S2.8) with fake ASR/LLM/TTS. Stdlib only."""

from __future__ import annotations

import asyncio
import logging
import sys
import unittest
from pathlib import Path
from typing import Any, AsyncIterator

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import protocol  # noqa: E402
from session import DeviceSession  # noqa: E402

def setUpModule() -> None:
    # error-path tests log on purpose; silence only while THIS module runs.
    # 原来这里是模块级 logging.disable(CRITICAL) 且从不恢复——discover 会先 import
    # 所有测试模块，于是整个测试套件的日志被全局关掉，导致其它模块的
    # assertLogs 断言全部失败（0007 就是这么被误伤的）。
    logging.disable(logging.CRITICAL)


def tearDownModule() -> None:
    logging.disable(logging.NOTSET)

# --- fixture data (independent of production implementation) -------------
HELLO = (
    '{"type":"hello","proto":1,"device_id":"s3-xiaozhi",'
    '"sample_rate":16000,"channels":1,"format":"pcm_s16le"}'
)
PCM_IN_1 = b"\x01\x02\x03\x04"
PCM_IN_2 = b"\x05\x06\x07\x08"
PCM_IN = PCM_IN_1 + PCM_IN_2

FAKE_ASR_TEXT = "今天天气怎么样"
FAKE_LLM_DELTAS = ["今天", "晴，", "适合出门"]
FAKE_LLM_TEXT = "今天晴，适合出门"
# 5 sample-pairs -> 10 bytes; session will slice with pcm_chunk=4
FAKE_TTS_PCM = b"\x10\x00\x20\x00\x30\x00\x40\x00\x50\x00"


class FakeAsr:
    """Sync ASR callable: records the audio it was given, returns fixed text."""

    def __init__(self, text: str = FAKE_ASR_TEXT, fail: bool = False) -> None:
        self.text = text
        self.fail = fail
        self.calls: list[bytes] = []

    def __call__(self, audio: bytes) -> str:
        self.calls.append(audio)
        if self.fail:
            raise RuntimeError("asr boom")
        return self.text


class FakeLLM:
    """Async-generator LLM: records user text, yields fixed deltas."""

    def __init__(
        self,
        deltas: list[str] | None = None,
        fail_after: int | None = None,
        delay: float = 0.0,
    ) -> None:
        self.deltas = list(FAKE_LLM_DELTAS if deltas is None else deltas)
        self.fail_after = fail_after  # raise after yielding N deltas
        self.delay = delay  # per-delta delay (simulates real network LLM)
        self.calls: list[str] = []

    async def __call__(self, text: str) -> AsyncIterator[str]:
        self.calls.append(text)
        for i, delta in enumerate(self.deltas):
            if self.fail_after is not None and i >= self.fail_after:
                raise RuntimeError("llm boom")
            if self.delay:
                await asyncio.sleep(self.delay)
            yield delta
        if self.fail_after is not None and self.fail_after >= len(self.deltas):
            raise RuntimeError("llm boom")


class FakeTTS:
    """Fake streaming TTS: records text, yields fixed PCM (or fails).

    Implements the S2.7 streaming contract: ``tts(text)`` returns an async
    iterator of PCM chunks.
    """

    def __init__(self, pcm: bytes = FAKE_TTS_PCM, fail: bool = False) -> None:
        self.pcm = pcm
        self.fail = fail
        self.calls: list[str] = []

    def __call__(self, text: str) -> AsyncIterator[bytes]:
        async def gen() -> AsyncIterator[bytes]:
            self.calls.append(text)
            if self.fail:
                raise RuntimeError("tts boom")
            if self.pcm:
                yield self.pcm

        return gen()


class Recorder:
    """Captures outbound frames as a list of ('text'|'binary', payload)."""

    def __init__(self) -> None:
        self.frames: list[tuple[str, Any]] = []

    async def send_text(self, data: str) -> None:
        self.frames.append(("text", data))

    async def send_binary(self, data: bytes) -> None:
        self.frames.append(("binary", data))

    def types(self) -> list[str]:
        out = []
        for kind, payload in self.frames:
            if kind == "binary":
                out.append("<binary>")
            else:
                out.append(protocol.decode_message(payload)["type"])
        return out

    def text_payloads(self, msg_type: str) -> list[dict]:
        return [
            protocol.decode_message(payload)
            for kind, payload in self.frames
            if kind == "text" and protocol.decode_message(payload)["type"] == msg_type
        ]


def make_session(asr=None, llm=None, tts=None, pcm_chunk: int = 4):
    rec = Recorder()
    session = DeviceSession(
        send_text=rec.send_text,
        send_binary=rec.send_binary,
        asr=asr or FakeAsr(),
        llm=llm or FakeLLM(),
        tts=tts or FakeTTS(),
        pcm_chunk=pcm_chunk,
    )
    return session, rec


class TestHelloReady(unittest.TestCase):
    def test_hello_replies_ready(self):
        import asyncio

        async def run():
            session, rec = make_session()
            self.assertFalse(session.ready)
            await session.on_text(HELLO)
            self.assertTrue(session.ready)
            self.assertFalse(session.listening)
            return rec

        rec = asyncio.run(run())
        self.assertEqual(rec.frames, [("text", protocol.make_ready())])
        self.assertEqual(rec.types(), ["ready"])


class TestFullPipeline(unittest.IsolatedAsyncioTestCase):
    async def test_listen_pipeline_order_and_payloads(self):
        asr, llm, tts = FakeAsr(), FakeLLM(), FakeTTS()
        session, rec = make_session(asr=asr, llm=llm, tts=tts, pcm_chunk=4)

        await session.on_text(HELLO)
        await session.on_text(protocol.make_listen_start())
        self.assertTrue(session.listening)
        await session.on_binary(PCM_IN_1)
        await session.on_binary(PCM_IN_2)
        self.assertEqual(session.captured_bytes, len(PCM_IN))
        await session.on_text(protocol.make_listen_stop(protocol.REASON_BUTTON))
        self.assertFalse(session.listening)
        self.assertEqual(session.captured_bytes, 0)

        # ASR must receive the aggregated PCM of this utterance only
        self.assertEqual(asr.calls, [PCM_IN])
        self.assertEqual(llm.calls, [FAKE_ASR_TEXT])
        self.assertEqual(tts.calls, [FAKE_LLM_TEXT])

        # exact frame sequence (S2.7): stt -> llm.delta* -> tts.start ->
        # binary* -> tts.end -> llm.done
        expected: list[tuple[str, Any]] = [
            ("text", protocol.make_stt(FAKE_ASR_TEXT)),
        ]
        for delta in FAKE_LLM_DELTAS:
            expected.append(("text", protocol.make_llm_delta(delta)))
        expected.append(("text", protocol.make_tts_start()))
        # pcm_chunk=4 slices FAKE_TTS_PCM (10 bytes) into 4/4/2
        expected.append(("binary", FAKE_TTS_PCM[0:4]))
        expected.append(("binary", FAKE_TTS_PCM[4:8]))
        expected.append(("binary", FAKE_TTS_PCM[8:10]))
        expected.append(("text", protocol.make_tts_end()))
        expected.append(("text", protocol.make_llm_done(FAKE_LLM_TEXT)))

        # first frame is ready
        self.assertEqual(rec.frames[0], ("text", protocol.make_ready()))
        self.assertEqual(rec.frames[1:], expected)

    async def test_binary_outside_listen_is_dropped(self):
        asr = FakeAsr()
        session, rec = make_session(asr=asr)
        await session.on_text(HELLO)
        await session.on_binary(b"\xff\xff")
        self.assertEqual(session.captured_bytes, 0)
        self.assertEqual(asr.calls, [])

    async def test_new_listen_clears_previous_audio(self):
        asr = FakeAsr()
        session, _rec = make_session(asr=asr)
        await session.on_text(HELLO)
        await session.on_text(protocol.make_listen_start())
        await session.on_binary(b"\x01\x02")
        await session.on_text(protocol.make_listen_stop(protocol.REASON_BUTTON))
        await session.on_text(protocol.make_listen_start())
        await session.on_binary(b"\x03\x04")
        await session.on_text(protocol.make_listen_stop(protocol.REASON_TIMEOUT))
        self.assertEqual(asr.calls, [b"\x01\x02", b"\x03\x04"])


class TestEmptyAsr(unittest.IsolatedAsyncioTestCase):
    async def test_empty_asr_sends_stt_and_error(self):
        asr, llm, tts = FakeAsr(text=""), FakeLLM(), FakeTTS()
        session, rec = make_session(asr=asr, llm=llm, tts=tts)

        await session.on_text(HELLO)
        await session.on_text(protocol.make_listen_start())
        await session.on_binary(PCM_IN)
        await session.on_text(protocol.make_listen_stop(protocol.REASON_BUTTON))

        self.assertEqual(rec.types(), ["ready", "stt", "error"])
        stt = rec.text_payloads("stt")
        self.assertEqual(stt[0]["text"], "")
        err = rec.text_payloads("error")
        self.assertEqual(err[0]["code"], protocol.ERR_EMPTY_ASR)
        self.assertIsInstance(err[0]["message"], str)
        self.assertTrue(err[0]["message"])
        # LLM/TTS never reached
        self.assertEqual(llm.calls, [])
        self.assertEqual(tts.calls, [])


class TestErrorPaths(unittest.IsolatedAsyncioTestCase):
    async def test_llm_failure_sends_error(self):
        asr = FakeAsr()
        llm = FakeLLM(deltas=["partial"], fail_after=1)
        tts = FakeTTS()
        session, rec = make_session(asr=asr, llm=llm, tts=tts)

        await session.on_text(HELLO)
        await session.on_text(protocol.make_listen_start())
        await session.on_binary(PCM_IN)
        await session.on_text(protocol.make_listen_stop(protocol.REASON_BUTTON))

        self.assertEqual(rec.types(), ["ready", "stt", "llm.delta", "error"])
        err = rec.text_payloads("error")[0]
        self.assertEqual(err["code"], protocol.ERR_LLM)
        self.assertIn("llm boom", err["message"])
        self.assertEqual(tts.calls, [])
        self.assertNotIn("tts.start", rec.types())
        self.assertNotIn("llm.done", rec.types())

    async def test_tts_failure_sends_error(self):
        asr = FakeAsr()
        llm = FakeLLM()
        tts = FakeTTS(fail=True)
        session, rec = make_session(asr=asr, llm=llm, tts=tts)

        await session.on_text(HELLO)
        await session.on_text(protocol.make_listen_start())
        await session.on_binary(PCM_IN)
        await session.on_text(protocol.make_listen_stop(protocol.REASON_BUTTON))

        self.assertEqual(
            rec.types(), ["ready", "stt", "llm.delta", "llm.delta", "llm.delta", "error"]
        )
        err = rec.text_payloads("error")[0]
        self.assertEqual(err["code"], protocol.ERR_TTS)
        self.assertIn("tts boom", err["message"])
        self.assertNotIn("tts.start", rec.types())
        self.assertNotIn("llm.done", rec.types())

    async def test_bad_json_frame_sends_protocol_error(self):
        session, rec = make_session()
        await session.on_text(HELLO)
        await session.on_text("{oops")
        err = rec.text_payloads("error")[0]
        self.assertEqual(err["code"], protocol.ERR_PROTOCOL)


class TestTextInjection(unittest.IsolatedAsyncioTestCase):
    async def test_inject_skips_asr_and_runs_llm_tts(self):
        asr, llm, tts = FakeAsr(), FakeLLM(), FakeTTS()
        session, rec = make_session(asr=asr, llm=llm, tts=tts)

        await session.on_text(HELLO)
        await session.inject_text("打开灯")

        self.assertEqual(asr.calls, [])  # injected text bypasses ASR
        self.assertEqual(llm.calls, ["打开灯"])
        self.assertEqual(tts.calls, [FAKE_LLM_TEXT])

        self.assertEqual(rec.types()[0], "ready")
        self.assertEqual(rec.types()[1], "stt")
        self.assertEqual(rec.text_payloads("stt")[0]["text"], "打开灯")
        self.assertIn("llm.done", rec.types())
        self.assertIn("tts.end", rec.types())
        self.assertEqual(rec.text_payloads("llm.done")[0]["text"], FAKE_LLM_TEXT)

    async def test_inject_empty_text_sends_empty_asr_error(self):
        asr, llm = FakeAsr(), FakeLLM()
        session, rec = make_session(asr=asr, llm=llm)
        await session.on_text(HELLO)
        await session.inject_text("   ")
        self.assertEqual(rec.types(), ["ready", "stt", "error"])
        self.assertEqual(rec.text_payloads("error")[0]["code"], protocol.ERR_EMPTY_ASR)
        self.assertEqual(llm.calls, [])

    async def test_inject_before_ready_raises(self):
        session, _rec = make_session()
        with self.assertRaises(RuntimeError):
            await session.inject_text("hi")


class TestSentencePipelining(unittest.IsolatedAsyncioTestCase):
    async def test_first_sentence_tts_before_llm_finishes(self) -> None:
        """首句生成完就开播（tts.start 插在 llm.delta 流中间）。"""
        asr = FakeAsr()
        llm = FakeLLM(deltas=["第一句。", "第二句", "继续。"], delay=0.05)
        tts = FakeTTS()
        session, rec = make_session(asr=asr, llm=llm, tts=tts, pcm_chunk=4)

        await session.on_text(HELLO)
        await session.on_text('{"type":"listen.start"}')
        await session.on_binary(PCM_IN)
        await session.on_text('{"type":"listen.stop","reason":"button"}')

        types = rec.types()
        # 按句切分调用 TTS（第二、三段拼成一句直到句号）
        self.assertEqual(tts.calls, ["第一句。", "第二句继续。"])
        # 流水线证据：tts.start 早于最后一段 llm.delta
        i_start = types.index("tts.start")
        i_last_delta = len(types) - 1 - types[::-1].index("llm.delta")
        self.assertLess(i_start, i_last_delta)
        # 首尾结构仍符合 S2.7
        self.assertEqual(types[0], "ready")
        self.assertEqual(types[1], "stt")
        self.assertEqual(types[-2:], ["tts.end", "llm.done"])
        self.assertEqual(
            rec.text_payloads("llm.done")[0]["text"], "第一句。第二句继续。"
        )

    async def test_comma_boundary_after_min_length(self) -> None:
        """无句号回复：逗号累积 >=10 字即开播，不等整段答完。"""
        llm = FakeLLM(deltas=["这是一句足够长的开场白，", "后面还有内容。"], delay=0.05)
        tts = FakeTTS()
        session, rec = make_session(llm=llm, tts=tts, pcm_chunk=4)

        await session.on_text(HELLO)
        await session.inject_text("测试")

        self.assertEqual(tts.calls, ["这是一句足够长的开场白，", "后面还有内容。"])
        types = rec.types()
        i_start = types.index("tts.start")
        i_last_delta = len(types) - 1 - types[::-1].index("llm.delta")
        self.assertLess(i_start, i_last_delta)


if __name__ == "__main__":
    unittest.main()
