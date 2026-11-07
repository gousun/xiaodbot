"""Guided manual face enrollment state machine (production module).

Flow (per TASK.md / ROOT_SPEC.md):

    manual request (host-side trigger)
      -> collect name
      -> acquire exclusive head ownership
      -> send the EXISTING legal head-center action
      -> wait for a terminal ``done`` receipt matching
         token + request_id + connection_generation
      -> voice-guided poses in fixed order: front / left / right / up / down
      -> each sample must be single-face, fresh, sharp and pose-qualified
      -> ONE transaction saves all angle templates
      -> release head ownership

Every stage has a timeout.  Key press / exit / manual takeover / timeout
can cancel at any point; cancellation stops sampling and releases the
head.  An incomplete enrollment never leaves a valid identity or partial
templates.  This module does NOT silently succeed on "5 photos of the
same pose": pose gates require the requested head orientation.

The head/voice/frame capabilities are injected ports so the module can
be driven by the real device link later (``action_model`` / ``device_link``
are read-only references; this module invents no firmware fields — the
center action is a standard validated keyframe spec and the receipt
contract is request_id/token/connection_generation + terminal status).

Real pose/quality thresholds still require user calibration; defaults are
engineering placeholders and are marked as such everywhere.

Stdlib only (plus sibling ``face_registry``).  Import has no side effects.
"""

from __future__ import annotations

import threading
import time
import uuid
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Protocol

from face_registry import (
    DEFAULT_MODEL_ID,
    EnrollmentSample,
    RegistryError,
    cosine_similarity,
    validate_embedding,
    validate_name,
)

# --- fixed states ---------------------------------------------------------

STATE_IDLE = "idle"
STATE_COLLECTING_NAME = "collecting_name"
STATE_ACQUIRING_HEAD = "acquiring_head"
STATE_WAITING_CENTER = "waiting_center"
STATE_GUIDING = "guiding"
STATE_SAVING = "saving"
STATE_RELEASING = "releasing"
STATE_DONE = "done"
STATE_CANCELLED = "cancelled"

TERMINAL_STATES = (STATE_DONE, STATE_CANCELLED)

# --- fixed cancel/finish reasons -----------------------------------------

REASON_NONE = "none"
REASON_COMPLETED = "completed"
REASON_USER_CANCEL = "user_cancel"
REASON_USER_EXIT = "user_exit"
REASON_MANUAL_TAKEOVER = "manual_takeover"
REASON_TIMEOUT_NAME = "timeout_name"
REASON_TIMEOUT_CENTER = "timeout_center"
REASON_TIMEOUT_POSE = "timeout_pose"
REASON_TIMEOUT_TOTAL = "timeout_total"
REASON_HEAD_BUSY = "head_busy"
REASON_HEAD_ERROR = "head_error"
REASON_HEAD_RELEASE_ERROR = "head_release_error"
REASON_HEAD_RELEASE_FAULT = "head_release_fault"
REASON_CENTER_RECEIPT_ERROR = "center_receipt_error"
REASON_VOICE_ERROR = "voice_error"
REASON_SAVE_FAILED = "save_failed"
REASON_ALREADY_RUNNING = "already_running"
REASON_CLEANUP_PENDING = "cleanup_pending"

# --- pose schedule --------------------------------------------------------

POSE_FRONT = "front"
POSE_LEFT = "left"
POSE_RIGHT = "right"
POSE_UP = "up"
POSE_DOWN = "down"
POSE_SEQUENCE: tuple[str, ...] = (POSE_FRONT, POSE_LEFT, POSE_RIGHT, POSE_UP, POSE_DOWN)

DEFAULT_POSE_PROMPTS: dict[str, str] = {
    POSE_FRONT: "请看镜头",
    POSE_LEFT: "请慢慢向左转头",
    POSE_RIGHT: "请慢慢向右转头",
    POSE_UP: "请慢慢抬头",
    POSE_DOWN: "请慢慢低头",
}

MAX_PROMPT_LEN = 200


