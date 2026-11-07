import base64
import gzip
import io
import json
import queue
import struct
import threading
import time
import unittest
from unittest.mock import Mock, patch

from ark_voice import ArkAsrStream, ArkTTS, ArkVoiceError, _decode, _frame
from device_voice import DeviceVoice, VoiceError


def response(text='', final=False):
    body = gzip.compress(json.dumps({'result': {'text': text}}).encode())
    return bytes((0x11, 0x93 if final else 0x91, 0x11, 0)) + struct.pack('>iI', -2 if final else 1, len(body)) + body


class Socket:
    def __init__(self, final=True):
        self.messages = queue.Queue()
        self.sent = []
        self.audio_sent = threading.Event()
        self.final = final
        self.closed = False

    def __enter__(self): return self
    def __exit__(self, *_): self.close()
    def close(self): self.closed = True
    def send(self, data):
        self.sent.append(data)
        if data[1] >> 4 == 1: self.messages.put(response())
        else:
            self.audio_sent.set()
            if data[1] & 2:
                if self.final: self.messages.put(response('固定测试', True))
            else: self.messages.put(response('固定'))
    def recv(self, timeout):
        try: return self.messages.get(timeout=timeout)
        except queue.Empty: raise TimeoutError from None


class ProtocolTests(unittest.TestCase):
    def test_decode_partial_final(self):
        self.assertEqual(_decode(response('测试')), ('测试', False))
        self.assertEqual(_decode(response('测试', True)), ('测试', True))

    def test_invalid_sizes_and_headers(self):
        for raw in (b'', b'\x11'*8, response()[:-1], b'\x21'+response()[1:]):
            with self.subTest(raw_size=len(raw)), self.assertRaises(Exception): _decode(raw)

    def test_bounded_decompression(self):
        data=gzip.compress(b'x'*1_100_000)
        raw=bytes((0x11,0x90,0x11,0))+struct.pack('>I',len(data))+data
        with self.assertRaises(ArkVoiceError): _decode(raw)

    def test_numeric_error_hides_body(self):
        raw=bytes((0x11,0xf0,0x10,0))+struct.pack('>II',45000010,6)+b'secret'
        with self.assertRaisesRegex(ArkVoiceError, '^ASR service error code=45000010$'): _decode(raw)

    def test_upload_happens_before_finish_and_no_key_in_url(self):
        ws=Socket(); connect=Mock(return_value=ws)
        stream=ArkAsrStream('fake-key', connector=connect)
        try:
            stream.feed(bytes(6400))
            self.assertTrue(ws.audio_sent.wait(1))
            self.assertFalse(stream._finish_requested)
            self.assertEqual(stream.finish(), '固定测试')
            self.assertEqual(stream.metrics['asr_upload_bytes'], 6400)
            self.assertTrue(stream._done.is_set())
            self.assertTrue(ws.closed)
            self.assertIsNone(connect.call_args.kwargs['proxy'])
            self.assertNotIn('fake-key', connect.call_args.args[0])
            self.assertEqual(ws.sent[-1][1]&15,2)
        finally: stream.close()

    def test_split_odd_network_chunks_keep_pcm_order(self):
        ws=Socket(); stream=ArkAsrStream('fake',connector=Mock(return_value=ws))
        pcm=b'\x01\x00'*6401
        try:
            for at in range(0,len(pcm),301): stream.feed(pcm[at:at+301])
            stream.finish()
            reconstructed=b''.join(gzip.decompress(m[8:]) for m in ws.sent if m[1]>>4==2)
            self.assertEqual(reconstructed,pcm)
        finally: stream.close()

    def test_missing_final_fails_and_stops_worker(self):
        ws=Socket(final=False); stream=ArkAsrStream('fake',connector=Mock(return_value=ws))
        stream.feed(bytes(6400))
        with self.assertRaisesRegex(ArkVoiceError,'final timed out'): stream.finish(timeout=.1)
        self.assertTrue(ws.closed)
        self.assertFalse(stream._thread.is_alive())

    def test_cancel_discards_partial(self):
        cancel=threading.Event(); ws=Socket(); stream=ArkAsrStream('fake',cancel,Mock(return_value=ws))
        stream.feed(bytes(6400)); self.assertTrue(ws.audio_sent.wait(1)); cancel.set()
        with self.assertRaisesRegex(ArkVoiceError,'cancelled'): stream.finish()
        self.assertEqual(stream._text,'')

    def test_input_guard_and_lazy_connection(self):
        connect=Mock(); stream=ArkAsrStream('fake',connector=connect)
        with self.assertRaises(ArkVoiceError): stream.feed(bytes(8193))
        stream.close(); connect.assert_not_called()

    def test_transport_exception_does_not_expose_credential(self):
        stream=ArkAsrStream('fake',connector=Mock(side_effect=ValueError('private credential')))
        stream.feed(bytes(6400))
        with self.assertRaisesRegex(ArkVoiceError,'^ASR transport failed: ValueError$'): stream.finish()


class Response(io.BytesIO):
    status=200


