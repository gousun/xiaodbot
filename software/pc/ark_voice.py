"""Ark Agent Plan speech: live PCM upload and bounded PCM streaming synthesis.

Credentials and provider bodies are never included in errors. Each ASR stream
belongs to one capture; its final result is released only by finish(), called
after DeviceVoice has validated matching device EOS/status.
"""
from __future__ import annotations

import base64
import gzip
import json
import queue
import struct
import threading
import time
import urllib.error
import urllib.request
import uuid
import zlib

from mimo_api import MiMoError

ASR_URL = 'wss://openspeech.bytedance.com/api/v3/plan/sauc/bigmodel_async'
TTS_URL = 'https://openspeech.bytedance.com/api/v3/plan/tts/unidirectional'
ASR_RESOURCE = 'volc.seedasr.sauc.duration'
TTS_RESOURCE = 'seed-tts-2.0'
MAX_INPUT = 640_000
MAX_MESSAGE = 1_048_576


class ArkVoiceError(MiMoError):
    pass


def _frame(kind, payload, flags=0):
    data = gzip.compress(payload)
    return bytes((0x11, kind << 4 | flags, 0x11 if kind == 1 else 0x01, 0)) + struct.pack('>I', len(data)) + data


def _decode(raw):
    if not isinstance(raw, bytes) or not 8 <= len(raw) <= MAX_MESSAGE:
        raise ArkVoiceError('ASR protocol invalid')
    at = (raw[0] & 15) * 4
    kind, flags, codec, compression = raw[1] >> 4, raw[1] & 15, raw[2] >> 4, raw[2] & 15
    if raw[0] >> 4 != 1 or at < 4 or at > len(raw) - 4:
        raise ArkVoiceError('ASR header invalid')
    if kind == 15:
        code = struct.unpack_from('>I', raw, at)[0]
        raise ArkVoiceError(f'ASR service error code={code}')
    if kind != 9 or codec != 1 or flags not in (0, 1, 2, 3):
        raise ArkVoiceError('ASR message type invalid')
    if flags & 1: at += 4
    if at + 4 > len(raw): raise ArkVoiceError('ASR payload invalid')
    size = struct.unpack_from('>I', raw, at)[0]
    data = raw[at + 4:]
    if size != len(data): raise ArkVoiceError('ASR payload length invalid')
    if compression == 1:
        dec = zlib.decompressobj(16 + zlib.MAX_WBITS)
        data = dec.decompress(data, MAX_MESSAGE + 1)
        if len(data) > MAX_MESSAGE or not dec.eof or dec.unused_data:
            raise ArkVoiceError('ASR compressed payload invalid')
    elif compression != 0:
        raise ArkVoiceError('ASR compression invalid')
    item = json.loads(data)
    if not isinstance(item, dict): raise ArkVoiceError('ASR response invalid')
    code = item.get('code', 0)
    if code not in (0, 1000, 20000000):
        raise ArkVoiceError(f'ASR service error code={code if isinstance(code, int) else -1}')
    result = item.get('result') or {}
    text = result.get('text', '') if isinstance(result, dict) else ''
    if not isinstance(text, str) or len(text) > 4000: raise ArkVoiceError('ASR text size invalid')
    return text, bool(flags & 2)