@dataclass(frozen=True)
class PoseThresholds:
    """Pose/quality gates.  NOT calibrated — pending user acceptance."""

    max_abs_yaw_front: float = 15.0
    max_abs_pitch_front: float = 15.0
    min_yaw_left: float = 15.0
    min_yaw_right: float = 15.0
    min_pitch_up: float = 15.0
    min_pitch_down: float = 15.0
    min_blur: float = 0.1
    min_det_score: float = 0.5
    max_frame_age_s: float = 2.0
    calibrated: bool = False


@dataclass(frozen=True)
class EnrollmentConfig:
    name_timeout_s: float = 60.0
    acquire_timeout_s: float = 5.0
    center_timeout_s: float = 10.0
    pose_timeout_s: float = 20.0
    total_timeout_s: float = 120.0
    poses: tuple[str, ...] = POSE_SEQUENCE
    pose_prompts: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_POSE_PROMPTS))
    thresholds: PoseThresholds = field(default_factory=PoseThresholds)
    samples_per_pose: int = 1
    # Minimum cosine similarity between a candidate sample and the
    # already-collected templates of this enrollment (identity consistency
    # across angles).  Engineering default, NOT calibrated on real faces.
    cross_angle_min_similarity: float = 0.4
    # Bounded head-release retries before a visible fault is raised.
    release_max_attempts: int = 3


@dataclass(frozen=True)
class EnrollmentFrame:
    """One candidate frame from the (session-fenced) frame pipeline.

    ``session_token`` is the PC-generated non-secret session fence UUID
    (NOT an auth credential).  Frames whose token does not match the
    enrollment's token are rejected even when the connection generation
    matches — an old session's cached frames can never leak into a new
    enrollment.
    """

    sequence: int
    captured_at: float
    session_token: str
    connection_generation: int
    face_count: int
    det_score: float
    blur_score: float
    pose_roll: float
    pose_pitch: float
    pose_yaw: float
    embedding: tuple[float, ...] | None = None


@dataclass(frozen=True)
class TerminalReceipt:
    """Device-side action receipt; must match token/request_id/generation."""

    request_id: str
    session_token: str
    connection_generation: int
    status: str  # "done" | "cancelled" | "error"
    detail: str = ""


@dataclass(frozen=True)
class EnrollmentResult:
    status: str  # "done" | "cancelled"
    reason: str
    person_id: str | None
    name: str | None
    saved: bool
    angles_saved: tuple[str, ...]
    head_owned: bool
    head_released: bool
    cleanup_pending: bool = False
    head_release_fault: bool = False
    release_attempts: int = 0


class HeadBusyError(Exception):
    """Raised by HeadControllerPort.acquire when the head is taken."""


class HeadControllerPort(Protocol):
    def acquire(self, *, session_token: str, connection_generation: int,
                request_id: str) -> None: ...

    def send_center_action(self, *, session_token: str, connection_generation: int,
                           request_id: str, action: dict[str, Any]) -> None: ...

    def poll_terminal(self) -> TerminalReceipt | None: ...

    def release(self, *, session_token: str, connection_generation: int) -> None: ...


class VoicePort(Protocol):
    def say(self, text: str) -> None:
        """Play one guidance prompt.

        Contract: returning from ``say`` means the prompt has FINISHED
        playing (or a matching playback-completion receipt arrived).  A
        mere "queued" acknowledgement is not enough — the FSM timestamps
        pose eligibility from this return and only accepts frames
        captured afterwards.
        """


class FrameSourcePort(Protocol):
    def latest(self) -> EnrollmentFrame | None: ...


# --- legal head-center action (standard keyframe spec) --------------------

def default_center_action() -> dict[str, Any]:
    """Existing legal head-center action (head joints to neutral 90).

    Shape follows the project's action spec (name/label/duration_ms/loop/
    keyframes with t+joints).  The host must still run it through its own
    action validator before dispatching to the device.
    """
    return {
        "name": "head_center",
        "label": "head center",
        "duration_ms": 800,
        "loop": False,
        "keyframes": [
            {"t": 0, "joints": {"head_lift": 90, "head_yaw": 90}},
            {"t": 800, "joints": {"head_lift": 90, "head_yaw": 90}},
        ],
    }


