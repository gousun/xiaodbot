import json
import threading
import unittest

from device_voice import DeviceVoice, VoiceError, _empty_metrics

STREAM_ID = "0123456789abcdef0123456789abcdef"
PCM = b"\x01\x00" * 2048


class OneChunkTTS:
    def iter_pcm_chunks(self, _text, **_kwargs):
        yield PCM


class ChunkAckDiagnosticTests(unittest.TestCase):
    def test_sixteen_slot_status_is_retained_without_retrying_failed_chunk(self):
        voice = self.make_voice((400, {"ok":False,"error":"chunk_receive_failed"}),
            status_response=(200, {"ok":True,"stream_id":STREAM_ID,"phase":"stream_playing",
                "stream_error":"chunk_receive","busy":True,"queue_depth":16,
                "received_bytes":4096,"played_bytes":0,"received_chunks":1}))
        with self.assertRaisesRegex(VoiceError,'acknowledgement failed'):
            voice._stream_play('synthetic',threading.Event(),7,3)
        self.assertEqual(voice._playback_metrics(7)['chunk_ack_status_queue_depth'],16)
        self.assertEqual(sum('/voice/stream/chunk?' in path for _,path in voice.requests),1)

    def make_voice(self, response, status_response=None):
        voice = DeviceVoice.__new__(DeviceVoice)
        voice._lock = threading.RLock()
        voice._closed = threading.Event()
        voice._generation = 7
        voice._state = {"phase": "synthesizing", "busy": True,
                        "metrics": _empty_metrics()}
        voice._device_maybe_busy = False
        voice.tts = OneChunkTTS()
        connection = {"ip": "127.0.0.1", "token": "synthetic", "connection_generation": 3}
        voice._connection = lambda _expected=None: connection
        voice._cancel_stream = lambda _connection: None
        voice.requests = []

        def request(_connection, existing, method, path, *, body=b"", **_kwargs):
            voice.requests.append((method, path))
            if path == "/voice/stream/start":
                payload = {"ok": True, "stream_id": STREAM_ID,
                           "max_chunk_bytes": 8192, "next_seq": 0}
                return 200, json.dumps(payload).encode(), existing
            if path.startswith("/voice/stream/chunk?"):
                status, payload = response
                raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
                return status, raw, existing
            if path == "/voice/status":
                status, payload = status_response or (503, {})
                raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
                return status, raw, existing
            raise AssertionError("unexpected synthetic request")

        voice._stream_http = request
        return voice

    def test_failure_categories_publish_only_bounded_ack_metadata(self):
        cases = (
            (409, {"ok": False, "error": "stream_state_or_sequence"},
             "http", 409, None, None, "stream_state_or_sequence", "json"),
            (400, {"ok": False, "error": "chunk_receive_failed"},
             "http", 400, None, None, "chunk_receive_failed", "json"),
            (400, {"ok": False, "error": "invalid_content_type"},
             "http", 400, None, None, "invalid_content_type", "json"),
            (400, {"ok": False, "error": "untrusted response detail"},
             "http", 400, None, None, "other", "json"),
            (400, {"ok": False, "error": ["SECRET_LIST_ERROR"]},
             "http", 400, None, None, "other", "json"),
            (200, {"ok": False, "next_seq": 1, "accepted_bytes": len(PCM)},
             "ok", 200, 1, len(PCM), "other", "json"),
            (200, {"ok": True, "next_seq": 0, "accepted_bytes": len(PCM)},
             "sequence", 200, 0, len(PCM), "other", "json"),
            (200, {"ok": True, "next_seq": 1, "accepted_bytes": len(PCM) - 2},
             "accepted_bytes", 200, 1, len(PCM) - 2, "other", "json"),
        )
        for (status, payload, category, expected_status, actual_seq, actual_bytes,
             expected_error_code, expected_response_kind) in cases:
            with self.subTest(category=category):
                voice = self.make_voice((status, payload))
                with self.assertRaisesRegex(
                        VoiceError, "device audio stream acknowledgement failed"):
                    voice._stream_play("synthetic", threading.Event(), 7, 3)
                metrics = voice._playback_metrics(7)
                self.assertEqual(metrics["chunk_ack_failure"], category)
                self.assertEqual(metrics["chunk_ack_http_status"], expected_status)
                self.assertEqual(metrics["chunk_ack_seq"], 0)
                self.assertEqual(metrics["chunk_ack_expected_next_seq"], 1)
                self.assertEqual(metrics["chunk_ack_actual_next_seq"], actual_seq)
                self.assertEqual(metrics["chunk_ack_expected_accepted_bytes"], len(PCM))
                self.assertEqual(metrics["chunk_ack_actual_accepted_bytes"], actual_bytes)
                self.assertEqual(metrics["chunk_ack_error_code"], expected_error_code)
                self.assertEqual(metrics["chunk_ack_response_kind"], expected_response_kind)
                self.assertEqual(metrics["chunk_ack_acked_chunks"], 0)
                self.assertNotIn("stream_id", metrics)
                self.assertNotIn("response", metrics)

    def test_real_stream_play_categorizes_empty_and_non_json_400_without_retaining_body(self):
        cases = ((b"", "empty"),
                 (b"parser rejected SECRET_RAW_BODY", "non_json"),
                 (b'{"error":"unknown SECRET_JSON_BODY"}', "json"))
        for raw, response_kind in cases:
            with self.subTest(response_kind=response_kind, empty=not raw):
                status_response = (200, {
                    "ok": True, "stream_id": STREAM_ID, "stream_error": "audio_write",
                    "phase": "stream_playing", "busy": True,
                    "received_bytes": 16384, "played_bytes": 0,
                    "received_chunks": 2, "queue_depth": 0,
                    "pending_bytes": 16384, "underrun_count": 1,
                })
                voice = self.make_voice(
                    (400, raw), status_response=status_response)
                with self.assertRaisesRegex(
                        VoiceError, "device audio stream acknowledgement failed"):
                    voice._stream_play("synthetic", threading.Event(), 7, 3)
                metrics = voice._playback_metrics(7)
                self.assertEqual(metrics["chunk_ack_error_code"], "other")
                self.assertEqual(metrics["chunk_ack_response_kind"], response_kind)
                self.assertEqual(metrics["chunk_ack_status_stream_error"], "audio_write")
                self.assertEqual(metrics["chunk_ack_status_received_bytes"], 16384)
                self.assertEqual(metrics["chunk_ack_status_played_bytes"], 0)
                self.assertEqual(metrics["chunk_ack_status_received_chunks"], 2)
                self.assertEqual(metrics["chunk_ack_status_queue_depth"], 0)
                self.assertEqual(metrics["chunk_ack_status_pending_bytes"], 16384)
                self.assertEqual(metrics["chunk_ack_status_underrun_count"], 1)
                self.assertEqual(metrics["chunk_ack_status_phase"], "stream_playing")
                self.assertNotIn(b"SECRET", repr(metrics).encode())

    def test_status_from_a_different_stream_is_not_attached(self):
        voice = self.make_voice(
            (400, {"ok": False, "error": "chunk_receive_failed"}),
            status_response=(200, {"ok": True, "stream_id": "f" * 32,
                                   "stream_error": "audio_write", "busy": True,
                                   "received_bytes": 16384, "played_bytes": 0,
                                   "queue_depth": 0, "pending_bytes": 16384}))
        with self.assertRaisesRegex(
                VoiceError, "device audio stream acknowledgement failed"):
            voice._stream_play("synthetic", threading.Event(), 7, 3)
        metrics = voice._playback_metrics(7)
        self.assertEqual(metrics["chunk_ack_error_code"], "chunk_receive_failed")
        self.assertIsNone(metrics["chunk_ack_status_stream_error"])
        self.assertIsNone(metrics["chunk_ack_status_received_bytes"])

    def test_untrusted_status_types_map_to_other_without_retaining_values(self):
        voice = self.make_voice(
            (400, {"ok": False, "error": "chunk_receive_failed"}),
            status_response=(200, {
                "ok": True, "stream_id": STREAM_ID,
                "stream_error": ["SECRET_STREAM_ERROR"],
                "phase": {"private": "SECRET_PHASE"}, "busy": True,
                "received_bytes": 16384, "played_bytes": 0,
                "queue_depth": 0, "pending_bytes": 16384,
            }))
        with self.assertRaisesRegex(
                VoiceError, "device audio stream acknowledgement failed"):
            voice._stream_play("synthetic", threading.Event(), 7, 3)
        metrics = voice._playback_metrics(7)
        self.assertEqual(metrics["chunk_ack_status_stream_error"], "other")
        self.assertEqual(metrics["chunk_ack_status_phase"], "other")
        self.assertNotIn(b"SECRET", repr(metrics).encode())


if __name__ == "__main__":
    unittest.main(verbosity=2)
