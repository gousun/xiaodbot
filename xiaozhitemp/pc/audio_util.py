"""WAV parsing and PCM resampling helpers (S2.7 audio_util).

Stdlib-only by default; numpy is used when already installed for speed.
All output is mono 16-bit signed little-endian PCM (``pcm_s16le``).
"""

from __future__ import annotations

import array
import io
import struct
import wave

try:  # optional acceleration; pure-Python path must work without it
    import numpy as _np
except Exception:  # pragma: no cover - numpy is optional
    _np = None

__all__ = [
    "AudioFormatError",
    "parse_wav",
    "pcm_s16le_to_mono",
    "resample_s16le",
    "wav_to_pcm_s16le_mono_16k",
    "pcm16_scale",
]


class AudioFormatError(ValueError):
    """Raised when audio bytes cannot be parsed or converted."""


def parse_wav(data: bytes) -> tuple[bytes, int, int]:
    """Parse a WAV byte string.

    Returns ``(pcm_s16le_interleaved, sample_rate, channels)``.
    Accepts PCM 8/16/24/32-bit and IEEE float 32-bit WAV files.
    """
    if not data:
        raise AudioFormatError("empty WAV data")
    try:
        with wave.open(io.BytesIO(data), "rb") as wf:
            channels = wf.getnchannels()
            sample_rate = wf.getframerate()
            sampwidth = wf.getsampwidth()
            frames = wf.readframes(wf.getnframes())
    except wave.Error as exc:
        raise AudioFormatError(f"invalid WAV file: {exc}") from exc

    if channels < 1 or sample_rate < 1:
        raise AudioFormatError(f"bad WAV params: channels={channels} rate={sample_rate}")

    if sampwidth == 2:
        return frames, sample_rate, channels
    return _frames_to_s16le(frames, sampwidth), sample_rate, channels


def _frames_to_s16le(frames: bytes, sampwidth: int) -> bytes:
    if not frames:
        return b""
    if sampwidth == 1:
        # unsigned 8-bit -> signed 16-bit
        out = bytearray(len(frames) * 2)
        for i, b in enumerate(frames):
            val = (b - 128) << 8
            struct.pack_into("<h", out, i * 2, val)
        return bytes(out)
    if sampwidth == 2:
        return frames
    if sampwidth == 3:
        n = len(frames) // 3
        out = bytearray(n * 2)
        for i in range(n):
            b0, b1, b2 = frames[i * 3 : i * 3 + 3]
            val = struct.unpack("<i", bytes((b0, b1, b2, 0)))[0] >> 8
            struct.pack_into("<h", out, i * 2, val)
        return bytes(out)
    if sampwidth == 4:
        # wave module 4-byte samples are PCM 32-bit
        n = len(frames) // 4
        samples = struct.unpack(f"<{n}i", frames[: n * 4])
        out = bytearray(n * 2)
        for i, s in enumerate(samples):
            struct.pack_into("<h", out, i * 2, s >> 16)
        return bytes(out)
    raise AudioFormatError(f"unsupported sample width: {sampwidth} bytes")


def pcm_s16le_to_mono(pcm: bytes, channels: int) -> bytes:
    """Mix interleaved s16le PCM down to a single channel by averaging."""
    if channels < 1:
        raise AudioFormatError(f"bad channel count: {channels}")
    if channels == 1:
        return pcm
    n_samples = len(pcm) // 2
    usable = n_samples - (n_samples % channels)
    frames = usable // channels
    if frames <= 0:
        return b""
    if _np is not None:
        arr = _np.frombuffer(pcm[: usable * 2], dtype="<i2")
        mixed = arr.reshape(frames, channels).mean(axis=1)
        return _np.clip(mixed, -32768, 32767).astype("<i2").tobytes()
    out = bytearray(frames * 2)
    for i in range(frames):
        acc = 0
        base = i * channels
        for c in range(channels):
            acc += struct.unpack_from("<h", pcm, (base + c) * 2)[0]
        struct.pack_into("<h", out, i * 2, int(acc / channels))
    return bytes(out)


def resample_s16le(
    pcm: bytes,
    src_rate: int,
    src_channels: int = 1,
    dst_rate: int = 16000,
    dst_channels: int = 1,
) -> bytes:
    """Resample s16le PCM (any rate/channels) to mono 16 kHz s16le.

    Linear-interpolation resampler. ``dst_channels`` must be 1 (device audio
    contract is mono 16 kHz, see S2.3).
    """
    if src_rate < 1 or dst_rate < 1:
        raise AudioFormatError(f"bad sample rate: {src_rate} -> {dst_rate}")
    if dst_channels != 1:
        raise AudioFormatError(f"only mono output supported, got {dst_channels}")
    mono = pcm_s16le_to_mono(pcm, src_channels)
    if src_rate == dst_rate:
        return mono
    n_src = len(mono) // 2
    if n_src == 0:
        return b""
    if _np is not None:
        src = _np.frombuffer(mono, dtype="<i2").astype(_np.float64)
        n_dst = max(1, int(round(n_src * dst_rate / src_rate)))
        x_src = _np.arange(n_src, dtype=_np.float64)
        x_dst = _np.arange(n_dst, dtype=_np.float64) * (src_rate / dst_rate)
        dst = _np.interp(x_dst, x_src, src)
        return _np.clip(dst, -32768, 32767).astype("<i2").tobytes()

    n_dst = max(1, int(round(n_src * dst_rate / src_rate)))
    out = bytearray(n_dst * 2)
    ratio = src_rate / dst_rate
    unpack = struct.Struct("<h").unpack_from
    pack_into = struct.Struct("<h").pack_into
    last = n_src - 1
    for i in range(n_dst):
        pos = i * ratio
        idx = int(pos)
        if idx >= last:
            val = unpack(mono, last * 2)[0]
        else:
            frac = pos - idx
            a = unpack(mono, idx * 2)[0]
            b = unpack(mono, (idx + 1) * 2)[0]
            val = int(round(a + (b - a) * frac))
            if val > 32767:
                val = 32767
            elif val < -32768:
                val = -32768
        pack_into(out, i * 2, val)
    return bytes(out)


def wav_to_pcm_s16le_mono_16k(data: bytes, dst_rate: int = 16000) -> bytes:
    """WAV bytes -> mono s16le PCM at ``dst_rate`` (default 16 kHz)."""
    pcm, rate, channels = parse_wav(data)
    return resample_s16le(pcm, rate, channels, dst_rate=dst_rate, dst_channels=1)


def pcm16_scale(pcm: bytes, gain: float) -> bytes:
    """Scale mono s16le PCM by ``gain`` (0.0..1.0), clipping to int16.

    ``gain >= 1`` returns the input unchanged; odd trailing byte is preserved.
    Used as the PC-side software volume control for TTS frames.
    """
    if gain >= 0.999 or not pcm:
        return pcm
    if gain <= 0:
        return bytes(len(pcm))
    n = len(pcm) // 2
    samples = array.array("h")
    samples.frombytes(pcm[: n * 2])
    lim = 32767
    nlim = -32768
    out = array.array("h", (min(lim, max(nlim, int(s * gain))) for s in samples))
    scaled = out.tobytes()
    if len(pcm) % 2:
        scaled += pcm[-1:]
    return scaled
