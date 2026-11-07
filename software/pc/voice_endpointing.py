# SPDX-License-Identifier: BSD-2-Clause
# Whisper feature frontend is adapted from Pipecat's BSD-2-Clause implementation,
# derived from Hugging Face Transformers' Apache-2.0 Whisper feature extractor.
"""Bounded local Silero VAD + Smart Turn endpoint detection for 16 kHz PCM16."""
from __future__ import annotations

import collections
import os
import threading
import time
from pathlib import Path
from typing import Any

DEFAULT_MODEL_DIR = Path.home() / ".cache" / "spheribot" / "voice-endpointing"


def _mel_features(audio, np):
    """Whisper log-mel frontend matching the upstream Smart Turn v3 extractor.

    Math follows Pipecat's BSD-2-Clause `_whisper_features.py`, itself derived
    from Transformers' Apache-2.0 Whisper feature extractor.
    """
    from numpy.lib.stride_tricks import sliding_window_view
    n = 128000
    x = np.asarray(audio, dtype=np.float32)
    if x.size < n:
        x = np.pad(x, (n - x.size, 0))
    else:
        x = x[-n:]
    x = (x - x.mean()) / np.sqrt(x.var() + 1e-7)
    win = np.hanning(401)[:-1].astype(np.float64)
    padded = np.pad(x.astype(np.float64), (200, 200), mode="reflect")
    frames = sliding_window_view(padded, 400)[::160]
    power = (np.abs(np.fft.rfft(frames * win, axis=-1)) ** 2).T
    fmin, fmax = 0.0, 8000.0
    def hz_mel(freq):
        freq = np.atleast_1d(np.asarray(freq, dtype=np.float64))
        out = 3.0 * freq / 200.0
        mask = freq >= 1000.0
        out[mask] = 15.0 + np.log(freq[mask] / 1000.0) * (27.0 / np.log(6.4))
        return out
    def mel_hz(mels):
        out = 200.0 * mels / 3.0
        mask = mels >= 15.0
        out[mask] = 1000.0 * np.exp((np.log(6.4) / 27.0) * (mels[mask] - 15.0))
        return out
    mel_f = np.linspace(hz_mel([fmin])[0], hz_mel([fmax])[0], 82)
    hz_f = mel_hz(mel_f)
    fft_f = np.linspace(0, 8000.0, 201)
    diffs = np.diff(hz_f)
    slopes = hz_f[None, :] - fft_f[:, None]
    filters = np.maximum(0.0, np.minimum(-slopes[:, :-2] / diffs[:-1], slopes[:, 2:] / diffs[1:]))
    filters *= (2.0 / (hz_f[2:] - hz_f[:-2]))[None, :]
    mel = np.maximum(1e-10, filters.T @ power)
    logmel = np.log10(mel)[:, :-1]
    logmel = np.maximum(logmel, logmel.max() - 8.0)
    return ((logmel + 4.0) / 4.0).astype(np.float32)


