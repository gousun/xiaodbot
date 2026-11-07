"""Bounded or continuous, playback-anchored conversational session state.

Two modes, one class, identical public interface:

``bounded`` (default, unchanged behaviour)
    A wake-to-reply window. ``activate``/``played`` arm a deadline, every
    ``begin_turn``/``begin_capture``/``remaining`` call expires it, and the
    session dies ~``window_seconds`` after the last playback.

``continuous`` (new)
    No total conversation deadline. Two minutes without dialogue ends wake;
    ``invalidate`` also ends it on key / exit phrase / maintenance / disconnect. Each
    capture is still time-boxed and cancellable -- ``begin_capture`` returns a
    finite per-capture budget (never infinity), so the firmware always receives
    a bounded recording window and the worker loop cannot spin.

Late cleanup must be fenced by the session epoch: ``release_capture(epoch)`` and
``release_turn(epoch)`` refuse to touch a newer session's flags when called by a
task that belongs to an older one.
"""
from __future__ import annotations

import threading
import time

MODE_BOUNDED = "bounded"
MODE_CONTINUOUS = "continuous"
VALID_MODES = (MODE_BOUNDED, MODE_CONTINUOUS)


class VoiceSession:
    """Own the wake-to-reply window; never extend it from capture or errors."""

    def __init__(self, window_seconds: float = 30.0, *, mode: str = MODE_BOUNDED,
                 capture_window_seconds: float | None = None, idle_timeout_seconds: float = 120.0) -> None:
        self.window_seconds = max(1.0, min(300.0, float(window_seconds)))
        self._mode = mode if mode in VALID_MODES else MODE_BOUNDED
        capture = self.window_seconds if capture_window_seconds is None else capture_window_seconds
        try:
            capture_value = float(capture)
        except (TypeError, ValueError):
            capture_value = self.window_seconds
        self.capture_window_seconds = max(1.0, min(120.0, capture_value))
        self._lock = threading.RLock()
        self._active = False
        self._deadline = 0.0
        self._epoch = 0
        self._reason: str | None = None
        self._turn_active = False
        self._capture_active = False
        if type(idle_timeout_seconds) not in (int,float) or not 30 <= idle_timeout_seconds <= 1800:
            raise ValueError('invalid_idle_timeout')
        self.idle_timeout_seconds = float(idle_timeout_seconds)
        self._idle_deadline = 0.0
        self._idle_held = False

    # ------------------------------------------------------------------ mode

    @property
    def mode(self) -> str:
        return self._mode

    @property
    def unbounded(self) -> bool:
        return self._mode == MODE_CONTINUOUS

    def _arm_deadline(self, now: float) -> None:
        self._deadline = now + self.window_seconds if self._mode == MODE_BOUNDED else 0.0
        self._idle_deadline = now + self.idle_timeout_seconds
        self._idle_held = False

    def _bounded_expired(self, now: float) -> bool:
        return (not self._turn_active and not self._capture_active and
                ((self._mode == MODE_BOUNDED and now >= self._deadline) or
                 (self._mode == MODE_CONTINUOUS and not self._idle_held and now >= self._idle_deadline)))

    def _expire(self) -> None:
        self._active = False
        self._deadline = 0.0
        self._reason = "idle_timeout" if self._mode == MODE_CONTINUOUS else "timeout"
        self._epoch += 1

    # ------------------------------------------------------------- lifecycle

    def reconfigure(self, window_seconds: float, *, mode: str | None = None) -> int:
        """Apply new settings without resetting session identity.

        ``set_settings`` used to build a brand-new ``VoiceSession``, which
        restarted the epoch counter at 0 and let an observation from the old
        session collide with the first epoch of the new object. Reconfigure
        keeps ``_epoch`` (and therefore every token) strictly monotonic across
        settings changes: stale ownership can never look current again.
        Returns the current epoch.
        """
        with self._lock:
            if isinstance(window_seconds, (int, float)) and not isinstance(
                    window_seconds, bool):
                self.window_seconds = max(1.0, min(600.0, float(window_seconds)))
            if mode in VALID_MODES:
                self._mode = mode
            if self._active:
                self._arm_deadline(time.monotonic())
            return self._epoch

    def activate(self) -> int:
        with self._lock:
            self._epoch += 1
            self._active = True
            self._arm_deadline(time.monotonic())
            self._reason = "wake"
            self._turn_active = False
            self._capture_active = False
            return self._epoch

    def played(self, epoch: int) -> bool:
        with self._lock:
            if not self._active or epoch != self._epoch:
                return False
            self._arm_deadline(time.monotonic())
            self._reason = "playback_complete"
            self._turn_active = False
            self._capture_active = False
            return True

    def begin_turn(self) -> bool:
        with self._lock:
            if not self._active:
                return False
            if self._bounded_expired(time.monotonic()):
                self._expire()
                return False
            self._turn_active = True
            self._reason = "turn_active"
            return True

    def begin_capture(self) -> float:
        """Return the recording budget in seconds; always finite and positive."""
        with self._lock:
            if not self._active or self._turn_active:
                return 0.0
            now = time.monotonic()
            if self._bounded_expired(now):
                self._expire()
                return 0.0
            if self._mode == MODE_CONTINUOUS:
                self._capture_active = True
                self._reason = "waiting_for_speech"
                return min(self.capture_window_seconds, max(0.0,self._idle_deadline-now)) if not self._idle_held else self.capture_window_seconds
            remaining = self._deadline - now
            if remaining <= 0:
                self._expire()
                return 0.0
            self._capture_active = True
            self._reason = "waiting_for_speech"
            return remaining

    def release_capture(self, epoch: int | None = None) -> bool:
        """Clear the capture flag; a stale caller must pass its epoch."""
        with self._lock:
            if epoch is not None and epoch != self._epoch:
                return False
            if not self._active:
                # Still allow clearing a flag left behind by a closed session.
                self._capture_active = False
                return True
            self._capture_active = False
            if self._bounded_expired(time.monotonic()):
                self._expire()
            return True

    def release_turn(self, epoch: int | None = None) -> bool:
        with self._lock:
            if epoch is not None and epoch != self._epoch:
                return False
            if not self._active:
                self._turn_active = False
                self._capture_active = False
                return True
            self._turn_active = False
            self._capture_active = False
            if self._bounded_expired(time.monotonic()):
                self._expire()
            return True

    def hold_idle(self, epoch: int, active: bool) -> bool:
        """Scope a running continuous task; background polling cannot renew idle."""
        with self._lock:
            if not self._active or epoch != self._epoch:return False
            if active:
                if self._bounded_expired(time.monotonic()):
                    self._expire();return False
                self._idle_held=True
            elif self._idle_held:
                self._idle_held=False
                self._idle_deadline=time.monotonic()+self.idle_timeout_seconds
            return True

    def invalidate(self, reason: str) -> int:
        with self._lock:
            self._epoch += 1
            self._active = False
            self._deadline = 0.0
            self._turn_active = False
            self._capture_active = False
            self._reason = str(reason)[:40]
            return self._epoch

    def invalidate_if_current(self, epoch: int, reason: str) -> bool:
        with self._lock:
            if self._epoch != epoch:
                return False
            self._epoch += 1
            self._active = False
            self._deadline = 0.0
            self._turn_active = False
            self._capture_active = False
            self._reason = str(reason)[:40]
            return True

    # ---------------------------------------------------------------- queries

    def remaining(self) -> float:
        """Seconds left in the current phase.

        In continuous mode this is the per-capture budget, not a session
        deadline: the session itself has none.
        """
        with self._lock:
            if not self._active:
                return 0.0
            if self._bounded_expired(time.monotonic()):
                self._expire()
                return 0.0
            if self._turn_active:
                return self.window_seconds
            if self._capture_active:
                if self._mode == MODE_CONTINUOUS:
                    return self.capture_window_seconds
                return max(0.0, self._deadline - time.monotonic())
            if self._mode == MODE_CONTINUOUS:
                return self.capture_window_seconds
            remaining = self._deadline - time.monotonic()
            if remaining <= 0:
                self._expire()
                return 0.0
            return remaining

    def is_current(self, epoch: int) -> bool:
        with self._lock:
            if not self._active or self._epoch != epoch:
                return False
            if self._turn_active or self._capture_active:
                return True
            if self._mode == MODE_CONTINUOUS:
                if self._bounded_expired(time.monotonic()):
                    self._expire();return False
                return True
        return self.remaining() > 0 and self._epoch == epoch

    def status(self) -> dict:
        with self._lock:
            unbounded = self._mode == MODE_CONTINUOUS
            if self._active and self._bounded_expired(time.monotonic()):self._expire()
            if self._active and not unbounded:
                remaining = self._deadline - time.monotonic()
                if remaining <= 0 and not self._turn_active and not self._capture_active:
                    self._expire()
            # Read the state *after* any expiry so one call cannot return a
            # mixed snapshot (active=True together with reason="timeout").
            active = self._active
            if not active:
                remaining_ms: int | None = 0
            elif unbounded:
                # No conversation deadline to count down.
                remaining_ms = None
            else:
                remaining_ms = int(max(0.0, self._deadline - time.monotonic()) * 1000)
            return {
                "active": active,
                "mode": self._mode,
                "unbounded": unbounded,
                "remaining_ms": remaining_ms,
                "window_ms": None if unbounded else int(self.window_seconds * 1000),
                "capture_window_ms": int(self.capture_window_seconds * 1000),
                "idle_timeout_ms": int(self.idle_timeout_seconds*1000) if unbounded else None,
                "idle_remaining_ms": (int(max(0,self._idle_deadline-time.monotonic())*1000) if active else 0) if unbounded else None,
                "idle_paused": bool(active and (self._turn_active or self._idle_held)),
                "epoch": self._epoch,
                "reason": self._reason,
                "turn_active": self._turn_active,
                "capture_active": self._capture_active,
            }
