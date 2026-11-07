"""Presence state machine fed by matched face frames (production module).

Interfaces (per spec):

* ``start_session(token, connection_generation)`` / ``end_session(token)``
* ``submit(frame, token)``
* ``snapshot_context(token)``  — the *internal* context channel
* ``snapshot_state(token)``    — the public status channel

Rules enforced here:

* A person set/names are only confirmed after ``confirm_frames``
  consecutive VALID NEW frames agree (one frame by default). Unknown faces or a staleness
  timeout revoke the confirmation immediately.
* Duplicate sequences, expired frames and results from an old session
  can never accumulate toward confirmation (they are dropped with a
  fixed reason and do not advance any counter).
* Multiple persons present is NOT a speaker decision — the speaker
  field stays ``"unknown"`` permanently in this module.
* ``snapshot_state`` exposes only counts / stage / fixed reason codes.
  Identity text (names, person ids) exists only in the internal
  ``snapshot_context`` channel.  Embeddings are never accepted in
  observations beyond a presence flag and are never exposed.
* The context channel is an independent data area for prompt assembly;
  it never creates chat turns.

Stdlib only.  Import has no side effects.
"""

from __future__ import annotations

import math
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

DEFAULT_CONFIRM_FRAMES = 1
DEFAULT_CONFIRM_TIMEOUT_S = 3.0
DEFAULT_MAX_FRAME_AGE_S = 2.0
DEFAULT_MAX_FUTURE_DRIFT_S = 1.0

STAGE_IDLE = "idle"
STAGE_UNCONFIRMED = "unconfirmed"
STAGE_CONFIRMING = "confirming"
STAGE_CONFIRMED = "confirmed"
STAGE_REVOKED = "revoked"

STATUS_OK = "ok"
STATUS_NO_SESSION = "no_session"
STATUS_SESSION_MISMATCH = "session_mismatch"
STATUS_SESSION_ALREADY_ACTIVE = "session_already_active"

REASON_NONE = "none"
REASON_SESSION_STARTED = "session_started"
REASON_SESSION_RESTARTED = "session_restarted"
REASON_SESSION_ENDED = "session_ended"
REASON_SESSION_REPLACED = "session_replaced"
REASON_CONNECTION_REPLACED = "connection_replaced"
REASON_UNKNOWN_APPEARED = "unknown_appeared"
REASON_NO_FACE = "no_face"
REASON_SET_CHANGED = "set_changed"
REASON_STALE_TIMEOUT = "stale_timeout"
REASON_CONFIRMED = "confirmed"
REASON_STREAK_STARTED = "streak_started"

DROP_SESSION_MISMATCH = "session_mismatch"
DROP_CONNECTION_MISMATCH = "connection_mismatch"
DROP_SEQUENCE_REGRESSED = "sequence_regressed"
DROP_STALE_FRAME = "stale_frame"
DROP_NO_SESSION = "no_session"

SPEAKER_UNKNOWN = "unknown"


@dataclass(frozen=True)
class FaceObservation:
    """One face on one frame.  ``person_id is None`` means unknown face."""

    person_id: str | None
    name: str | None = None
    quality_ok: bool = True


@dataclass(frozen=True)
class FrameObservation:
    """A decoded frame's identity observations (never raw embeddings)."""

    sequence: int
    captured_at: float
    connection_generation: int
    faces: tuple[FaceObservation, ...] = field(default_factory=tuple)


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


