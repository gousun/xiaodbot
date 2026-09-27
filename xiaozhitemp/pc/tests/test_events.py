"""``on_event`` hook tests — the UI integration surface. Stdlib only."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from session import DeviceSession  # noqa: E402
from test_session import FAKE_ASR_TEXT, FakeAsr, FakeLLM, FakeTTS, HELLO, Recorder  # noqa: E402


def make_session(asr: FakeAsr | None = None):
    rec = Recorder()
    events: list[tuple[str, dict]] = []
    session = DeviceSession(
        send_text=rec.send_text,
        send_binary=rec.send_binary,
        asr=asr if asr is not None else FakeAsr(),
        llm=FakeLLM(),
        tts=FakeTTS(),
        on_event=lambda name, data: events.append((name, data)),
    )
    return session, rec, events


class TestSessionEvents(unittest.IsolatedAsyncioTestCase):
    async def test_hello_emits_ready_with_device_id(self) -> None:
        session, _rec, events = make_session()
        await session.on_text(HELLO)
        self.assertEqual(events[0][0], "ready")
        self.assertEqual(events[0][1]["device_id"], "s3-xiaozhi")

    async def test_inject_pipeline_event_order(self) -> None:
        session, rec, events = make_session()
        await session.on_text(HELLO)
        await session.inject_text("你好")

        names = [n for n, _ in events]
        self.assertEqual(
            names, ["ready", "stt", "tts_start", "tts_end", "llm_done"]
        )
        # events carry the payloads the UI displays
        stt = next(d for n, d in events if n == "stt")
        self.assertEqual(stt["text"], "你好")
        done = next(d for n, d in events if n == "llm_done")
        self.assertEqual(done["text"], "今天晴，适合出门")
        # frames still flow to the device unchanged
        self.assertIn("llm.done", rec.types())

    async def test_listen_cycle_emits_capture_events(self) -> None:
        session, _rec, events = make_session()
        await session.on_text(HELLO)
        await session.on_text('{"type":"listen.start"}')
        await session.on_binary(b"\x01\x02")
        await session.on_text('{"type":"listen.stop","reason":"button"}')

        names = [n for n, _ in events]
        self.assertIn("listen_start", names)
        stop = next(d for n, d in events if n == "listen_stop")
        self.assertEqual(stop, {"reason": "button", "bytes": 2})

    async def test_empty_asr_emits_error_event(self) -> None:
        session, _rec, events = make_session(asr=FakeAsr(text=""))
        await session.on_text(HELLO)
        await session.on_text('{"type":"listen.start"}')
        await session.on_binary(b"\x01\x02")
        await session.on_text('{"type":"listen.stop","reason":"timeout"}')

        err = next(d for n, d in events if n == "error")
        self.assertEqual(err["code"], "empty_asr")

    async def test_llm_failure_emits_error_event(self) -> None:
        rec = Recorder()
        events: list[tuple[str, dict]] = []
        session = DeviceSession(
            send_text=rec.send_text,
            send_binary=rec.send_binary,
            asr=FakeAsr(),
            llm=FakeLLM(fail_after=0),
            tts=FakeTTS(),
            on_event=lambda name, data: events.append((name, data)),
        )
        await session.on_text(HELLO)
        await session.inject_text("hi")

        err = next(d for n, d in events if n == "error")
        self.assertEqual(err["code"], "llm_error")
        self.assertNotIn("tts_start", [n for n, _ in events])


if __name__ == "__main__":
    unittest.main()
