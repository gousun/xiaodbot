"""Local ASR adapter: faster-whisper (lazy import, S2.7).

Not imported by unit tests.  Construction is cheap and never imports
``faster_whisper``; the import happens on first :meth:`transcribe`.
"""

from __future__ import annotations

import logging
from typing import Any, Optional

log = logging.getLogger("xiaozhi.asr")

_INSTALL_HINT = (
    "faster-whisper is required for local ASR but is not installed. "
    "Install it with: pip install faster-whisper"
)


class AsrDependencyError(RuntimeError):
    """Raised when a required ASR dependency is missing."""


class LocalWhisperAsr:
    """Callable ASR: ``LocalWhisperAsr(...)(pcm_bytes) -> text``.

    ``audio`` must be mono 16-bit signed little-endian PCM at 16 kHz
    (the device audio contract, S2.3).
    """

    def __init__(
        self,
        model_size: str = "small",
        language: str = "zh",
        device: str = "auto",
        compute_type: Optional[str] = None,
        beam_size: int = 1,
        vad_filter: bool = True,
    ) -> None:
        self.model_size = model_size
        self.language = language
        self.device = device
        self.compute_type = compute_type
        self.beam_size = beam_size
        self.vad_filter = vad_filter
        self._model: Any = None

    def _load_model(self) -> Any:
        if self._model is not None:
            return self._model
        try:
            from faster_whisper import WhisperModel
        except ImportError as exc:
            raise AsrDependencyError(_INSTALL_HINT) from exc

        kwargs: dict[str, Any] = {"device": self.device}
        if self.compute_type:
            kwargs["compute_type"] = self.compute_type
        log.info(
            "loading faster-whisper model=%s device=%s", self.model_size, self.device
        )
        self._model = WhisperModel(self.model_size, **kwargs)
        return self._model

    def transcribe(self, audio: bytes, sample_rate: int = 16000) -> str:
        """Run ASR on raw PCM s16le mono audio and return the transcript."""
        if not audio:
            return ""
        try:
            import numpy as np
        except ImportError as exc:
            raise AsrDependencyError(
                "numpy is required for faster-whisper ASR. "
                "Install it with: pip install numpy"
            ) from exc

        model = self._load_model()
        # s16le -> float32 in [-1, 1]
        samples = np.frombuffer(audio, dtype="<i2").astype(np.float32) / 32768.0
        segments, _info = model.transcribe(
            samples,
            language=self.language or None,
            beam_size=self.beam_size,
            vad_filter=self.vad_filter,
        )
        parts = [seg.text.strip() for seg in segments]
        return "".join(parts).strip()

    def __call__(self, audio: bytes) -> str:
        return self.transcribe(audio)