def tts_lines(chunks, complete=True):
    lines=[json.dumps({'code':0,'data':base64.b64encode(p).decode()}).encode()+b'\n' for p in chunks]
    if complete: lines.append(b'{"code":20000000}\n')
    return Response(b''.join(lines))


class TtsTests(unittest.TestCase):
    def run_tts(self, body, **kwargs):
        self.opener=Mock(); self.opener.open.return_value=body
        with patch('ark_voice.urllib.request.build_opener',return_value=self.opener):
            return list(ArkTTS('fake').iter_pcm_chunks('固定测试',**kwargs))

    def test_pcm_frames_emitted_without_waiting_for_batch(self):
        body=tts_lines([bytes(1000),bytes(2000)])
        opener=Mock(); opener.open.return_value=body
        with patch('ark_voice.urllib.request.build_opener',return_value=opener):
            iterator=ArkTTS('fake').iter_pcm_chunks('固定测试',chunk_bytes=8192)
            self.assertEqual(len(next(iterator)),1000)
            # The background receiver may already have drained/closed the
            # source; playback still receives the original first small frame.
            self.assertEqual([len(p) for p in iterator],[2000])

    def test_format_and_resource_are_explicit(self):
        self.run_tts(tts_lines([bytes(10)]))
        request=self.opener.open.call_args.args[0]
        self.assertEqual(request.get_header('X-api-resource-id'),'seed-tts-2.0')
        self.assertEqual(json.loads(request.data)['req_params']['audio_params'],{'format':'pcm','sample_rate':16000})

    def test_pcm_byte_split_rejoined(self):
        self.assertEqual(b''.join(self.run_tts(tts_lines([b'a',b'bcd']))),b'abcd')

    def test_missing_completion_fails(self):
        with self.assertRaisesRegex(ArkVoiceError,'incomplete'): self.run_tts(tts_lines([bytes(100)],False))

    def test_odd_pcm_fails(self):
        with self.assertRaisesRegex(ArkVoiceError,'incomplete'): self.run_tts(tts_lines([bytes(3)]))

    def test_pcm_size_limit(self):
        with self.assertRaisesRegex(ArkVoiceError,'limit'): self.run_tts(tts_lines([bytes(100)]),max_output_bytes=50)

    def test_cancelled_before_network(self):
        cancel=threading.Event();cancel.set()
        with patch('ark_voice.urllib.request.build_opener') as opener:
            with self.assertRaisesRegex(ArkVoiceError,'cancelled'):
                list(ArkTTS('fake').iter_pcm_chunks('测试',cancel_event=cancel))
            opener.assert_not_called()

    def test_service_errors_redacted(self):
        with self.assertRaisesRegex(ArkVoiceError,'^TTS service error code=45000010$'):
            self.run_tts(Response(b'{"code":45000010,"message":"private credential"}\n'))


class CaptureIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.voice=DeviceVoice.__new__(DeviceVoice)
        self.voice._generation=4
        self.voice._session=Mock();self.voice._session.is_current.return_value=True
        self.voice._connection=Mock(return_value={})
        self.stream=Mock()
        self.stream.metrics={}
        self.voice._update_metrics=Mock()
        self.voice.asr=Mock();self.voice.asr.start_stream.return_value=self.stream
        self.task={};self.cancel=threading.Event()

    def capture(self, result):
        def inner(*args, on_pcm):
            on_pcm(bytes(6400))
            self.stream.feed.assert_called_once()
            self.stream.finish.assert_not_called()
            if isinstance(result,Exception): raise result
            return result
        self.voice._capture_auto=inner
        return self.voice._capture_auto_transcribing(self.cancel,2,4,3,self.task)

    def test_validated_capture_keeps_stream_for_turn(self):
        self.assertEqual(self.capture(bytes(6400)),bytes(6400))
        self.assertIs(self.task['realtime_asr'],self.stream)
        self.stream.finish.assert_not_called()

    def test_no_speech_discards_stream(self):
        self.assertIsNone(self.capture(None))
        self.stream.close.assert_called_once();self.assertNotIn('realtime_asr',self.task)

    def test_incomplete_capture_never_finalizes_or_submits(self):
        with self.assertRaises(VoiceError): self.capture(VoiceError('IncompleteRead'))
        self.stream.close.assert_called_once();self.stream.finish.assert_not_called()
        self.assertNotIn('realtime_asr',self.task)

    def test_reconnected_capture_discarded(self):
        self.voice._connection.side_effect=VoiceError('device changed')
        with self.assertRaises(VoiceError): self.capture(bytes(6400))
        self.stream.close.assert_called_once();self.assertNotIn('realtime_asr',self.task)

    def test_stale_generation_discarded(self):
        self.voice._generation=5
        with self.assertRaises(VoiceError): self.capture(bytes(6400))
        self.stream.close.assert_called_once();self.assertNotIn('realtime_asr',self.task)

    def test_cancelled_capture_discarded(self):
        self.cancel.set()
        with self.assertRaises(VoiceError): self.capture(bytes(6400))
        self.stream.close.assert_called_once();self.assertNotIn('realtime_asr',self.task)


if __name__=='__main__': unittest.main()
