"""Protocol encode/decode tests (S2.4). Stdlib only."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import protocol  # noqa: E402


class TestMessageShapes(unittest.TestCase):
    """Canonical frames from spec S2.4 must serialize byte-for-byte."""

    def test_hello_matches_spec_example(self):
        raw = protocol.make_hello("s3-xiaozhi")
        self.assertEqual(
            raw,
            '{"type":"hello","proto":1,"device_id":"s3-xiaozhi",'
            '"sample_rate":16000,"channels":1,"format":"pcm_s16le"}',
        )

    def test_ready(self):
        self.assertEqual(protocol.make_ready(), '{"type":"ready"}')

    def test_listen_start(self):
        self.assertEqual(protocol.make_listen_start(), '{"type":"listen.start"}')

    def test_listen_stop_button(self):
        self.assertEqual(
            protocol.make_listen_stop(protocol.REASON_BUTTON),
            '{"type":"listen.stop","reason":"button"}',
        )

    def test_listen_stop_timeout(self):
        self.assertEqual(
            protocol.make_listen_stop(protocol.REASON_TIMEOUT),
            '{"type":"listen.stop","reason":"timeout"}',
        )

    def test_stt(self):
        self.assertEqual(
            protocol.make_stt("你好"),
            '{"type":"stt","text":"你好"}',
        )

    def test_llm_delta(self):
        self.assertEqual(
            protocol.make_llm_delta("你好"),
            '{"type":"llm.delta","text":"你好"}',
        )

    def test_llm_done(self):
        self.assertEqual(
            protocol.make_llm_done("回复全文"),
            '{"type":"llm.done","text":"回复全文"}',
        )

    def test_tts_start_matches_spec(self):
        self.assertEqual(
            protocol.make_tts_start(),
            '{"type":"tts.start","format":"pcm_s16le","sample_rate":16000}',
        )

    def test_tts_end(self):
        self.assertEqual(protocol.make_tts_end(), '{"type":"tts.end"}')

    def test_error_matches_spec(self):
        self.assertEqual(
            protocol.make_error(protocol.ERR_EMPTY_ASR, "no speech"),
            '{"type":"error","code":"empty_asr","message":"no speech"}',
        )


class TestRoundTrip(unittest.TestCase):
    def _round_trip(self, raw: str) -> dict:
        msg = protocol.decode_message(raw)
        again = protocol.decode_message(protocol.encode_message(msg))
        self.assertEqual(msg, again)
        return msg

    def test_round_trip_all_types(self):
        samples = [
            protocol.make_hello("dev-1", sample_rate=16000, channels=1),
            protocol.make_ready(),
            protocol.make_listen_start(),
            protocol.make_listen_stop(protocol.REASON_BUTTON),
            protocol.make_listen_stop(protocol.REASON_TIMEOUT),
            protocol.make_stt("hello"),
            protocol.make_llm_delta("a"),
            protocol.make_llm_done("abc"),
            protocol.make_tts_start(),
            protocol.make_tts_end(),
            protocol.make_error("code_x", "msg"),
        ]
        types = []
        for raw in samples:
            msg = self._round_trip(raw)
            types.append(msg["type"])
        self.assertEqual(
            types,
            [
                "hello",
                "ready",
                "listen.start",
                "listen.stop",
                "listen.stop",
                "stt",
                "llm.delta",
                "llm.done",
                "tts.start",
                "tts.end",
                "error",
            ],
        )

    def test_hello_fields(self):
        msg = self._round_trip(
            protocol.make_hello("s3-xiaozhi", sample_rate=22050, channels=2)
        )
        self.assertEqual(msg["type"], "hello")
        self.assertEqual(msg["proto"], 1)
        self.assertEqual(msg["device_id"], "s3-xiaozhi")
        self.assertEqual(msg["sample_rate"], 22050)
        self.assertEqual(msg["channels"], 2)
        self.assertEqual(msg["format"], "pcm_s16le")

    def test_decoded_json_is_object(self):
        raw = protocol.make_stt("x")
        obj = json.loads(raw)
        self.assertIsInstance(obj, dict)


class TestDecodeErrors(unittest.TestCase):
    def test_invalid_json(self):
        with self.assertRaises(protocol.ProtocolError):
            protocol.decode_message("{not json")

    def test_not_an_object(self):
        with self.assertRaises(protocol.ProtocolError):
            protocol.decode_message('["hello"]')

    def test_unknown_type(self):
        with self.assertRaises(protocol.ProtocolError):
            protocol.decode_message('{"type":"nope"}')

    def test_missing_required_field(self):
        with self.assertRaises(protocol.ProtocolError):
            protocol.decode_message('{"type":"hello","proto":1}')
        with self.assertRaises(protocol.ProtocolError):
            protocol.decode_message('{"type":"listen.stop"}')
        with self.assertRaises(protocol.ProtocolError):
            protocol.decode_message('{"type":"error","code":"x"}')

    def test_bytes_input(self):
        msg = protocol.decode_message(b'{"type":"ready"}')
        self.assertEqual(msg["type"], "ready")

    def test_bad_utf8(self):
        with self.assertRaises(protocol.ProtocolError):
            protocol.decode_message(b'{"type":"ready","x":"\xff\xfe"}')


class TestEncodeErrors(unittest.TestCase):
    def test_listen_stop_rejects_unknown_reason(self):
        with self.assertRaises(protocol.ProtocolError):
            protocol.make_listen_stop("nope")

    def test_unserializable(self):
        with self.assertRaises(protocol.ProtocolError):
            protocol.encode_message({"type": "ready", "x": object()})


if __name__ == "__main__":
    unittest.main()
