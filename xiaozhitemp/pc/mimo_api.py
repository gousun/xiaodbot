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
import queue
import threading
import urllib.error
import urllib.request
import wave
from typing import AsyncIterator, Optional

from audio_util import resample_s16le

log = logging.getLogger("xiaozhi.mimo")

DEFAULT_BASE_URL = "https://api.xiaomimimo.com/v1"
TTS_API_RATE = 24000  # mimo-v2.5-tts pcm16 sample rate


class MiMoError(RuntimeError):
    """Raised when a MiMo API call fails."""


def pcm_to_wav(pcm: bytes, rate: int = 16000, channels: int = 1) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm)
    return buf.getvalue()


def _post_json(base_url: str, api_key: str, payload: dict, timeout: float) -> dict:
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
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            pass
        raise MiMoError(f"MiMo HTTP {exc.code}: {detail or exc.reason}") from exc
    except Exception as exc:  # noqa: BLE001
        raise MiMoError(f"MiMo request failed: {exc}") from exc
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise MiMoError(f"MiMo returned non-JSON body: {raw[:200]!r}") from exc


class MiMoAsr:
    """Sync ASR callable (session runs it via ``asyncio.to_thread``)."""

    def __init__(
        self,
        base_url: str = DEFAULT_BASE_URL,
        api_key: str = "",
        model: str = "mimo-v2.5-asr",
        language: str = "zh",
        timeout: float = 60.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.language = language
        self.timeout = timeout

    def __call__(self, audio: bytes, sample_rate: int = 16000) -> str:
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
            # 默认中文：API 接受该字段；文本提示会被 400 拒绝（ASR 不收 text part）
            payload["language"] = self.language
        data = _post_json(self.base_url, self.api_key, payload, self.timeout)
        choices = data.get("choices") or []
        if not choices:
            raise MiMoError(f"ASR returned no choices: {str(data)[:200]}")
        content = (choices[0].get("message") or {}).get("content") or ""
        return content if isinstance(content, str) else str(content)


class MiMoTTS:
    """Streaming TTS: async generator of 16 kHz mono s16le PCM chunks."""

    def __init__(
        self,
        base_url: str = DEFAULT_BASE_URL,
        api_key: str = "",
        model: str = "mimo-v2.5-tts",
        voice: str = "mimo_default",
        timeout: float = 60.0,
        chunk_queue: int = 32,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.voice = voice
        self.timeout = timeout
        self._chunk_queue = chunk_queue

    def __call__(self, text: str) -> AsyncIterator[bytes]:
        return self._stream(text)

    # ------------------------------------------------------------------ reader
    def _reader(self, text: str, out: "queue.Queue") -> None:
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
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                for raw in resp:
                    line = raw.decode("utf-8", errors="replace").strip()
                    if not line.startswith("data:"):
                        continue
                    data_str = line[5:].strip()
                    if data_str == "[DONE]":
                        break
                    try:
                        obj = json.loads(data_str)
                    except json.JSONDecodeError:
                        continue
                    choices = obj.get("choices") or []
                    if not choices:
                        continue
                    audio = (choices[0].get("delta") or {}).get("audio") or {}
                    b64 = audio.get("data")
                    if not b64:
                        continue
                    pcm24 = base64.b64decode(b64)
                    pcm16 = resample_s16le(pcm24, TTS_API_RATE, 1, 16000, 1)
                    out.put(pcm16)
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", errors="replace")
            except Exception:  # noqa: BLE001
                pass
            out.put(MiMoError(f"TTS HTTP {exc.code}: {detail or exc.reason}"))
            return
        except Exception as exc:  # noqa: BLE001
            out.put(MiMoError(f"TTS stream failed: {exc}"))
            return
        out.put(None)  # sentinel: stream complete

    async def _stream(self, text: str) -> AsyncIterator[bytes]:
        out: "queue.Queue" = queue.Queue(maxsize=self._chunk_queue)
        thread = threading.Thread(
            target=self._reader, args=(text, out), daemon=True, name="mimo-tts"
        )
        thread.start()
        loop = asyncio.get_running_loop()
        while True:
            item = await loop.run_in_executor(None, out.get)
            if item is None:
                break
            if isinstance(item, Exception):
                raise item
            if item:
                yield item


def build_mimo_asr(cfg: dict) -> MiMoAsr:
    return MiMoAsr(
        base_url=cfg.get("base_url") or DEFAULT_BASE_URL,
        api_key=cfg.get("api_key") or "",
        model=cfg.get("model") or "mimo-v2.5-asr",
        language=cfg.get("language", "zh"),
        timeout=float(cfg.get("timeout") or 60),
    )


def build_mimo_tts(cfg: dict) -> MiMoTTS:
    return MiMoTTS(
        base_url=cfg.get("base_url") or DEFAULT_BASE_URL,
        api_key=cfg.get("api_key") or "",
        model=cfg.get("model") or "mimo-v2.5-tts",
        voice=cfg.get("voice") or "mimo_default",
        timeout=float(cfg.get("timeout") or 60),
    )