class EndpointDetector:
    """Thread-safe, bounded endpoint detector. PCM input is little-endian mono s16 at 16 kHz."""

    def __init__(self, config: dict | None = None, model_dir: str | os.PathLike | None = None):
        cfg = config if isinstance(config, dict) else {}
        self.config = dict(cfg)
        self.model_dir = Path(model_dir or cfg.get("model_dir") or DEFAULT_MODEL_DIR).expanduser()
        self.enabled = cfg.get("enabled", True) is True
        self.backend_requested = str(cfg.get("backend") or "silero_smart_turn")
        self.threshold = self._number(cfg, "vad_threshold", 0.5, 0.05, 0.99)
        self.vad_silence_ms = self._integer(cfg, "vad_silence_ms", 800, 100, 3000)
        self.smart_candidate_ms = self._integer(cfg, "smart_turn_candidate_ms", 500, 100, 3000)
        self.long_silence_ms = self._integer(cfg, "long_silence_ms", 1800, 500, 8000)
        self.pre_roll_ms = self._integer(cfg, "pre_roll_ms", 300, 0, 1000)
        self.min_speech_ms = self._integer(cfg, "min_speech_ms", 128, 32, 3000)
        self.max_duration_ms = self._integer(cfg, "max_duration_ms", 20000, 1000, 120000)
        self.no_speech_ms = self._integer(cfg, "no_speech_ms", 5000, 500, 30000)
        self.smart_turn_threshold = self._number(cfg, "smart_turn_threshold", 0.5, 0.05, 0.99)
        self.allow_energy_fallback = cfg.get("allow_energy_fallback", False) is True
        self._lock = threading.RLock()
        self._work = threading.Condition(self._lock)
        self._closed = False
        self._generation = 0
        self._candidate: tuple[int, Any] | None = None
        self._worker_busy = False
        self._worker_error: str | None = None
        self._worker: threading.Thread | None = None
        self._smart_prob: float | None = None
        self._smart_generation: int | None = None
        self._speech = False
        self._ever_speech = False
        self._speech_samples = 0
        self._speech_candidate_start_sample: int | None = None
        self._speech_start_ms: int | None = None
        self._processed_samples = 0
        self._silence_samples = 0
        self._samples = 0
        self._origin = time.monotonic()
        self._audio = collections.deque(maxlen=8 * 16000)
        self._frame = bytearray()
        self._pcm_carry = b""
        self._smart_enabled = self.backend_requested == "silero_smart_turn"
        self._vad = None
        self._smart = None
        self._np = None
        self._ort_error: str | None = None
        self._load_models()
        if self._smart is not None:
            self._worker = threading.Thread(target=self._inference_worker, name="voice-smart-turn", daemon=True)
            self._worker.start()

    @staticmethod
    def _integer(cfg, key, default, low, high):
        value = cfg.get(key, default)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return default
        return max(low, min(high, int(value)))

    @staticmethod
    def _number(cfg, key, default, low, high):
        value = cfg.get(key, default)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return default
        return max(low, min(high, float(value)))

    def _load_models(self):
        try:
            import numpy as np
            import onnxruntime as ort
            self._np = np
        except Exception as exc:
            self._ort_error = f"NumPy/ONNX Runtime unavailable ({type(exc).__name__})"
            return
        opts = ort.SessionOptions()
        opts.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
        opts.inter_op_num_threads = 1
        opts.intra_op_num_threads = 1
        opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        vad_path = self.model_dir / "silero_vad_16k_op15.onnx"
        smart_path = self.model_dir / "smart-turn-v3.2-cpu.onnx"
        try:
            if vad_path.is_file():
                self._vad = ort.InferenceSession(str(vad_path), sess_options=opts, providers=["CPUExecutionProvider"])
                self._reset_vad_state()
                warm = self._vad.run(None, {"input": np.zeros((1, 576), dtype=np.float32),
                    "state": self._vad_state, "sr": np.asarray(16000, dtype=np.int64)})
                prob = float(np.asarray(warm[0]).reshape(-1)[0])
                if not 0.0 <= prob <= 1.0 or np.asarray(warm[1]).shape != (2, 1, 128):
                    raise ValueError("Silero ONNX warmup contract mismatch")
        except Exception as exc:
            self._vad = None
            self._ort_error = f"Silero VAD load failed ({type(exc).__name__})"
        try:
            if smart_path.is_file():
                self._smart = ort.InferenceSession(str(smart_path), sess_options=opts, providers=["CPUExecutionProvider"])
                features = _mel_features(np.zeros(128000, dtype=np.float32), np)[None, :, :]
                warm = self._smart.run(None, {"input_features": features})
                prob = float(np.asarray(warm[0]).reshape(-1)[0])
                if features.shape != (1, 80, 800) or not 0.0 <= prob <= 1.0:
                    raise ValueError("Smart Turn ONNX warmup contract mismatch")
        except Exception as exc:
            self._smart = None
            self._worker_error = f"Smart Turn load failed ({type(exc).__name__})"

    def _reset_vad_state(self):
        np = self._np
        self._vad_state = np.zeros((2, 1, 128), dtype=np.float32)
        self._vad_context = np.zeros(64, dtype=np.float32)

    def process(self, pcm_bytes: bytes) -> str | None:
        return self.feed(pcm_bytes).get("decision")

    def feed(self, pcm_bytes: bytes, now_ms: int | None = None) -> dict:
        if not isinstance(pcm_bytes, (bytes, bytearray, memoryview)):
            raise TypeError("PCM input must be bytes")
        raw = bytes(pcm_bytes)
        with self._lock:
            if self._closed:
                return self._result("closed")
            if not self.enabled:
                return self._result("disabled")
            if not self._origin:
                self._origin = time.monotonic()
            if raw:
                raw = self._pcm_carry + raw
                self._pcm_carry = raw[-1:] if len(raw) % 2 else b""
                if self._pcm_carry:
                    raw = raw[:-1]
                arr = self._np.frombuffer(raw, dtype="<i2") if self._np is not None else None
                if arr is not None:
                    self._audio.extend((arr.astype(self._np.float32) / 32768.0).tolist())
                if self._np is not None:
                    self._frame.extend(raw)
                self._samples += len(raw) // 2
                while self._np is not None and len(self._frame) >= 1024:
                    frame = bytes(self._frame[:1024])
                    del self._frame[:1024]
                    self._process_frame(frame)
            elapsed = self._samples * 1000 // 16000
            detector_available = self._vad is not None or (self.allow_energy_fallback and self._np is not None)
            if detector_available and not self._ever_speech and elapsed >= self.no_speech_ms:
                return self._result("no_speech", decision="no_speech")
            if elapsed >= self.max_duration_ms:
                if detector_available and not self._ever_speech:
                    return self._result("max_duration_no_speech", decision="no_speech")
                if self._ever_speech:
                    return self._result("max_duration", decision="endpoint")
                return self._result("max_duration_unclassified")
            if self._ever_speech and self._silence_samples >= self.long_silence_ms * 16:
                return self._result("long_silence", decision="endpoint")
            if self._ever_speech and self._silence_samples >= self.vad_silence_ms * 16:
                if self._smart is None or not self._smart_enabled or self._worker_error:
                    return self._result("vad_silence", decision="endpoint")
                if self._smart_generation == self._generation and self._smart_prob is not None and self._smart_prob >= self.smart_turn_threshold:
                    return self._result("smart_turn_complete", decision="endpoint")
            return self._result()

    def _process_frame(self, raw: bytes):
        frame_start_sample = self._processed_samples
        self._processed_samples += 512
        samples = self._np.frombuffer(raw, dtype="<i2").astype(self._np.float32) / 32768.0
        probability = None
        if self._vad is not None:
            try:
                inp = self._np.concatenate((self._vad_context, samples))[None, :].astype(self._np.float32)
                outs = self._vad.run(None, {"input": inp, "state": self._vad_state,
                                            "sr": self._np.asarray(16000, dtype=self._np.int64)})
                probability = float(outs[0].reshape(-1)[0])
                self._vad_state = outs[1]
                self._vad_context = inp[0, -64:].copy()
            except Exception as exc:
                self._vad = None
                self._ort_error = f"Silero VAD inference failed ({type(exc).__name__})"
        if probability is None and self.allow_energy_fallback and self._np is not None:
            probability = 1.0 if float(self._np.sqrt(self._np.mean(samples * samples))) >= 0.012 else 0.0
        positive = probability is not None and probability >= self.threshold
        if positive:
            if self._speech_samples == 0:
                self._speech_candidate_start_sample = frame_start_sample
            # Any new voiced frame invalidates a pending/in-flight turn result,
            # including a short continuation below min_speech_ms.
            self._generation += 1
            self._candidate = None
            self._smart_prob = None
            self._smart_generation = None
            self._speech_samples += 512
            self._silence_samples = 0
            self._speech = self._speech_samples >= self.min_speech_ms * 16
            if self._speech:
                self._ever_speech = True
                if self._speech_start_ms is None and self._speech_candidate_start_sample is not None:
                    self._speech_start_ms = self._speech_candidate_start_sample * 1000 // 16000
        else:
            self._speech_samples = 0
            self._speech_candidate_start_sample = None
            self._silence_samples += 512
            self._speech = False
            if (self._ever_speech and self._smart_enabled and self._smart is not None and not self._worker_error
                    and self._silence_samples >= self.smart_candidate_ms * 16):
                if not self._worker_busy and self._candidate is None and self._smart_generation != self._generation:
                    audio = self._np.asarray(self._audio, dtype=self._np.float32).copy()
                    self._candidate = (self._generation, audio)
                    self._work.notify()

    def _inference_worker(self):
        while True:
            with self._work:
                while not self._closed and self._candidate is None:
                    self._work.wait()
                if self._closed:
                    return
                generation, audio = self._candidate
                self._candidate = None
                self._worker_busy = True
            probability = None
            error = None
            try:
                features = _mel_features(audio, self._np)[None, :, :]
                out = self._smart.run(None, {"input_features": features})
                probability = float(self._np.asarray(out[0]).reshape(-1)[0])
                if not 0.0 <= probability <= 1.0:
                    raise ValueError("Smart Turn ONNX output was not a probability")
            except Exception as exc:
                error = f"Smart Turn inference failed ({type(exc).__name__})"
            with self._work:
                self._worker_busy = False
                if generation == self._generation and self._speech is False:
                    self._smart_prob = probability
                    self._smart_generation = generation
                if error and generation == self._generation:
                    self._worker_error = error
                    self._smart = None

    def _backend(self):
        if self.backend_requested == "silero_vad":
            if self._vad is not None:
                return "silero_vad"
            return "energy_fallback" if self.allow_energy_fallback and self._np is not None else "unavailable"
        if self._vad is not None and self._smart is not None and not self._worker_error:
            return "silero_smart_turn"
        if self._vad is not None:
            return "silero_vad"
        if self.allow_energy_fallback and self._np is not None:
            return "energy_fallback"
        return "unavailable"

    def _reason(self):
        if self._worker_error:
            return self._worker_error
        if self._ort_error:
            return self._ort_error
        if self._vad is None:
            return "Silero VAD model unavailable"
        if self._smart_enabled and self._smart is None:
            return "Smart Turn model unavailable"
        return None

    def _result(self, state="listening", decision=None):
        return {"state": state, "decision": decision, "speech_started": self._ever_speech,
                "speech_active": self._speech, "backend": self._backend(),
                "speech_start_ms": self._speech_start_ms,
                "speech_candidate_active": self._speech_samples > 0,
                "speech_candidate_start_ms": (self._speech_candidate_start_sample * 1000 // 16000
                                               if self._speech_candidate_start_sample is not None else None),
                "degraded": self._backend() != "silero_smart_turn",
                "degraded_reason": self._reason(), "smart_turn_probability": self._smart_prob}

    def status(self) -> dict:
        with self._lock:
            result = self._result()
            smart_ready = self._smart is not None and not self._worker_error
            result.update({"enabled": self.enabled,
                           "ready": self._vad is not None and (not self._smart_enabled or smart_ready),
                           "vad_ready": self._vad is not None, "smart_turn_ready": smart_ready,
                           "candidate_pending": self._candidate is not None or self._worker_busy,
                           "captured_ms": self._samples * 1000 // 16000,
                           "recent_audio_ms": min(8000, len(self._audio) * 1000 // 16000)})
            return result

    def audio_bytes(self) -> bytes:
        with self._lock:
            if self._np is None:
                return b""
            samples = self._np.asarray(self._audio, dtype=self._np.float32)
            return (self._np.clip(samples * 32768.0, -32768, 32767).astype("<i2")).tobytes()

    def cancel(self):
        with self._lock:
            self._generation += 1
            self._candidate = None
            self._smart_prob = None
            self._smart_generation = None
            self._audio.clear()
            self._frame.clear()
            self._pcm_carry = b""
            self._samples = self._silence_samples = self._speech_samples = 0
            self._processed_samples = 0
            self._speech_candidate_start_sample = None
            self._speech_start_ms = None
            self._ever_speech = self._speech = False
            self._origin = time.monotonic()
            if self._vad is not None:
                self._reset_vad_state()

    def reset(self):
        self.cancel()

    def close(self):
        with self._work:
            self._closed = True
            self._generation += 1
            self._candidate = None
            self._audio.clear()
            self._frame.clear()
            self._pcm_carry = b""
            self._work.notify_all()
        worker = self._worker
        if worker is not None and worker is not threading.current_thread():
            worker.join(timeout=0.25)

    def set_settings(self, config: dict):
        """Apply endpoint tuning without replacing the bounded inference worker."""
        cfg = config.get("endpointing") if isinstance(config, dict) and isinstance(config.get("endpointing"), dict) else config
        cfg = cfg if isinstance(cfg, dict) else {}
        self.cancel()
        with self._lock:
            self.enabled = cfg.get("enabled", self.enabled) is True
            self.backend_requested = str(cfg.get("backend") or self.backend_requested)
            self._smart_enabled = self.backend_requested == "silero_smart_turn"
            self.threshold = self._number(cfg, "vad_threshold", self.threshold, 0.05, 0.99)
            self.vad_silence_ms = self._integer(cfg, "vad_silence_ms", self.vad_silence_ms, 100, 3000)
            self.smart_candidate_ms = self._integer(cfg, "smart_turn_candidate_ms", self.smart_candidate_ms, 100, 3000)
            self.long_silence_ms = self._integer(cfg, "long_silence_ms", self.long_silence_ms, 500, 8000)
            self.pre_roll_ms = self._integer(cfg, "pre_roll_ms", self.pre_roll_ms, 0, 1000)
            self.min_speech_ms = self._integer(cfg, "min_speech_ms", self.min_speech_ms, 32, 3000)
            self.max_duration_ms = self._integer(cfg, "max_duration_ms", self.max_duration_ms, 1000, 20000)
            self.no_speech_ms = self._integer(cfg, "no_speech_ms", self.no_speech_ms, 500, 30000)
            self.smart_turn_threshold = self._number(cfg, "smart_turn_threshold", self.smart_turn_threshold, 0.05, 0.99)
            self.allow_energy_fallback = cfg.get("allow_energy_fallback", self.allow_energy_fallback) is True
