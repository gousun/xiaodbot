"""Cloud TTS adapter (S2.7).

Primary: OpenAI-compatible ``POST /audio/speech`` returning WAV, converted to
mono 16 kHz s16le PCM.

Fallback: ``edge-tts`` (lazy import).  edge-tts emits MP3, which must be
converted to PCM with **ffmpeg** (``ffmpeg`` must be on PATH); without ffmpeg
this provider raises :class:`TtsError` with a clear message.

Both providers lazy-import dependencies at call time.
"""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
import subprocess
import urllib.error
import urllib.request
from typing import Optional

from audio_util import AudioFormatError, wav_to_pcm_s16le_mono_16k

log = logging.getLogger("xiaozhi.tts")


class TtsError(RuntimeError):
    """Raised when TTS synthesis fails or dependencies are missing."""


class OpenAITTS:
    """OpenAI-compatible ``POST /audio/speech`` -> wav -> mono 16k s16le PCM."""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        model: str = "tts-1",
        voice: str = "alloy",
        speed: float = 1.0,
        response_format: str = "wav",
        timeout: float = 60.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.voice = voice
        self.speed = speed
        self.response_format = response_format
        self.timeout = timeout

    async def synthesize(self, text: str) -> bytes:
        """Return mono 16 kHz s16le PCM for ``text``."""
        wav_bytes = await asyncio.to_thread(self._request_wav, text)
        try:
            return wav_to_pcm_s16le_mono_16k(wav_bytes)
        except AudioFormatError as exc:
            raise TtsError(f"TTS returned unparseable audio: {exc}") from exc

    def __call__(self, text: str) -> "asyncio.Future[bytes]":
        # session awaits ``tts(text)``; an async def is preferred — see
        # ``synthesize``.  This keeps duck-typing simple for fakes.
        return self.synthesize(text)

    def _request_wav(self, text: str) -> bytes:
        url = self.base_url + "/audio/speech"
        body = {
            "model": self.model,
            "voice": self.voice,
            "input": text,
            "response_format": self.response_format,
            "speed": self.speed,
        }
        req = urllib.request.Request(
            url,
            data=json.dumps(body).encode("utf-8"),
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.api_key}",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", errors="replace")
            except Exception:  # noqa: BLE001
                pass
            raise TtsError(f"TTS HTTP {exc.code}: {detail or exc.reason}") from exc
        except Exception as exc:  # noqa: BLE001
            raise TtsError(f"TTS request failed: {exc}") from exc


class EdgeTTS:
    """Fallback provider using ``edge-tts`` (MP3) + ``ffmpeg`` -> PCM.

    NOTE: edge-tts produces MP3.  ``ffmpeg`` is required on PATH to decode
    MP3 to mono 16 kHz s16le PCM:

        ffmpeg -f mp3 -i - -f s16le -ar 16000 -ac 1 -

    Dependencies: ``pip install edge-tts`` and a system ffmpeg install.
    """

    def __init__(
        self,
        voice: str = "zh-CN-XiaoxiaoNeural",
        rate: str = "+0%",
        volume: str = "+0%",
        ffmpeg: str = "ffmpeg",
        sample_rate: int = 16000,
    ) -> None:
        self.voice = voice
        self.rate = rate
        self.volume = volume
        self.ffmpeg = ffmpeg
        self.sample_rate = sample_rate

    async def synthesize(self, text: str) -> bytes:
        mp3 = await asyncio.to_thread(self._synth_mp3, text)
        return await asyncio.to_thread(self._mp3_to_pcm, mp3)

    def __call__(self, text: str) -> "asyncio.Future[bytes]":
        return self.synthesize(text)

    def _synth_mp3(self, text: str) -> bytes:
        try:
            import edge_tts
        except ImportError as exc:
            raise TtsError(
                "edge-tts is not installed. Install it with: pip install edge-tts"
            ) from exc

        async def _run() -> bytes:
            communicate = edge_tts.Communicate(
                text, voice=self.voice, rate=self.rate, volume=self.volume
            )
            chunks: list[bytes] = []
            async for chunk in communicate.stream():
                if chunk.get("type") == "audio":
                    chunks.append(chunk["data"])
            return b"".join(chunks)

        # runs in a worker thread (no loop there), so asyncio.run is safe
        return asyncio.run(_run())

    def _mp3_to_pcm(self, mp3: bytes) -> bytes:
        # edge-tts emits MP3; ffmpeg decodes it to PCM (documented in README)
        resolved = shutil.which(self.ffmpeg) or self.ffmpeg
        cmd = [
            resolved,
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "mp3",
            "-i",
            "-",
            "-f",
            "s16le",
            "-ar",
            str(self.sample_rate),
            "-ac",
            "1",
            "-",
        ]
        try:
            proc = subprocess.run(
                cmd,
                input=mp3,
                capture_output=True,
                check=False,
            )
        except FileNotFoundError as exc:
            raise TtsError(
                f"ffmpeg not found ({self.ffmpeg!r}). edge-tts MP3->PCM conversion "
                "requires ffmpeg on PATH."
            ) from exc
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", errors="replace").strip()
            raise TtsError(f"ffmpeg failed ({proc.returncode}): {err}")
        return proc.stdout


def _as_stream(adapter: object) -> object:
    """Wrap an awaitable-bytes adapter (OpenAI/edge) into the streaming TTS
    contract: ``tts(text) -> AsyncIterator[bytes]`` (single chunk)."""

    async def gen(text: str):  # noqa: ANN202 - async generator
        pcm = await adapter(text)  # type: ignore[operator]
        if pcm:
            yield pcm

    return gen


def build_tts(tts_config: dict) -> object:
    """Construct a TTS provider from the ``tts`` section of config.json.

    Returns a callable ``tts(text) -> AsyncIterator[bytes]`` (S2.7 streaming
    contract).
    """
    provider = (tts_config.get("provider") or "openai").lower()
    if provider == "mimo":
        from mimo_api import build_mimo_tts

        return build_mimo_tts(tts_config)
    if provider == "openai":
        adapter = OpenAITTS(
            base_url=tts_config.get("base_url") or "https://api.openai.com/v1",
            api_key=tts_config.get("api_key") or "",
            model=tts_config.get("model") or "tts-1",
            voice=tts_config.get("voice") or "alloy",
            speed=float(tts_config.get("speed") or 1.0),
            response_format=tts_config.get("response_format") or "wav",
        )
        return _as_stream(adapter)
    if provider == "edge":
        adapter = EdgeTTS(
            voice=tts_config.get("voice") or "zh-CN-XiaoxiaoNeural",
            rate=tts_config.get("rate") or "+0%",
            volume=tts_config.get("volume") or "+0%",
            ffmpeg=tts_config.get("ffmpeg") or "ffmpeg",
        )
        return _as_stream(adapter)
    raise TtsError(f"unknown TTS provider: {provider!r} (use 'mimo', 'openai' or 'edge')")