_KNOWN_JOINTS = frozenset(
    {
        "left_arm_abduct",
        "left_arm_lift",
        "right_arm_abduct",
        "right_arm_lift",
        "head_lift",
        "head_yaw",
    }
)
_KNOWN_TRACKS = frozenset({"linear", "turn"})


def validate_action_spec(spec: Any) -> list[str]:
    """Local mirror of the project action-model validation rules.

    Kept local so production modules never import the read-only
    reference tree.  The host re-validates with the real validator.
    """
    if not isinstance(spec, dict):
        return ["spec must be an object"]
    errors: list[str] = []
    name = spec.get("name")
    if not isinstance(name, str) or not name.strip():
        errors.append("name must be a non-empty string")
    duration = spec.get("duration_ms")
    if isinstance(duration, bool) or not isinstance(duration, int) or duration <= 0:
        errors.append("duration_ms must be a positive integer")
    if "loop" in spec and spec.get("loop") is not None and not isinstance(spec.get("loop"), bool):
        errors.append("loop must be a boolean")
    keyframes = spec.get("keyframes")
    if not isinstance(keyframes, list) or not keyframes:
        errors.append("keyframes must be a non-empty list")
        return errors
    if len(keyframes) > 32:
        errors.append("keyframes must not exceed 32 entries")
    prev_t: int | None = None
    for index, frame in enumerate(keyframes):
        where = f"keyframes[{index}]"
        if not isinstance(frame, dict):
            errors.append(f"{where} must be an object")
            continue
        t = frame.get("t")
        if isinstance(t, bool) or not isinstance(t, int) or t < 0:
            errors.append(f"{where}.t must be a non-negative integer")
        else:
            if prev_t is not None and t <= prev_t:
                errors.append(f"{where}.t must be strictly increasing")
            if isinstance(duration, int) and not isinstance(duration, bool) and duration > 0 and t > duration:
                errors.append(f"{where}.t exceeds duration_ms")
            prev_t = t
        joints = frame.get("joints", {})
        if not isinstance(joints, dict):
            errors.append(f"{where}.joints must be an object")
        else:
            for joint, angle in joints.items():
                if joint not in _KNOWN_JOINTS:
                    errors.append(f"{where}: unknown joint {joint!r}")
                elif isinstance(angle, bool) or not isinstance(angle, (int, float)) or not 0 <= angle <= 180:
                    errors.append(f"{where}.{joint} must be 0..180")
        tracks = frame.get("tracks", {})
        if not isinstance(tracks, dict):
            errors.append(f"{where}.tracks must be an object")
        else:
            for track, value in tracks.items():
                if track not in _KNOWN_TRACKS:
                    errors.append(f"{where}: unknown track {track!r}")
                elif isinstance(value, bool) or not isinstance(value, (int, float)) or not -1.0 <= value <= 1.0:
                    errors.append(f"{where}.{track} must be -1..1")
    return errors


def pose_matches(pose: str, frame: EnrollmentFrame, thresholds: PoseThresholds) -> bool:
    yaw = frame.pose_yaw
    pitch = frame.pose_pitch
    if pose == POSE_FRONT:
        return abs(yaw) <= thresholds.max_abs_yaw_front and abs(pitch) <= thresholds.max_abs_pitch_front
    if pose == POSE_LEFT:
        return yaw >= thresholds.min_yaw_left
    if pose == POSE_RIGHT:
        return yaw <= -thresholds.min_yaw_right
    if pose == POSE_UP:
        return pitch >= thresholds.min_pitch_up
    if pose == POSE_DOWN:
        return pitch <= -thresholds.min_pitch_down
    return False


def frame_quality_ok(frame: EnrollmentFrame, thresholds: PoseThresholds) -> bool:
    return frame.blur_score >= thresholds.min_blur and frame.det_score >= thresholds.min_det_score