class FacePresence:
    """Session-scoped presence tracker with strict freshness fencing."""

    def __init__(
        self,
        *,
        confirm_frames: int = DEFAULT_CONFIRM_FRAMES,
        confirm_timeout_s: float = DEFAULT_CONFIRM_TIMEOUT_S,
        max_frame_age_s: float = DEFAULT_MAX_FRAME_AGE_S,
        max_future_drift_s: float = DEFAULT_MAX_FUTURE_DRIFT_S,
        now_fn: Callable[[], float] = time.time,
    ) -> None:
        if not _is_int(confirm_frames) or confirm_frames < 1:
            raise ValueError("confirm_frames must be a positive integer")
        if not isinstance(confirm_timeout_s, (int, float)) or confirm_timeout_s <= 0:
            raise ValueError("confirm_timeout_s must be positive")
        self._confirm_frames = int(confirm_frames)
        self._confirm_timeout_s = float(confirm_timeout_s)
        self._max_frame_age_s = float(max_frame_age_s)
        self._max_future_drift_s = float(max_future_drift_s)
        self._now = now_fn
        self._lock = threading.RLock()
        self._reset_locked(reason=REASON_NONE, stage=STAGE_IDLE)

    # --- internal state --------------------------------------------------

    def _reset_locked(self, *, reason: str, stage: str) -> None:
        self._token: str | None = None
        self._connection_generation: int | None = None
        self._session_epoch = 0
        self._last_sequence = -1
        self._stage = stage
        self._reason = reason
        self._last_revoke: str | None = None
        self._streak: frozenset[str] = frozenset()
        self._streak_count = 0
        self._confirmed_ids: frozenset[str] = frozenset()
        self._names: dict[str, str] = {}
        self._confirmed_at: float | None = None
        self._last_valid_frame_at: float | None = None
        self._last_counts = {"faces": 0, "known": 0, "unknown": 0}
        self._valid_frames_total = 0
        self._last_drop: str | None = None
        self._recent_ids: frozenset[str] = frozenset()
        self._recent_at: float | None = None

    # --- session lifecycle -----------------------------------------------

    def start_session(self, token: str, connection_generation: int) -> dict[str, Any]:
        with self._lock:
            if not isinstance(token, str) or not token:
                return {"status": STATUS_SESSION_MISMATCH, "state": self._state_locked()}
            if not _is_int(connection_generation) or connection_generation < 0:
                return {"status": STATUS_SESSION_MISMATCH, "state": self._state_locked()}
            previous_token = self._token
            previous_generation = self._connection_generation
            if previous_token is not None:
                if previous_token == token and previous_generation == connection_generation:
                    reason = REASON_SESSION_RESTARTED
                elif previous_token == token:
                    reason = REASON_CONNECTION_REPLACED
                else:
                    reason = REASON_SESSION_REPLACED
                self._reset_locked(reason=reason, stage=STAGE_UNCONFIRMED)
            else:
                self._reset_locked(reason=REASON_SESSION_STARTED, stage=STAGE_UNCONFIRMED)
            self._token = token
            self._connection_generation = connection_generation
            self._session_epoch += 1
            return {"status": STATUS_OK, "state": self._state_locked()}

    def end_session(self, token: str) -> dict[str, Any]:
        with self._lock:
            if self._token is None:
                return {"status": STATUS_NO_SESSION, "state": self._state_locked()}
            if token != self._token:
                return {"status": STATUS_SESSION_MISMATCH, "state": self._state_locked()}
            self._reset_locked(reason=REASON_SESSION_ENDED, stage=STAGE_IDLE)
            return {"status": STATUS_OK, "state": self._state_locked()}

    # --- frame intake ----------------------------------------------------

    def submit(self, frame: FrameObservation, token: str) -> dict[str, Any]:
        with self._lock:
            if self._token is None:
                self._last_drop = DROP_NO_SESSION
                return {"status": STATUS_NO_SESSION, "dropped": DROP_NO_SESSION,
                        "state": self._state_locked()}
            if token != self._token:
                self._last_drop = DROP_SESSION_MISMATCH
                return {"status": STATUS_SESSION_MISMATCH, "dropped": DROP_SESSION_MISMATCH,
                        "state": self._state_locked()}
            if not isinstance(frame, FrameObservation):
                self._last_drop = DROP_STALE_FRAME
                return {"status": STATUS_OK, "dropped": DROP_STALE_FRAME,
                        "state": self._state_locked()}
            if not _is_int(frame.sequence) or frame.sequence < 0:
                self._last_drop = DROP_STALE_FRAME
                return {"status": STATUS_OK, "dropped": DROP_STALE_FRAME,
                        "state": self._state_locked()}
            if (not _is_int(frame.connection_generation)
                    or frame.connection_generation != self._connection_generation):
                self._last_drop = DROP_CONNECTION_MISMATCH
                return {"status": STATUS_OK, "dropped": DROP_CONNECTION_MISMATCH,
                        "state": self._state_locked()}
            if not isinstance(frame.captured_at, (int, float)) or isinstance(frame.captured_at, bool):
                self._last_drop = DROP_STALE_FRAME
                return {"status": STATUS_OK, "dropped": DROP_STALE_FRAME,
                        "state": self._state_locked()}
            captured_at = float(frame.captured_at)
            if not math.isfinite(captured_at) or captured_at <= 0.0:
                self._last_drop = DROP_STALE_FRAME
                return {"status": STATUS_OK, "dropped": DROP_STALE_FRAME,
                        "state": self._state_locked()}
            if frame.sequence <= self._last_sequence:
                # Same/older seq can never accumulate toward confirmation.
                self._last_drop = DROP_SEQUENCE_REGRESSED
                return {"status": STATUS_OK, "dropped": DROP_SEQUENCE_REGRESSED,
                        "state": self._state_locked()}
            age = self._now() - captured_at
            if age > self._max_frame_age_s or age < -self._max_future_drift_s:
                self._last_drop = DROP_STALE_FRAME
                return {"status": STATUS_OK, "dropped": DROP_STALE_FRAME,
                        "state": self._state_locked()}

            self._last_sequence = frame.sequence
            self._valid_frames_total += 1
            self._last_valid_frame_at = self._now()
            self._last_drop = None

            known_ids: set[str] = set()
            unknown_ok = 0
            known_ok = 0
            for face in frame.faces:
                if not face.quality_ok:
                    continue
                if face.person_id is None:
                    unknown_ok += 1
                    continue
                if not isinstance(face.person_id, str) or not face.person_id:
                    unknown_ok += 1
                    continue
                known_ok += 1
                known_ids.add(face.person_id)
                if isinstance(face.name, str) and face.name:
                    self._names[face.person_id] = face.name
            self._last_counts = {
                "faces": len(frame.faces),
                "known": known_ok,
                "unknown": unknown_ok,
            }

            # Prompt-only five-second window: each new matched frame replaces
            # the previous identity set. Empty views do not extend the window;
            # an unknown replacement clears it. Strict presence stays separate.
            if known_ids:
                self._recent_ids = frozenset(known_ids)
                self._recent_at = min(self._now(), captured_at)
            elif unknown_ok:
                self._recent_ids = frozenset()
                self._recent_at = None

            if known_ok == 0:
                # Unknown-only or empty frame revokes any confirmation.
                self._revoke_locked(REASON_UNKNOWN_APPEARED if unknown_ok else REASON_NO_FACE)
                return {"status": STATUS_OK, "dropped": None, "state": self._state_locked()}
            if unknown_ok > 0:
                self._revoke_locked(REASON_UNKNOWN_APPEARED)
                return {"status": STATUS_OK, "dropped": None, "state": self._state_locked()}

            candidate = frozenset(known_ids)
            if candidate == self._streak:
                self._streak_count += 1
            else:
                if self._stage == STAGE_CONFIRMED:
                    self._revoke_locked(REASON_SET_CHANGED)
                self._streak = candidate
                self._streak_count = 1

            if self._streak_count >= self._confirm_frames:
                self._confirmed_ids = frozenset(candidate)
                self._stage = STAGE_CONFIRMED
                self._reason = REASON_CONFIRMED
                self._confirmed_at = self._now()
            elif self._stage != STAGE_CONFIRMED:
                self._stage = STAGE_CONFIRMING
                self._reason = REASON_STREAK_STARTED
            return {"status": STATUS_OK, "dropped": None, "state": self._state_locked()}

    def _revoke_locked(self, reason: str) -> None:
        if self._stage in (STAGE_CONFIRMED, STAGE_CONFIRMING, STAGE_UNCONFIRMED):
            self._stage = STAGE_REVOKED if self._confirmed_ids else STAGE_UNCONFIRMED
        self._reason = reason
        self._last_revoke = reason
        self._confirmed_ids = frozenset()
        self._confirmed_at = None
        self._streak = frozenset()
        self._streak_count = 0

    def tick(self) -> dict[str, Any]:
        """Revoke a stale confirmation when no valid frame arrived in time."""
        with self._lock:
            self._check_timeout_locked()
            return {"status": STATUS_OK, "state": self._state_locked()}

    def _check_timeout_locked(self) -> None:
        if self._stage != STAGE_CONFIRMED:
            return
        last = self._last_valid_frame_at
        if last is None:
            return
        if self._now() - last > self._confirm_timeout_s:
            self._revoke_locked(REASON_STALE_TIMEOUT)

    # --- snapshots -------------------------------------------------------

    def snapshot_state(self, token: str) -> dict[str, Any]:
        """Public status: counts / stage / fixed reasons only."""
        with self._lock:
            self._check_timeout_locked()
            if self._token is None:
                return {"status": STATUS_NO_SESSION, "state": self._state_locked()}
            if token != self._token:
                return {"status": STATUS_SESSION_MISMATCH, "state": self._state_locked()}
            return {"status": STATUS_OK, "state": self._state_locked()}

    def snapshot_context(self, token: str) -> dict[str, Any]:
        """Internal presence context (names/ids allowed; never embeddings).

        This is an independent context area for host prompt assembly.  It
        does not create chat turns.
        """
        with self._lock:
            self._check_timeout_locked()
            if self._token is None:
                return {"status": STATUS_NO_SESSION}
            if token != self._token:
                return {"status": STATUS_SESSION_MISMATCH}
            confirmed_names = {
                person_id: self._names.get(person_id, "")
                for person_id in sorted(self._confirmed_ids)
            }
            return {
                "status": STATUS_OK,
                "context": {
                    "session_token": self._token,
                    "connection_generation": self._connection_generation,
                    "stage": self._stage,
                    "reason": self._reason,
                    "confirmed_person_ids": sorted(self._confirmed_ids),
                    "confirmed_names": confirmed_names,
                    "speaker": SPEAKER_UNKNOWN,
                    "confirmed_at": self._confirmed_at,
                },
            }

    def _expire_recent_locked(self):
        if self._recent_at is not None and self._now() - self._recent_at > 5.0:
            self._recent_ids = frozenset()
            self._recent_at = None

    def snapshot_recent_context(self, token: str) -> dict[str, Any]:
        """Prompt-only latest known people seen within five seconds, not a speaker grant."""
        with self._lock:
            if self._token is None:
                return {"status": STATUS_NO_SESSION}
            if token != self._token:
                return {"status": STATUS_SESSION_MISMATCH}
            self._expire_recent_locked()
            ids = sorted(self._recent_ids)
            return {"status": STATUS_OK, "context": {
                "session_token": self._token,
                "connection_generation": self._connection_generation,
                "stage": STAGE_CONFIRMED if ids else STAGE_UNCONFIRMED,
                "reason": "recent_match" if ids else "no_recent_match",
                "confirmed_person_ids": ids,
                "confirmed_names": {pid: self._names.get(pid, "") for pid in ids},
                "speaker": SPEAKER_UNKNOWN, "confirmed_at": self._recent_at,
                "source": "recent_face_presence", "window_sec": 5.0,
                "age_ms": max(0, int((self._now()-self._recent_at)*1000)) if ids else None,
            }}

    def _state_locked(self) -> dict[str, Any]:
        self._expire_recent_locked()
        return {
            "recent_context": {"people_count": len(self._recent_ids), "window_sec": 5.0,
                "age_ms": max(0, int((self._now()-self._recent_at)*1000)) if self._recent_at is not None else None},
            "stage": self._stage,
            "reason": self._reason,
            "last_revoke": self._last_revoke,
            "counts": {
                "last_faces": self._last_counts["faces"],
                "last_known": self._last_counts["known"],
                "last_unknown": self._last_counts["unknown"],
                "stable_frames": self._streak_count,
                "confirmed_persons": len(self._confirmed_ids),
                "valid_frames_total": self._valid_frames_total,
            },
            "last_drop": self._last_drop,
            "connection_generation": self._connection_generation,
            "session_epoch": self._session_epoch,
        }