class ArkAsrStream:
    def __init__(self, api_key, cancel_event=None, connector=None):
        self._key = api_key
        self._cancel = cancel_event or threading.Event()
        self._abort = threading.Event()
        self._done = threading.Event()
        self._queue = queue.Queue(maxsize=100)
        self._finish_requested = False
        self._thread = None
        self._connector = connector
        self._error = None
        self._text = ''
        self._total = 0
        self._started = time.monotonic()
        self._final = False
        self._ws = None
        self.metrics = {'asr_input_streaming': True, 'asr_upload_bytes': 0,
                        'asr_first_partial_ms': None, 'asr_stream_ms': None}

    def feed(self, pcm):
        if self._finish_requested or self._done.is_set() or self._abort.is_set() or self._cancel.is_set():
            raise ArkVoiceError('ASR stream closed or cancelled')
        if not isinstance(pcm, bytes) or not pcm or len(pcm) > 8192:
            raise ArkVoiceError('ASR input chunk invalid')
        if self._total + len(pcm) > MAX_INPUT: raise ArkVoiceError('ASR input limit exceeded')
        self._total += len(pcm)
        try: self._queue.put_nowait(pcm)
        except queue.Full: raise ArkVoiceError('ASR upload backpressure') from None
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name='ark-asr-capture', daemon=True)
            self._thread.start()

    def finish(self, timeout=10):
        if not self._total or self._total % 2: raise ArkVoiceError('ASR input length invalid')
        self._finish_requested = True
        deadline = time.monotonic() + min(15, max(.1, timeout))
        try:
            while not self._done.wait(.05):
                if self._cancel.is_set(): raise ArkVoiceError('speech task cancelled')
                if time.monotonic() >= deadline: raise ArkVoiceError('ASR final timed out')
            if self._cancel.is_set() or self._abort.is_set(): raise ArkVoiceError('speech task cancelled')
            if self._error: raise self._error
            if not self._final: raise ArkVoiceError('ASR final response missing')
            return self._text
        finally:
            self.close()

    def close(self):
        self._abort.set()
        if self._ws is not None:
            try: self._ws.close()
            except Exception: pass
        if self._thread and self._thread is not threading.current_thread(): self._thread.join(timeout=3.5)
        self._key = ''
        self._text = ''
        while True:
            try: self._queue.get_nowait()
            except queue.Empty: break

    def _run(self):
        try:
            if self._connector is None:
                from websockets.sync.client import connect
            else: connect = self._connector
            headers = {'X-Api-Key': self._key, 'X-Api-Resource-Id': ASR_RESOURCE,
                       'X-Api-Request-Id': str(uuid.uuid4()), 'X-Api-Connect-Id': str(uuid.uuid4())}
            with connect(ASR_URL, additional_headers=headers, proxy=None, open_timeout=3,
                         close_timeout=.3, max_size=MAX_MESSAGE, max_queue=8) as ws:
                self._ws = ws
                if self._abort.is_set() or self._cancel.is_set(): raise ArkVoiceError('speech task cancelled')
                self._key = ''
                config = {'user': {'uid': 'spheribot'}, 'audio': {'format': 'pcm', 'codec': 'raw',
                          'rate': 16000, 'bits': 16, 'channel': 1},
                          'request': {'model_name': 'bigmodel', 'enable_itn': True, 'enable_punc': True}}
                ws.send(_frame(1, json.dumps(config).encode()))
                pending = bytearray()
                sent_final = False
                while not self._abort.is_set() and not self._cancel.is_set():
                    if time.monotonic() - self._started > 45: raise ArkVoiceError('ASR stream timed out')
                    try: pending.extend(self._queue.get_nowait())
                    except queue.Empty: pass
                    while len(pending) >= 6400:
                        ws.send(_frame(2, bytes(pending[:6400])))
                        del pending[:6400]
                        self.metrics['asr_upload_bytes'] += 6400
                    if self._finish_requested and self._queue.empty() and not sent_final:
                        ws.send(_frame(2, bytes(pending), flags=2))
                        self.metrics['asr_upload_bytes'] += len(pending)
                        pending.clear()
                        sent_final = True
                    try: raw = ws.recv(timeout=.02)
                    except TimeoutError: continue
                    text, final = _decode(raw)
                    if text:
                        self._text = text
                        if self.metrics['asr_first_partial_ms'] is None:
                            self.metrics['asr_first_partial_ms'] = round((time.monotonic()-self._started)*1000, 2)
                    if final:
                        if not sent_final: raise ArkVoiceError('ASR unexpected early final')
                        self._final = True
                        break
                if self._cancel.is_set() or self._abort.is_set(): raise ArkVoiceError('speech task cancelled')
        except ArkVoiceError as exc: self._error = exc
        except Exception as exc:
            # Exception strings can carry response/header data. Only type is public.
            self._error = ArkVoiceError(f'ASR transport failed: {type(exc).__name__}')
        finally:
            self._ws = None
            self.metrics['asr_stream_ms'] = round((time.monotonic()-self._started)*1000, 2)
            self._key = ''
            self._done.set()


class ArkAsr:
    def __init__(self, api_key): self._key = api_key

    def start_stream(self, *, cancel_event=None):
        return ArkAsrStream(self._key, cancel_event)

    def stream_transcribe(self, pcm, *, sample_rate=16000, cancel_event=None, on_delta=None):
        if sample_rate != 16000: raise ArkVoiceError('ASR requires 16kHz PCM')
        stream = self.start_stream(cancel_event=cancel_event)
        try:
            for offset in range(0, len(pcm), 6400): stream.feed(pcm[offset:offset+6400])
            text = stream.finish()
            if on_delta: on_delta(text)
            return text
        finally: stream.close()


