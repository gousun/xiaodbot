"""MiMo cloud adapters for ``api.xiaomimimo.com`` (S2.7).

Both models are invoked through the OpenAI-style ``POST /chat/completions``
endpoint with MiMo's audio message format (verified against the live API):

* ASR  ``mimo-v2.5-asr``
  ``messages=[{"role":"user","content":[{"type":"input_audio",
  "input_audio":{"data":<b64 wav>,"format":"wav"}}]}]``
  -> ``choices[0].message.content`` is the transcript ("" when silent).

* TTS  ``mimo-v2.5-tts`` (streaming)
  ``messages=[{"role":"assistant","content":<text>}], "audio":{"format":"pcm16",
  "voice":...}, "stream":true``
  -> SSE ``data:`` lines -> ``choices[0].delta.audio.data`` (base64 PCM16
  @24 kHz mono), resampled to the device contract 16 kHz mono s16le (S2.3).

Auth: ``Authorization: Bearer <key>`` (also accepts ``api-key``).
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import binascii
import socket
import threading
import time
import urllib.error
import urllib.request
import wave
from typing import AsyncIterator

from audio_util import StreamingResamplerS16LE

log = logging.getLogger("xiaozhi.mimo")

DEFAULT_BASE_URL = "https://api.xiaomimimo.com/v1"
TTS_API_RATE = 24000  # mimo-v2.5-tts pcm16 sample rate
MAX_PCM_BYTES = 1_280_000
MAX_TTS_SOURCE_BYTES = 2_000_000
MAX_TTS_EVENT_JSON_OVERHEAD = 128 * 1024
MAX_TTS_EVENT_BYTES = ((MAX_TTS_SOURCE_BYTES + 2) // 3) * 4 + MAX_TTS_EVENT_JSON_OVERHEAD
FIRST_SINGING_AUDIO_TIMEOUT_SECONDS = 20.0
TTS_STREAM_READ_TIMEOUT_SECONDS = 5.0
MAX_JSON_RESPONSE_BYTES = 1_000_000


class MiMoError(RuntimeError):
    """Raised when a MiMo API call fails."""


def _build_opener(network_mode: str) -> urllib.request.OpenerDirector:
    if network_mode not in ("direct", "system"):
        raise MiMoError("network_mode must be direct or system")
    if network_mode == "direct":
        return urllib.request.build_opener(urllib.request.ProxyHandler({}))
    # build_opener's default ProxyHandler reads the process proxy environment;
    # this stays local to the adapter and does not replace urllib's global opener.
    return urllib.request.build_opener()


def pcm_to_wav(pcm: bytes, rate: int = 16000, channels: int = 1) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm)
    return buf.getvalue()


def _post_json(base_url: str, api_key: str, payload: dict, timeout: float,
               cancel_event=None, network_mode: str = "direct") -> dict:
    req = urllib.request.Request(
        base_url.rstrip("/") + "/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
    )
    try:
        deadline = time.monotonic() + max(1.0, min(120.0, float(timeout)))
        opener = _build_opener(network_mode)
        with opener.open(req, timeout=min(15.0, max(1.0, float(timeout)))) as resp:
            raw_socket = getattr(getattr(getattr(resp, "fp", None), "raw", None), "_sock", None)
            if raw_socket is not None:
                raw_socket.settimeout(5.0)
            chunks = bytearray()
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    raise MiMoError("speech task cancelled")
                if time.monotonic() >= deadline:
                    raise MiMoError("MiMo request timed out")
                block = resp.read(min(65536, MAX_JSON_RESPONSE_BYTES + 1 - len(chunks)))
                if not block:
                    break
                chunks.extend(block)
                if len(chunks) > MAX_JSON_RESPONSE_BYTES:
                    raise MiMoError("MiMo response exceeded the size limit")
            raw = bytes(chunks)
    except urllib.error.HTTPError as exc:
        raise MiMoError(f"MiMo HTTP {exc.code}") from None
    except MiMoError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise MiMoError(f"MiMo request failed: {type(exc).__name__}") from None
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise MiMoError("MiMo returned an invalid JSON response") from None


class MiMoAsr:
    """Sync ASR callable (session runs it via ``asyncio.to_thread``)."""

    def __init__(
        self,
        base_url: str = DEFAULT_BASE_URL,
        api_key: str = "",
        model: str = "mimo-v2.5-asr",
        language: str = "zh",
        timeout: float = 60.0,
        network_mode: str = "direct",
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.language = language
        self.timeout = timeout
        self.opener = _build_opener(network_mode)

    def __call__(self, audio: bytes, sample_rate: int = 16000, cancel_event=None) -> str:
        return self.stream_transcribe(audio, sample_rate=sample_rate,
                                      cancel_event=cancel_event)

    def stream_transcribe(self, audio: bytes, sample_rate: int = 16000,
                          cancel_event=None, on_delta=None) -> str:
        if cancel_event is not None and cancel_event.is_set():
            raise MiMoError("speech task cancelled")
        if not isinstance(audio, (bytes, bytearray)) or len(audio) > MAX_PCM_BYTES or len(audio) % 2:
            raise MiMoError("ASR audio is invalid or exceeds the size limit")
        wav = pcm_to_wav(audio, rate=sample_rate)
        payload = {
            "model": self.model,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "input_audio",
                            "input_audio": {
                                "data": base64.b64encode(wav).decode("ascii"),
                                "format": "wav",
                            },
                        }
                    ],
                }
            ],
        }
        if self.language:
            payload["asr_options"] = {"language": self.language}
        payload["stream"] = True
        req = urllib.request.Request(
            self.base_url + "/chat/completions",
            data=json.dumps(payload).encode("utf-8"), method="POST",
            headers={"Content-Type": "application/json",
                     "Authorization": f"Bearer {self.api_key}",
                     "Accept": "text/event-stream"})
        deadline = time.monotonic() + min(120.0, max(1.0, float(self.timeout)))
        transcript = []
        char_count = 0
        stream_complete = False
        try:
            with self.opener.open(req, timeout=min(15.0, self.timeout)) as resp:
                raw_socket = getattr(getattr(getattr(resp, "fp", None), "raw", None), "_sock", None)
                while True:
                    if cancel_event is not None and cancel_event.is_set():
                        raise MiMoError("speech task cancelled")
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise MiMoError("ASR request timed out")
                    if raw_socket is not None:
                        raw_socket.settimeout(min(5.0, remaining))
                    line = resp.readline(64 * 1024 + 1)
                    if not line:
                        break
                    if len(line) > 64 * 1024:
                        raise MiMoError("ASR event exceeded the size limit")
                    if not line.startswith(b"data:"):
                        continue
                    data_str = line[5:].strip()
                    if data_str == b"[DONE]":
                        stream_complete = True
                        break
                    try:
                        obj = json.loads(data_str)
                    except (json.JSONDecodeError, UnicodeDecodeError):
                        continue
                    if isinstance(obj, dict) and obj.get("error"):
                        raise MiMoError("ASR stream reported an error")
                    choices = obj.get("choices") or []
                    if not choices:
                        continue
                    choice = choices[0]
                    finish_reason = choice.get("finish_reason")
                    if finish_reason is not None:
                        if finish_reason != "stop":
                            raise MiMoError("ASR stream ended before completion")
                        stream_complete = True
                    delta = (choice.get("delta") or {}).get("content")
                    if not isinstance(delta, str) or not delta:
                        if stream_complete:
                            break
                        continue
                    delta = delta[:max(0, 4000 - char_count)]
                    if not delta:
                        continue
                    transcript.append(delta)
                    char_count += len(delta)
                    if on_delta is not None:
                        on_delta("".join(transcript))
                    if stream_complete:
                        break
        except urllib.error.HTTPError as exc:
            raise MiMoError(f"ASR HTTP {exc.code}") from None
        except MiMoError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise MiMoError(f"ASR stream failed: {type(exc).__name__}") from None
        if cancel_event is not None and cancel_event.is_set():
            raise MiMoError("speech task cancelled")
        if not stream_complete:
            raise MiMoError("ASR stream ended before completion")
        return "".join(transcript)


class MiMoTTS:
    """Streaming TTS: async generator of 16 kHz mono s16le PCM chunks."""

    def __init__(
        self,
        base_url: str = DEFAULT_BASE_URL,
        api_key: str = "",
        model: str = "mimo-v2.5-tts",
        voice: str = "mimo_default",
        timeout: float = 45.0,
        network_mode: str = "direct",
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.voice = voice
        self.timeout = timeout
        self.timeout = min(120.0, max(1.0, float(timeout)))
        self.opener = _build_opener(network_mode)

    def __call__(self, text: str) -> AsyncIterator[bytes]:
        return self._stream(text)

    def iter_pcm_chunks(self, text: str, *, cancel_event=None,
                        max_output_bytes: int = MAX_PCM_BYTES,
                        chunk_bytes: int = 4096, mode: str = "speech"):
        """Yield bounded 16 kHz mono PCM as MiMo SSE audio arrives."""
        if not isinstance(text, str) or not text.strip() or len(text) > 1200:
            raise MiMoError("TTS text is empty or exceeds the size limit")
        if mode not in ("speech", "singing"):
            raise MiMoError("TTS mode must be speech or singing")
        # MiMo v2.5 selects singing from the assistant message prefix. Keep this
        # control token out of normal replies and add it only at the TTS boundary.
        if mode == "singing" and not text.lstrip().startswith("(唱歌)"):
            text = "(唱歌)" + text.strip()
        if len(text) > 1200:
            raise MiMoError("TTS text is empty or exceeds the size limit")
        if isinstance(chunk_bytes, bool) or not isinstance(chunk_bytes, int):
            raise MiMoError("invalid TTS chunk size")
        chunk_bytes = min(8192, max(2, chunk_bytes))
        chunk_bytes -= chunk_bytes % 2
        if cancel_event is not None and cancel_event.is_set():
            raise MiMoError("speech task cancelled")
        payload = {
            "model": self.model,
            "messages": [{"role": "assistant", "content": text}],
            "audio": {"format": "pcm16", "voice": self.voice},
            "stream": True,
        }
        req = urllib.request.Request(
            self.base_url + "/chat/completions",
            data=json.dumps(payload).encode("utf-8"),
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.api_key}",
                "Accept": "text/event-stream",
            },
        )
        source_bytes = 0
        output_bytes = 0
        pending_byte = b""
        stream_complete = False
        resampler = StreamingResamplerS16LE(TTS_API_RATE, 16000)
        deadline = time.monotonic() + self.timeout
        first_audio_seen = False
        first_audio_deadline = deadline
        first_audio_wait = (FIRST_SINGING_AUDIO_TIMEOUT_SECONDS if mode == "singing"
                            else TTS_STREAM_READ_TIMEOUT_SECONDS)
        event_limit = MAX_TTS_EVENT_BYTES if mode == "singing" else 64 * 1024
        cancel_watcher_stop = threading.Event()
        cancel_watcher = None

        def interrupt_read_on_cancel(sock):
            # This watcher is scoped to this request/socket. shutdown() wakes a
            # blocking readline without closing the response from another thread.
            while not cancel_watcher_stop.is_set():
                if cancel_event.wait(0.05):
                    try:
                        sock.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
                    # Windows 上 shutdown 这一步是空转：对"自己正在读的那个 socket"
                    # 调 shutdown 不会唤醒阻塞中的 recv（只有关闭对端才有效），
                    # 实测 shutdown 返回成功、读线程纹丝不动，取消要一直卡到读超时。
                    # close 才会让 recv 立刻抛 OSError 返回。Linux 下 shutdown 已够，
                    # close 只是多兜一层（socket.close 幂等，with 退出时还会再关一次）。
                    try:
                        sock.close()
                    except OSError:
                        pass
                    return

        try:
            with self.opener.open(req, timeout=min(15.0, self.timeout)) as resp:
                first_audio_deadline = min(deadline, time.monotonic() + first_audio_wait)
                raw_socket = getattr(getattr(getattr(resp, "fp", None), "raw", None), "_sock", None)
                if cancel_event is not None and raw_socket is not None:
                    cancel_watcher = threading.Thread(
                        target=interrupt_read_on_cancel, args=(raw_socket,),
                        name="mimo-tts-cancel-watch", daemon=True,
                    )
                    cancel_watcher.start()
                while True:
                    if cancel_event is not None and cancel_event.is_set():
                        raise MiMoError("speech task cancelled")
                    now = time.monotonic()
                    if now >= deadline:
                        raise MiMoError("TTS request timed out")
                    if not first_audio_seen and now >= first_audio_deadline:
                        raise MiMoError("TTS first audio timed out")
                    read_timeout = deadline - now
                    if first_audio_seen:
                        read_timeout = min(read_timeout, TTS_STREAM_READ_TIMEOUT_SECONDS)
                    else:
                        read_timeout = min(read_timeout, first_audio_deadline - now)
                    if raw_socket is not None:
                        raw_socket.settimeout(max(0.1, read_timeout))
                    try:
                        line = resp.readline(event_limit + 1)
                    except TimeoutError:
                        if cancel_event is not None and cancel_event.is_set():
                            raise MiMoError("speech task cancelled") from None
                        now = time.monotonic()
                        if now >= deadline:
                            raise MiMoError("TTS request timed out") from None
                        if not first_audio_seen and now >= first_audio_deadline:
                            raise MiMoError("TTS first audio timed out") from None
                        raise MiMoError("TTS stream read timed out") from None
                    if not line:
                        break
                    if len(line) > event_limit:
                        raise MiMoError("TTS event exceeded the size limit")
                    if not line.startswith(b"data:"):
                        continue
                    data_str = line[5:].strip()
                    if data_str == b"[DONE]":
                        stream_complete = True
                        break
                    try:
                        obj = json.loads(data_str)
                    except (json.JSONDecodeError, UnicodeDecodeError):
                        continue
                    if isinstance(obj, dict) and obj.get("error"):
                        raise MiMoError("TTS stream reported an error")
                    choices = obj.get("choices") or []
                    if not choices:
                        continue
                    choice = choices[0]
                    finish_reason = choice.get("finish_reason")
                    if finish_reason is not None:
                        if finish_reason != "stop":
                            raise MiMoError("TTS stream ended before completion")
                        stream_complete = True
                    audio = (choice.get("delta") or {}).get("audio") or {}
                    encoded = audio.get("data")
                    if not isinstance(encoded, str) or not encoded:
                        if stream_complete:
                            break
                        continue
                    try:
                        pcm24 = base64.b64decode(encoded, validate=True)
                    except (ValueError, binascii.Error):
                        raise MiMoError("TTS returned invalid audio data") from None
                    first_audio_seen = True
                    source_bytes += len(pcm24)
                    if source_bytes > MAX_TTS_SOURCE_BYTES:
                        raise MiMoError("TTS audio exceeded the size limit")
                    pcm24 = pending_byte + pcm24
                    usable = len(pcm24) - (len(pcm24) % 2)
                    converted = resampler.feed(pcm24[:usable])
                    pending_byte = pcm24[usable:]
                    for offset in range(0, len(converted), chunk_bytes):
                        if cancel_event is not None and cancel_event.is_set():
                            raise MiMoError("speech task cancelled")
                        part = converted[offset:offset + chunk_bytes]
                        output_bytes += len(part)
                        if output_bytes > min(MAX_PCM_BYTES, max_output_bytes):
                            raise MiMoError("TTS audio exceeded the device size limit")
                        if part:
                            yield part
                    if stream_complete:
                        break
        except urllib.error.HTTPError as exc:
            raise MiMoError(f"TTS HTTP {exc.code}") from None
        except MiMoError:
            raise
        except TimeoutError:
            if cancel_event is not None and cancel_event.is_set():
                raise MiMoError("speech task cancelled") from None
            if time.monotonic() >= deadline:
                raise MiMoError("TTS request timed out") from None
            if not first_audio_seen and time.monotonic() >= first_audio_deadline:
                raise MiMoError("TTS first audio timed out") from None
            raise MiMoError("TTS stream read timed out") from None
        except Exception as exc:  # noqa: BLE001
            if cancel_event is not None and cancel_event.is_set():
                raise MiMoError("speech task cancelled") from None
            raise MiMoError(f"TTS stream failed: {type(exc).__name__}") from None
        finally:
            cancel_watcher_stop.set()
            if cancel_watcher is not None:
                cancel_watcher.join(timeout=0.1)
        if cancel_event is not None and cancel_event.is_set():
            raise MiMoError("speech task cancelled")
        if not stream_complete:
            raise MiMoError("TTS stream ended before completion")
        tail = resampler.finish()
        for offset in range(0, len(tail), chunk_bytes):
            part = tail[offset:offset + chunk_bytes]
            output_bytes += len(part)
            if output_bytes > min(MAX_PCM_BYTES, max_output_bytes):
                raise MiMoError("TTS audio exceeded the device size limit")
            if part:
                yield part

    def synthesize_pcm(self, text: str, *, cancel_event=None,
                       max_output_bytes: int = MAX_PCM_BYTES) -> bytes:
        """Compatibility helper collecting the bounded streaming iterator."""
        return b"".join(self.iter_pcm_chunks(text, cancel_event=cancel_event,
                                             max_output_bytes=max_output_bytes))

    async def _stream(self, text: str) -> AsyncIterator[bytes]:
        cancel_event = threading.Event()
        iterator = self.iter_pcm_chunks(text, cancel_event=cancel_event)
        next_task = None
        try:
            while True:
                next_task = asyncio.create_task(asyncio.to_thread(_next_sync, iterator))
                available, chunk = await asyncio.shield(next_task)
                next_task = None
                if not available:
                    break
                yield chunk
        except asyncio.CancelledError:
            cancel_event.set()
            if next_task is not None:
                try:
                    await asyncio.shield(next_task)
                except Exception:
                    pass
                next_task = None
            raise
        finally:
            cancel_event.set()
            if next_task is not None:
                try:
                    await asyncio.shield(next_task)
                except Exception:
                    pass
            await asyncio.to_thread(iterator.close)


def _next_sync(iterator):
    try:
        return True, next(iterator)
    except StopIteration:
        return False, None


def build_mimo_asr(cfg: dict) -> MiMoAsr:
    return MiMoAsr(
        base_url=cfg.get("base_url") or DEFAULT_BASE_URL,
        api_key=cfg.get("api_key") or "",
        model=cfg.get("model") or "mimo-v2.5-asr",
        language=cfg.get("language", "zh"),
        timeout=float(cfg.get("timeout") or 60),
        network_mode=cfg.get("network_mode") or "direct",
    )


def build_mimo_tts(cfg: dict) -> MiMoTTS:
    return MiMoTTS(
        base_url=cfg.get("base_url") or DEFAULT_BASE_URL,
        api_key=cfg.get("api_key") or "",
        model=cfg.get("model") or "mimo-v2.5-tts",
        voice=cfg.get("voice") or "mimo_default",
        timeout=float(cfg.get("timeout") or 60),
        network_mode=cfg.get("network_mode") or "direct",
    )
