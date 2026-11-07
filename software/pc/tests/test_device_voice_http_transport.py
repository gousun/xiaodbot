import json
import http.client
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from device_voice import DeviceVoice, VoiceError, _empty_metrics


class _OneChunkTTS:
    def __init__(self, pcm=b"\x01\x00" * 32):
        self.pcm = pcm

    def iter_pcm_chunks(self, _text, **_kwargs):
        yield self.pcm


class _ResponseServer(ThreadingHTTPServer):
    daemon_threads = True


class DeviceVoiceHTTPTransportTests(unittest.TestCase):
    def setUp(self):
        self.requests = []
        requests = self.requests

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self):
                self.server.peer_ports.add(self.client_address[1])
                requests.append(self.path)
                body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                if self.server.playback:
                    if self.path == "/voice/stream/start":
                        status, payload = 200, {"ok": True, "stream_id": "a" * 32,
                                                "max_chunk_bytes": self.server.max_chunk_bytes, "next_seq": 0,
                                                "persistent_http": self.server.persistent_http,
                                                "chunk_encoding": "mulaw" if self.server.mulaw else None,
                                                "max_pcm_chunk_bytes": self.server.max_chunk_bytes*2 if self.server.mulaw else None}
                    elif self.path.startswith("/voice/stream/chunk?"):
                        from urllib.parse import parse_qs, urlsplit
                        query = parse_qs(urlsplit(self.path).query)
                        seq = int(query["seq"][0])
                        logical_bytes=len(body)*2 if self.headers.get('X-Audio-Format')=='mulaw' else len(body)
                        self.server.received_bytes += logical_bytes
                        self.server.received_wire_bytes += len(body)
                        self.server.received_chunks += 1
                        status, payload = 200, {"ok": True, "next_seq": seq + 1,
                                                "accepted_bytes": logical_bytes}
                    elif self.path.startswith("/voice/stream/end?"):
                        self.server.ended = True
                        status, payload = 200, {"ok": True, "phase": "draining"}
                    else:
                        status, payload = 404, {"ok": False}
                    self._send_json(status, payload, close=False)
                    return
                if self.path == "/voice/stream/start":
                    status = self.server.start_status
                    payload = ({"ok": False, "error": "busy"} if status == 409 else
                               {"ok": False, "error": "stream_unavailable"})
                else:
                    status, payload = 503, {"ok": False, "error": "stream_unavailable"}
                self._send_json(status, payload, close=True)

            def do_GET(self):
                self.server.peer_ports.add(self.client_address[1])
                requests.append(self.path)
                self._send_json(200, {"ok": True, "stream_id": "a" * 32,
                                      "stream_error": None, "busy": not self.server.ended,
                                      "producer_done": self.server.ended,
                                      "first_play_ms": 321 if self.server.ended else None,
                                      "received_bytes": self.server.received_bytes,
                                      "played_bytes": self.server.received_bytes,
                                      "received_chunks": self.server.received_chunks,
                                      "underrun_count": 0, "queue_depth": 0,
                                      "pending_bytes": 0, "buffered_bytes": 0}, close=False)

            def _send_json(self, status, payload, *, close):
                body = json.dumps(payload, separators=(",", ":")).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close" if close else "keep-alive")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args):
                pass

        self.server = _ResponseServer(("127.0.0.1", 0), Handler)
        self.server.start_status = 409
        self.server.playback = False
        self.server.max_chunk_bytes = 8192
        self.server.persistent_http = False
        self.server.peer_ports = set()
        self.server.mulaw = False
        self.server.received_wire_bytes = 0
        self.server.received_bytes = 0
        self.server.received_chunks = 0
        self.server.ended = False
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.connection = {"ip": "127.0.0.1", "token": "local-test-token",
                           "connection_generation": 3}

    def _local_connection_factory(self):
        original = http.client.HTTPConnection
        port = self.server.server_address[1]

        class LocalHTTPConnection(original):
            def __init__(self, host, _port=80, timeout=None, **kwargs):
                super().__init__(host, port, timeout=timeout, **kwargs)

        return LocalHTTPConnection

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def test_busy_json_survives_real_http_connection_close(self):
        with patch("device_voice.http.client.HTTPConnection", self._local_connection_factory()):
            status, raw, active = DeviceVoice._stream_http(
                self.connection, None, "POST", "/voice/stream/start", timeout=1.0)
            plain_status, plain_raw = DeviceVoice._http(
                self.connection, "POST", "/voice/stream/start", timeout=1.0)

        self.assertEqual(status, 409)
        self.assertEqual(json.loads(raw), {"ok": False, "error": "busy"})
        self.assertIsNone(active)
        self.assertTrue(DeviceVoice._is_stream_start_busy(status, raw))
        self.assertEqual(plain_status, 409)
        self.assertEqual(json.loads(plain_raw), {"ok": False, "error": "busy"})

    def test_stream_response_does_not_keep_async_device_socket_for_reuse(self):
        self.server.playback = True
        with patch("device_voice.http.client.HTTPConnection", self._local_connection_factory()):
            status, raw, active = DeviceVoice._stream_http(
                self.connection, None, "POST", "/voice/stream/start", timeout=1.0)
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(raw)['ok'])
        self.assertIsNone(active)

    def test_unknown_start_failure_is_not_retried_over_real_http(self):
        self.server.start_status = 503
        voice = DeviceVoice.__new__(DeviceVoice)
        voice._lock = threading.RLock()
        voice._generation = 7
        voice._closed = threading.Event()
        voice._state = {"phase": "synthesizing", "busy": True, "metrics": _empty_metrics()}
        voice.tts = _OneChunkTTS()
        voice._connection = lambda _expected=None: self.connection
        voice._cancel_stream = lambda _connection: None

        with patch("device_voice.http.client.HTTPConnection", self._local_connection_factory()):
            with self.assertRaisesRegex(VoiceError, "could not start"):
                voice._stream_play("local test", threading.Event(), 7, 3)

        self.assertEqual(self.requests, ["/voice/stream/start"])
        metrics = voice._playback_metrics(7)
        self.assertEqual(metrics["stream_start_last_http_status"], 503)
        self.assertEqual(metrics["stream_start_error"], "http_error")

    def test_16k_pcm_stream_uses_device_sized_chunks_and_reports_device_metrics(self):
        pcm = b"\x01\x00" * (215040 // 2)
        self.server.playback = True
        voice = DeviceVoice.__new__(DeviceVoice)
        voice._lock = threading.RLock()
        voice._generation = 7
        voice._closed = threading.Event()
        voice._state = {"phase": "synthesizing", "busy": True, "metrics": _empty_metrics()}
        voice.tts = _OneChunkTTS(pcm)
        voice._connection = lambda _expected=None: self.connection
        voice._cancel_stream = lambda _connection: None

        with patch("device_voice.http.client.HTTPConnection", self._local_connection_factory()):
            voice._stream_play("local test", threading.Event(), 7, 3)

        chunks = self.server.received_chunks
        self.assertEqual(self.server.received_bytes, len(pcm))
        self.assertEqual(chunks, (len(pcm) + 8191) // 8192)
        self.assertEqual(voice._playback_metrics(7)["played_audio_bytes"], len(pcm))
        self.assertEqual(voice._playback_metrics(7)["device_underrun_count"], 0)
        self.assertEqual(voice._playback_metrics(7)["device_stream_chunk_bytes"],8192)
        self.assertEqual(voice._playback_metrics(7)["device_first_play_ms"],321)
        self.assertLessEqual(chunks, (len(pcm) + 8191) // 8192)

    def _play_batched_provider_pcm(self,expected_chunks=14,expected_chunk_limit=16384):
        self.server.playback=True;self.server.max_chunk_bytes=16384
        pcm=b'\x01\x00'*(215040//2)
        voice=DeviceVoice.__new__(DeviceVoice);voice._lock=threading.RLock()
        voice._generation=7;voice._closed=threading.Event()
        voice._state={'phase':'synthesizing','busy':True,'metrics':_empty_metrics()}
        test=self
        class SmallProviderFrames:
            def iter_pcm_chunks(self,_text,**kwargs):
                test.assertEqual(kwargs['chunk_bytes'],8192)
                for offset in range(0,len(pcm),8192):yield pcm[offset:offset+8192]
        voice.tts=SmallProviderFrames();voice._connection=lambda *args,**kwargs:self.connection
        voice._cancel_stream=lambda connection:None
        with patch('device_voice.http.client.HTTPConnection',self._local_connection_factory()):
            voice._stream_play('test',threading.Event(),7,3)
        self.assertEqual(self.server.received_bytes,len(pcm))
        self.assertEqual(self.server.received_chunks,expected_chunks)
        self.assertEqual(voice._playback_metrics(7)['played_audio_bytes'],len(pcm))
        self.assertEqual(voice._playback_metrics(7)['device_stream_chunk_bytes'],expected_chunk_limit)
        return voice

    def test_new_firmware_16k_chunks_reduce_requests_without_losing_pcm(self):
        self._play_batched_provider_pcm()

    def test_upgraded_firmware_reuses_one_socket_after_delayed_async_cleanup(self):
        import time
        self.server.persistent_http=True
        handler=self.server.RequestHandlerClass;original=handler.do_POST
        def delayed_cleanup(request):
            original(request)
            if request.path.startswith('/voice/stream/chunk?'):time.sleep(.05)
        handler.do_POST=delayed_cleanup
        self._play_batched_provider_pcm()
        self.assertEqual(len(self.server.peer_ports),2)  # negotiation + one audio connection

    def test_close_header_still_prevents_reuse_after_capability_negotiation(self):
        connection=dict(self.connection,stream_keep_alive=True)
        with patch('device_voice.http.client.HTTPConnection',self._local_connection_factory()):
            code,raw,active=DeviceVoice._stream_http(connection,None,'POST','/voice/stream/start',timeout=1)
        self.assertEqual(code,409)
        self.assertIsNone(active)

    def test_negotiated_mulaw_halves_wire_bytes_but_preserves_pcm_receipts(self):
        self.server.mulaw=True;self.server.persistent_http=True
        voice=self._play_batched_provider_pcm(expected_chunks=7,expected_chunk_limit=32768)
        self.assertEqual(self.server.received_bytes,215040)
        self.assertEqual(self.server.received_wire_bytes,107520)
        self.assertEqual(voice._playback_metrics(7)['sent_wire_audio_bytes'],107520)
        self.assertEqual(voice._playback_metrics(7)['audio_encoding'],'mulaw')

    def test_missing_optional_codec_keeps_pcm_compatibility(self):
        self.server.mulaw=True
        with patch('audio_transport._audioop',None):
            voice=self._play_batched_provider_pcm()
        self.assertEqual(self.server.received_wire_bytes,215040)
        self.assertEqual(voice._playback_metrics(7)['audio_encoding'],'pcm_s16le')

    def test_compressed_chunk_with_lost_ack_is_confirmed_in_pcm_units_without_replay(self):
        self.server.mulaw=True;self.server.persistent_http=True
        handler=self.server.RequestHandlerClass;original=handler.do_POST
        def lose_first_ack(request):
            if request.path.startswith('/voice/stream/chunk?') and self.server.received_chunks==0:
                self.assertEqual(request.headers.get('X-Audio-Format'),'mulaw')
                body=request.rfile.read(int(request.headers['Content-Length']))
                self.server.received_bytes+=len(body)*2
                self.server.received_wire_bytes+=len(body)
                self.server.received_chunks+=1;request.close_connection=True;return
            original(request)
        handler.do_POST=lose_first_ack
        voice=self._play_batched_provider_pcm(expected_chunks=7,expected_chunk_limit=32768)
        self.assertEqual(self.server.received_wire_bytes,107520)
        self.assertEqual(voice._playback_metrics(7)['chunk_ack_reconciled_count'],1)


if __name__ == "__main__":
    unittest.main()