class ArkTTS:
    def __init__(self, api_key, speaker='zh_female_vv_uranus_bigtts'):
        self._key, self.speaker = api_key, speaker
        self._network_slot = threading.BoundedSemaphore(1)

    def iter_pcm_chunks(self, text, *, cancel_event=None, max_output_bytes=1_280_000,
                        chunk_bytes=8192, mode='speech'):
        """Drain provider promptly while device ACK/backpressure paces playback.

        Network parser still enforces the full per-segment byte limit. At most
        256 fragments (and at most that byte limit) are retained; cancellation
        interrupts queue waits. One network reader per adapter, no retry.
        """
        if cancel_event is not None and cancel_event.is_set(): raise ArkVoiceError('speech task cancelled')
        if not self._network_slot.acquire(blocking=False): raise ArkVoiceError('TTS reader busy')
        abort = threading.Event()
        messages = queue.Queue(maxsize=256)
        terminal = object()
        class CombinedCancel:
            def is_set(_self):
                return abort.is_set() or cancel_event is not None and cancel_event.is_set()
        combined = CombinedCancel()
        errors = []
        def put(value):
            while not combined.is_set():
                try: messages.put(value, timeout=.05); return
                except queue.Full: pass
        def receive():
            source = None
            try:
                source = self._iter_pcm_network(text, cancel_event=combined,
                    max_output_bytes=max_output_bytes, chunk_bytes=chunk_bytes, mode=mode)
                for value in source:
                    if combined.is_set(): break
                    put(value)
            except ArkVoiceError as exc: errors.append(exc)
            except Exception as exc: errors.append(ArkVoiceError(f'TTS reader failed: {type(exc).__name__}'))
            finally:
                if source is not None:
                    try: source.close()
                    except Exception: pass
                self._network_slot.release()
                put(terminal)
        reader = threading.Thread(target=receive, name='ark-tts-receiver', daemon=True)
        try:
            reader.start()
        except Exception:
            self._network_slot.release()
            raise
        try:
            deadline = time.monotonic()+120
            while True:
                if combined.is_set(): raise ArkVoiceError('speech task cancelled')
                if time.monotonic()>=deadline: raise ArkVoiceError('TTS stream timed out')
                try: value = messages.get(timeout=.05)
                except queue.Empty: continue
                if value is terminal:
                    if errors: raise errors[0]
                    return
                yield value
        finally:
            abort.set()
            reader.join(timeout=1.0)

    def _iter_pcm_network(self, text, *, cancel_event=None, max_output_bytes=1_280_000,
                          chunk_bytes=8192, mode='speech'):
        if not isinstance(text, str) or not text.strip() or len(text) > 1200:
            raise ArkVoiceError('TTS text size invalid')
        if mode != 'speech': raise ArkVoiceError('Ark TTS supports speech mode only')
        if not isinstance(chunk_bytes, int) or isinstance(chunk_bytes, bool) or not 2 <= chunk_bytes <= 8192:
            raise ArkVoiceError('TTS chunk size invalid')
        chunk_bytes -= chunk_bytes % 2
        max_output_bytes = min(1_280_000, max_output_bytes)
        started = time.monotonic()
        def check():
            if cancel_event is not None and cancel_event.is_set(): raise ArkVoiceError('speech task cancelled')
            if time.monotonic()-started > 120: raise ArkVoiceError('TTS stream timed out')
        check()
        request = urllib.request.Request(TTS_URL,
            data=json.dumps({'req_params': {'text': text, 'speaker': self.speaker,
                'audio_params': {'format': 'pcm', 'sample_rate': 16000}}}).encode(),
            headers={'X-Api-Key': self._key, 'X-Api-Resource-Id': TTS_RESOURCE,
                     'Content-Type': 'application/json'}, method='POST')
        total = wire = 0
        carry = b''
        complete = False
        try:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(request, timeout=8) as response:
                if response.status != 200: raise ArkVoiceError('TTS HTTP status invalid')
                sock = getattr(getattr(getattr(response, 'fp', None), 'raw', None), '_sock', None)
                if sock is not None: sock.settimeout(5)
                while True:
                    check()
                    line = response.readline(MAX_MESSAGE+1)
                    check()
                    if not line: break
                    wire += len(line)
                    if len(line) > MAX_MESSAGE or wire > 4_000_000: raise ArkVoiceError('TTS response limit exceeded')
                    line = line.strip()
                    if line.startswith(b'data:'): line = line[5:].strip()
                    if not line or line.startswith(b':') or line.startswith(b'event:'): continue
                    item = json.loads(line)
                    if not isinstance(item, dict): raise ArkVoiceError('TTS response invalid')
                    code = item.get('code')
                    if code == 20000000:
                        complete = True
                        break
                    if code != 0: raise ArkVoiceError(f'TTS service error code={code if isinstance(code, int) else -1}')
                    if item.get('data'):
                        pcm = carry + base64.b64decode(item['data'], validate=True)
                        carry = pcm[-1:] if len(pcm) % 2 else b''
                        if carry: pcm = pcm[:-1]
                        total += len(pcm)
                        if total > max_output_bytes: raise ArkVoiceError('TTS PCM limit exceeded')
                        # Emit each provider frame promptly; don't wait for an 8192-byte batch.
                        for offset in range(0, len(pcm), chunk_bytes):
                            check()
                            yield pcm[offset:offset+chunk_bytes]
                if not complete or not total or carry: raise ArkVoiceError('TTS incomplete audio')
        except ArkVoiceError: raise
        except urllib.error.HTTPError as exc: raise ArkVoiceError(f'TTS HTTP error status={exc.code}') from None
        except Exception as exc: raise ArkVoiceError(f'TTS transport failed: {type(exc).__name__}') from None