class FaceEnrollment:
    """Manual enrollment FSM with injected head/voice/frame capabilities."""

    def __init__(
        self,
        registry: Any,
        head: HeadControllerPort,
        voice: VoicePort,
        frame_source: FrameSourcePort,
        *,
        config: EnrollmentConfig | None = None,
        now_fn: Callable[[], float] = time.time,
        request_id_factory: Callable[[], str] | None = None,
        takeover_check: Callable[[], bool] | None = None,
        async_voice: NonBlockingVoicePort | None = None,
        registration_details: dict[str, Any] | None = None,
    ) -> None:
        self._registry = registry
        self._registration_details = dict(registration_details) if registration_details else None
        self._head = head
        self._voice = voice
        self._async_voice = async_voice
        self._pose_prompt_id: str | None = None
        self._frame_source = frame_source
        self._config = config or EnrollmentConfig()
        self._now = now_fn
        self._request_id_factory = request_id_factory or (lambda: uuid.uuid4().hex[:16])
        self._takeover_check = takeover_check
        self._lock = threading.RLock()
        self._reset()

    # --- state -----------------------------------------------------------

    def _reset(self) -> None:
        # (async prompt bookkeeping is cleared here so a new run can never
        # inherit a previous prompt id)
        self._pose_prompt_id = None
        self._state = STATE_IDLE
        self._reason = REASON_NONE
        self._session_token: str | None = None
        self._connection_generation: int | None = None
        self._name: str | None = None
        self._started_at = 0.0
        self._stage_entered_at = 0.0
        self._pose_index = 0
        self._pose_started_at = 0.0
        self._pose_prompt_done_at = 0.0
        self._pose_seq_baseline = -1
        self._frame_seq_highwater = -1
        self._samples: dict[str, list[EnrollmentSample]] = {pose: [] for pose in self._config.poses}
        self._head_owned = False
        self._head_released = False
        self._head_owner_token: str | None = None
        self._head_owner_generation: int | None = None
        self._release_pending = False
        self._release_attempts = 0
        self._release_fault = False
        self._center_sent = False
        self._center_error = None
        self._guide_error = None
        self._sample_check = {"reason": "waiting_for_prompt"}
        self._center_request_id: str | None = None
        self._acquire_request_id: str | None = None
        self._person_id: str | None = None
        self._last_frame_sequence = -1
        self._voice_prompts_sent: set[str] = set()

    def start(self, *, session_token: str, connection_generation: int) -> str:
        with self._lock:
            if self._state not in (STATE_IDLE, STATE_DONE, STATE_CANCELLED):
                return REASON_ALREADY_RUNNING
            # A previous run that still owns the head (or has a pending/
            # faulted release) must finish cleanup first — a new enrollment
            # can never preempt the previous owner.
            if self._head_owned or self._release_pending or self._release_fault:
                return REASON_CLEANUP_PENDING
            self._reset()
            self._session_token = session_token
            self._connection_generation = connection_generation
            self._state = STATE_COLLECTING_NAME
            self._started_at = self._now()
            self._stage_entered_at = self._started_at
            return "started"

    def submit_name(self, name: Any) -> str:
        with self._lock:
            if self._state != STATE_COLLECTING_NAME:
                return "ignored"
            try:
                cleaned = validate_name(name)
            except RegistryError:
                return "invalid_name"
            self._name = cleaned
            return "accepted"

    def cancel(self, reason: str = REASON_USER_CANCEL) -> EnrollmentResult:
        say_id: str | None = None
        with self._lock:
            say_id = self._pose_prompt_id
            self._pose_prompt_id = None
            result = self._cancel_locked(reason)
        # Interrupting playback is a host I/O: never do it under the lock.
        if say_id is not None and self._async_voice is not None:
            try:
                self._async_voice.cancel_say(say_id)
            except Exception:
                pass
        return result

    def _cancel_locked(self, reason: str) -> EnrollmentResult:
        if self._state in TERMINAL_STATES:
            return self._result_locked()
        if self._state == STATE_IDLE:
            return self._result_locked()
        self._reason = reason
        self._state = STATE_CANCELLED
        self._request_release_locked()
        self._release_step_locked()
        return self._result_locked()

    def _request_release_locked(self) -> None:
        if self._head_owned:
            self._release_pending = True

    def _release_step_locked(self) -> str:
        """One bounded release attempt.  Returns 'released'|'retry'|'fault'|'idle'.

        Ownership semantics: the head stays owned until a release is
        CONFIRMED.  A failing release never drops ownership and never
        lets a new enrollment preempt; the fault stays visible.
        """
        if not self._release_pending:
            return "idle"
        if self._release_fault:
            return "fault"
        max_attempts = max(1, int(self._config.release_max_attempts))
        if self._release_attempts >= max_attempts:
            self._release_fault = True
            self._release_pending = True
            return "fault"
        self._release_attempts += 1
        try:
            # Always release under the ORIGINAL owner identity — never
            # another session's token/generation.
            self._head.release(
                session_token=self._head_owner_token or "",
                connection_generation=(
                    self._head_owner_generation
                    if self._head_owner_generation is not None
                    else -1
                ),
            )
        except Exception:
            if self._release_attempts >= max_attempts:
                self._release_fault = True
                self._release_pending = True
                return "fault"
            return "retry"
        self._head_released = True
        self._head_owned = False
        self._release_pending = False
        self._release_fault = False
        return "released"

    def tick(self) -> dict[str, Any]:
        with self._lock:
            if self._state in TERMINAL_STATES:
                # Cleanup runs even after a terminal state: a failed head
                # release keeps retrying (bounded) instead of being dropped.
                if self._release_pending and not self._release_fault:
                    self._release_step_locked()
                return self.state()
            now = self._now()
            if now - self._started_at > self._config.total_timeout_s:
                self._cancel_locked(REASON_TIMEOUT_TOTAL)
                return self.state()
            if self._takeover_check is not None:
                try:
                    taken = bool(self._takeover_check())
                except Exception:
                    taken = False
                if taken:
                    self._cancel_locked(REASON_MANUAL_TAKEOVER)
                    return self.state()
            if self._state == STATE_COLLECTING_NAME:
                self._tick_collect_name(now)
            elif self._state == STATE_ACQUIRING_HEAD:
                self._tick_acquire_head()
            elif self._state == STATE_WAITING_CENTER:
                self._tick_waiting_center(now)
            elif self._state == STATE_GUIDING:
                self._tick_guiding(now)
            elif self._state == STATE_SAVING:
                self._tick_saving()
            elif self._state == STATE_RELEASING:
                self._tick_releasing()
            return self.state()

    # --- stage handlers --------------------------------------------------

    def _tick_collect_name(self, now: float) -> None:
        if self._name is not None:
            self._state = STATE_ACQUIRING_HEAD
            self._stage_entered_at = now
            self._acquire_request_id = self._request_id_factory()
            return
        if now - self._stage_entered_at > self._config.name_timeout_s:
            self._cancel_locked(REASON_TIMEOUT_NAME)

    def _tick_acquire_head(self) -> None:
        try:
            self._head.acquire(
                session_token=self._session_token or "",
                connection_generation=self._connection_generation
                if self._connection_generation is not None
                else -1,
                request_id=self._acquire_request_id or self._request_id_factory(),
            )
        except HeadBusyError:
            self._cancel_locked(REASON_HEAD_BUSY)
            return
        except Exception:
            self._cancel_locked(REASON_HEAD_ERROR)
            return
        self._head_owned = True
        self._head_released = False
        self._release_pending = False
        self._release_attempts = 0
        self._release_fault = False
        # Remember the owner identity for every later release call.
        self._head_owner_token = self._session_token
        self._head_owner_generation = self._connection_generation
        self._state = STATE_WAITING_CENTER
        self._stage_entered_at = self._now()
        self._center_request_id = self._request_id_factory()
        self._center_sent = False

    def _tick_waiting_center(self, now: float) -> None:
        if not self._center_sent:
            action = default_center_action()
            errors = validate_action_spec(action)
            if errors:
                self._cancel_locked(REASON_CENTER_RECEIPT_ERROR)
                return
            try:
                self._head.send_center_action(
                    session_token=self._session_token or "",
                    connection_generation=self._connection_generation
                    if self._connection_generation is not None
                    else -1,
                    request_id=self._center_request_id or "",
                    action=action,
                )
            except Exception:
                self._center_error = "dispatch_rejected"
                self._cancel_locked(REASON_CENTER_RECEIPT_ERROR)
                return
            self._center_sent = True

        while True:
            receipt = self._head.poll_terminal()
            if receipt is None:
                break
            if not self._receipt_matches(receipt):
                # Wrong receipts (other request/token/generation) are
                # ignored; sampling can never start on a wrong receipt.
                continue
            if receipt.status == "done":
                self._state = STATE_GUIDING
                self._pose_index = 0
                if not self._begin_pose(self._config.poses[0]):
                    self._cancel_locked(REASON_VOICE_ERROR)
                return
            detail = receipt.detail
            self._center_error = detail if isinstance(detail, str) and (
                re.fullmatch(r"ESP_ERR_[A-Z0-9_]{1,48}", detail) or detail in (
                    "terminal_timeout", "disconnected", "cancelled")) else "device_rejected"
            self._cancel_locked(REASON_CENTER_RECEIPT_ERROR)
            return

        if now - self._stage_entered_at > self._config.center_timeout_s:
            self._cancel_locked(REASON_TIMEOUT_CENTER)

    def _receipt_matches(self, receipt: TerminalReceipt) -> bool:
        return (
            isinstance(receipt, TerminalReceipt)
            and receipt.request_id == self._center_request_id
            and receipt.session_token == self._session_token
            and receipt.connection_generation == self._connection_generation
        )

    def _begin_pose(self, pose: str) -> bool:
        """Start the pose prompt without blocking the state lock.

        With ``async_voice`` the prompt is only *begun* here; the FSM advances
        when ``poll_say`` reports completion, and the eligibility baseline is
        recorded at that moment (frames captured while the prompt is still
        playing are never eligible). Without it the legacy blocking
        ``VoicePort.say`` contract is kept unchanged.
        """
        if self._async_voice is not None:
            prompt = self._config.pose_prompts.get(pose, "")
            text = prompt[:MAX_PROMPT_LEN] if isinstance(prompt, str) else ""
            try:
                say_id = self._async_voice.begin_say(
                    text,
                    session_token=self._session_token or "",
                    connection_generation=(
                        self._connection_generation
                        if isinstance(self._connection_generation, int)
                        else -1),
                    epoch=self._pose_index,
                )
            except Exception:
                return False
            if not isinstance(say_id, str) or not say_id:
                self._guide_error = "begin_rejected"
                return False
            self._pose_prompt_id = say_id
            self._pose_started_at = self._now()
            return True
        if not self._say_for(pose):
            return False
        now = self._now()
        self._pose_started_at = now
        self._pose_prompt_done_at = now
        self._pose_seq_baseline = self._frame_seq_highwater
        return True

    def _advance_prompt(self, pose: str, now: float) -> str:
        """Poll an async prompt: 'pending' | 'done' | 'failed'."""
        say_id = self._pose_prompt_id
        if say_id is None:
            return "done"
        try:
            status = self._async_voice.poll_say(say_id)
        except Exception:
            status = "failed"
        if status in ("pending", "queued", "playing"):
            return "pending"
        if status == "done":
            self._pose_prompt_id = None
            self._pose_prompt_done_at = now
            self._pose_seq_baseline = self._frame_seq_highwater
            self._voice_prompts_sent.add(pose)
            return "done"
        self._pose_prompt_id = None
        self._guide_error = "playback_failed"
        return "failed"

    def _tick_guiding(self, now: float) -> None:
        poses = self._config.poses
        if self._pose_index >= len(poses):
            self._state = STATE_SAVING
            self._stage_entered_at = now
            return
        pose = poses[self._pose_index]
        if pose not in self._voice_prompts_sent:
            if self._pose_prompt_id is None:
                if not self._begin_pose(pose):
                    self._cancel_locked(REASON_VOICE_ERROR)
                    return
            status = self._advance_prompt(pose, now)
            if status == "failed":
                self._cancel_locked(REASON_VOICE_ERROR)
                return
            if status == "pending":
                # The prompt is still playing: never sample against it, but
                # keep the pose timeout honest.
                if now - self._pose_started_at > self._config.pose_timeout_s:
                    self._cancel_locked(REASON_TIMEOUT_POSE)
                return
        if now - self._pose_started_at > self._config.pose_timeout_s:
            self._cancel_locked(REASON_TIMEOUT_POSE)
            return
        frame = self._frame_source.latest()
        if frame is None:
            self._sample_check = {"reason": "no_worker_frame"}
            return
        # Seen-seq highwater updates for EVERY examined frame so the next
        # pose's baseline excludes everything already observed.
        if isinstance(frame, EnrollmentFrame) and isinstance(frame.sequence, int):
            self._frame_seq_highwater = max(self._frame_seq_highwater, frame.sequence)
        if not self._accept_frame(frame, pose):
            return
        samples = self._samples[pose]
        samples.append(
            EnrollmentSample(
                angle=pose,
                embedding=frame.embedding if frame.embedding is not None else (),
                captured_at=frame.captured_at,
                model_id=str(getattr(self._registry, "model_id", DEFAULT_MODEL_ID)),
            )
        )
        self._last_frame_sequence = frame.sequence
        if len(samples) >= self._config.samples_per_pose:
            self._pose_index += 1
            if self._pose_index < len(poses):
                if not self._begin_pose(poses[self._pose_index]):
                    self._cancel_locked(REASON_VOICE_ERROR)
            else:
                self._state = STATE_SAVING
                self._stage_entered_at = now

    def _accept_frame(self, frame: EnrollmentFrame, pose: str) -> bool:
        self._sample_check = {"reason": "checking"}
        if isinstance(frame, EnrollmentFrame):
            self._sample_check.update(sequence=frame.sequence,face_count=frame.face_count,
                det_score=frame.det_score,blur_score=frame.blur_score,pitch=frame.pose_pitch,yaw=frame.pose_yaw,
                age_ms=round((self._now()-frame.captured_at)*1000) if isinstance(frame.captured_at,(int,float)) else None)
        if not isinstance(frame, EnrollmentFrame):
            self._sample_check["reason"] = 'invalid_frame'
            return False
        # Session fence: the frame must belong to THIS enrollment's
        # PC-generated session token, even when the connection generation
        # happens to match an old session.
        if frame.session_token != self._session_token:
            self._sample_check["reason"] = 'wrong_session'
            return False
        if frame.sequence <= self._last_frame_sequence:
            self._sample_check["reason"] = 'already_sampled'
            return False
        if frame.sequence <= self._pose_seq_baseline:
            self._sample_check["reason"] = 'before_pose_sequence'
            return False
        if frame.connection_generation != self._connection_generation:
            self._sample_check["reason"] = 'wrong_connection'
            return False
        captured_at = frame.captured_at
        if isinstance(captured_at, bool) or not isinstance(captured_at, (int, float)):
            self._sample_check["reason"] = 'invalid_time'
            return False
        # Stage attribution: the frame must have been captured STRICTLY
        # after this pose's prompt finished playing.  Pre-center / pre-guide
        # cached frames are never eligible; max_age alone is NOT used as a
        # proxy for stage attribution.
        if captured_at <= self._pose_prompt_done_at:
            self._sample_check["reason"] = 'before_prompt_finished'
            return False
        age = self._now() - float(captured_at)
        thresholds = self._config.thresholds
        if age > thresholds.max_frame_age_s or age < -1.0:
            self._sample_check["reason"] = 'stale_frame'
            return False
        if frame.face_count != 1:
            self._sample_check["reason"] = 'not_single_face'
            return False
        if not frame_quality_ok(frame, thresholds):
            self._sample_check["reason"] = 'quality_below_threshold'
            return False
        if not pose_matches(pose, frame, thresholds):
            self._sample_check["reason"] = 'pose_mismatch'
            return False
        if frame.embedding is None:
            self._sample_check["reason"] = 'features_missing'
            return False
        try:
            values, _ = validate_embedding(frame.embedding)
        except RegistryError:
            self._sample_check["reason"] = 'features_invalid'
            return False
        # Cross-angle identity consistency: the candidate must match the
        # already-collected templates of THIS enrollment (same person),
        # otherwise a different person's single face would mix into one
        # identity.  Threshold is configurable and NOT calibrated.
        reference_embeddings = [
            sample.embedding
            for angle in self._config.poses
            for sample in self._samples.get(angle, ())
        ]
        if reference_embeddings:
            min_similarity = float(self._config.cross_angle_min_similarity)
            for reference in reference_embeddings:
                similarity = cosine_similarity(values, tuple(reference))
                if similarity < min_similarity:
                    self._sample_check["reason"] = 'identity_mismatch'
                    return False
        self._sample_check["reason"] = "accepted"
        return True

    def _tick_saving(self) -> None:
        samples: list[EnrollmentSample] = []
        for pose in self._config.poses:
            samples.extend(self._samples.get(pose, ()))
        try:
            details = self._registration_details
            person_id = self._registry.enroll_person(self._name, samples, **(
                {"relationship": details["relationship"], "role": details["role"]} if details else {}))
        except RegistryError:
            self._cancel_locked(REASON_SAVE_FAILED)
            return
        except Exception:
            self._cancel_locked(REASON_SAVE_FAILED)
            return
        self._person_id = person_id
        self._state = STATE_RELEASING
        self._stage_entered_at = self._now()

    def _tick_releasing(self) -> None:
        self._request_release_locked()
        status = self._release_step_locked()
        if status == "released":
            self._reason = REASON_COMPLETED
            self._state = STATE_DONE
            return
        if status == "fault":
            # The enrollment work finished but the head release failed
            # after bounded retries: report the fault instead of claiming
            # a clean release.  Ownership is kept visible for cleanup.
            self._reason = REASON_HEAD_RELEASE_FAULT
            self._state = STATE_DONE
            return
        if status == "idle":
            # No head was ever owned; nothing to release.
            self._reason = REASON_COMPLETED
            self._state = STATE_DONE
            return
        # 'retry': stay in RELEASING; the next tick retries (bounded).

    # --- helpers ---------------------------------------------------------

    def _say_for(self, pose: str) -> bool:
        prompt = self._config.pose_prompts.get(pose, "")
        if not isinstance(prompt, str):
            return True
        text = prompt[:MAX_PROMPT_LEN]
        try:
            self._voice.say(text)
        except Exception:
            return False
        self._voice_prompts_sent.add(pose)
        return True

    def _result_locked(self) -> EnrollmentResult:
        saved = self._state == STATE_DONE and self._person_id is not None
        angles = tuple(
            pose
            for pose in self._config.poses
            if self._samples.get(pose)
        )
        return EnrollmentResult(
            status=self._state,
            reason=self._reason,
            person_id=self._person_id if saved else None,
            name=self._name if saved else None,
            saved=saved,
            angles_saved=angles if saved else tuple(),
            head_owned=self._head_owned,
            head_released=self._head_released,
            cleanup_pending=self._release_pending and not self._head_released,
            head_release_fault=self._release_fault,
            release_attempts=self._release_attempts,
        )

    def result(self) -> EnrollmentResult:
        with self._lock:
            return self._result_locked()

    def state(self) -> dict[str, Any]:
        with self._lock:
            poses = self._config.poses
            current_pose = (
                poses[self._pose_index]
                if self._state == STATE_GUIDING and self._pose_index < len(poses)
                else None
            )
            return {
                "state": self._state,
                "reason": self._reason,
                "pose": current_pose,
                "pose_index": self._pose_index,
                "center_error": self._center_error,
                "guide_error": self._guide_error,
                "sample_check": dict(self._sample_check),
                "sampled_angles": [
                    pose for pose in poses if self._samples.get(pose)
                ],
                "head_owned": self._head_owned,
                "head_released": self._head_released,
                "cleanup_pending": self._release_pending and not self._head_released,
                "head_release_fault": self._release_fault,
                "release_attempts": self._release_attempts,
                "has_name": self._name is not None,
                "person_id": self._person_id,
                "elapsed_s": round(max(0.0, self._now() - self._started_at), 3),
            }

