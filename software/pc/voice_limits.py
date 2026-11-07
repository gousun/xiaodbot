"""Bounds for a complete spoken reply; device stream bounds stay unchanged."""
import re
import time

SPEECH_SEGMENT_MAX_CHARS = 80
MAX_SPEECH_TURN_SECONDS = 600.0


def split_speech_segments(text: str) -> list[str]:
    """Partition in order without dropping text, preferring natural pauses."""
    remaining = text
    parts = []
    while len(remaining) > SPEECH_SEGMENT_MAX_CHARS:
        window = remaining[:SPEECH_SEGMENT_MAX_CHARS]
        boundaries = [m.end() for m in re.finditer(r'[。！？!?；;，,\n\s]', window)
                      if m.end() >= SPEECH_SEGMENT_MAX_CHARS // 2]
        end = boundaries[-1] if boundaries else SPEECH_SEGMENT_MAX_CHARS
        parts.append(remaining[:end])
        remaining = remaining[end:]
    if remaining:
        parts.append(remaining)
    return parts


class SpeechDeadlineCancel:
    """Request-scoped cancellation that also wakes a blocked TTS read at deadline."""
    def __init__(self, cancel, deadline):
        self.cancel = cancel
        self.deadline = deadline

    def is_set(self):
        return self.cancel.is_set() or time.monotonic() >= self.deadline

    def wait(self, timeout=None):
        if self.is_set():
            return True
        remaining = max(0.0, self.deadline - time.monotonic())
        self.cancel.wait(remaining if timeout is None else min(remaining, max(0.0, timeout)))
        return self.is_set()
