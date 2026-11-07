"""Host-side ports used by the final agent runtime.

These adapters sit between the coordinator and the production transports:

* ``HeadActionPort`` dispatches the *existing legal action schema* (center /
  release) through an injectable action dispatcher and waits for a real
  terminal receipt — it never fabricates an ACK and never bypasses the
  deterministic validator upstream of the dispatcher. Releasing the head means
  giving up the host-side exclusive ownership; it only sends a firmware action
  when the host supplies a *validated* release spec (there is no invented
  firmware op).
* ``SerialVoicePort`` implements the non-blocking voice contract used by the
  enrollment FSM, backed by whatever serial playback owner the host provides
  (DeviceVoice's guided-prompt slot in production). ``done`` only ever means a
  real playback completion receipt for that exact job.
* ``EnrollmentFrameSink`` converts the *same* face-worker inference results
  used for presence into enrollment frames, so recognition and enrollment
  never run the model twice on one image.
"""
from __future__ import annotations

import math
import threading
import time
import uuid
from typing import Any, Callable, Protocol

from face_enrollment import EnrollmentFrame, TerminalReceipt

__all__ = [
    "ActionDispatcher",
    "EnrollmentFrameSink",
    "HeadActionPort",
    "SerialVoicePort",
    "map_action_angles",
    "serial_voice_from_speaker",
]

CENTER_ACTION = "head_center"
RELEASE_ACTION = "head_release"
# Same hardware bound DeviceLink enforces before it queues an action.
MAX_ACTION_DURATION_MS = 10000
MAX_ACTION_KEYFRAMES = 32
# Joints whose stored hardware angle is the mirror of the logical angle.
REVERSED_JOINTS = frozenset({
    "left_arm_abduct", "left_arm_lift", "right_arm_abduct", "right_arm_lift",
    "head_lift", "head_yaw",
})


class ActionDispatcher(Protocol):
    """Host-provided action transport (the existing validated path)."""

    def dispatch(self, action: dict[str, Any]) -> str | None: ...
    def poll_terminal(self, request_id: str) -> dict[str, Any] | None: ...
    def cancel(self, request_id: str) -> None: ...


def map_action_angles(action: dict[str, Any]) -> dict[str, Any]:
    """Mirror of DeviceLink's logical->hardware angle mapping.

    Kept local so the coordinator never imports the production module, but the
    rule is identical: every keyframe joint angle is flipped 180-a within the
    legal 0..180 range. Nothing else is rewritten.
    """
    mapped = dict(action)
    frames = action.get("keyframes")
    if isinstance(frames, list):
        mapped_frames = []
        for frame in frames:
            if not isinstance(frame, dict):
                mapped_frames.append(frame)
                continue
            mapped_frame = dict(frame)
            joints = frame.get("joints")
            if isinstance(joints, dict):
                mapped_joints = dict(joints)
                for name in REVERSED_JOINTS.intersection(mapped_joints):
                    angle = mapped_joints[name]
                    if (isinstance(angle, (int, float))
                            and not isinstance(angle, bool)
                            and 0 <= angle <= 180 and math.isfinite(angle)):
                        mapped_joints[name] = 180 - angle
                mapped_frame["joints"] = mapped_joints
            mapped_frames.append(mapped_frame)
        mapped["keyframes"] = mapped_frames
    return mapped


class HeadActionPort:
    """HeadControllerPort over the legal action dispatcher.

    Ownership is explicit: once acquired, only the same (token, generation)
    may release. A failed release keeps ownership and reports the failure
    instead of pretending the head is free.
    """

    def __init__(self, dispatcher: ActionDispatcher, *,
                 release_action: dict[str, Any] | None = None,
                 now_fn: Callable[[], float] = time.monotonic) -> None:
        self._dispatcher = dispatcher
        self._release_action = dict(release_action) if isinstance(release_action, dict) else None
        self._now = now_fn
        self._lock = threading.RLock()
        self._owned: tuple[str, int] | None = None
        self._center_request: tuple[str, str, int] | None = None
        self._acquire_request_id: str | None = None
        self._last_terminal: TerminalReceipt | None = None
        self._release_failures = 0

    # ---- HeadControllerPort -------------------------------------------

    def acquire(self, *, session_token: str, connection_generation: int,
                request_id: str | None = None) -> None:
        with self._lock:
            current = self._owned
        if current is not None and current != (session_token, connection_generation):
            raise RuntimeError("head owned by another session")
        with self._lock:
            self._owned = (session_token, connection_generation)
            self._acquire_request_id = request_id

    def send_center_action(self, *, session_token: str, connection_generation: int,
                           request_id: str, action: dict[str, Any] | None = None) -> None:
        with self._lock:
            if self._owned != (session_token, connection_generation):
                raise RuntimeError("head not owned by this session")
        # The FSM hands over its own validated action spec; forward it verbatim
        # with the ownership fields, never silently substitute a different one.
        payload = dict(action) if isinstance(action, dict) else {"action": CENTER_ACTION}
        duration = payload.get("duration_ms")
        frames = payload.get("keyframes")
        if (isinstance(duration, bool) or not isinstance(duration, int)
                or not 0 < duration <= MAX_ACTION_DURATION_MS):
            raise RuntimeError("action duration out of bounds")
        if not isinstance(frames, list) or not 1 <= len(frames) <= MAX_ACTION_KEYFRAMES:
            raise RuntimeError("action keyframes out of bounds")
        payload.update({
            "type": "action",
            "request_id": request_id,
            "session_token": session_token,
            "connection_generation": connection_generation,
        })
        dispatched = self._dispatcher.dispatch(payload)
        if not isinstance(dispatched, str) or not dispatched:
            raise RuntimeError("action dispatch rejected")
        with self._lock:
            self._center_request = (dispatched, session_token, connection_generation)

    def poll_terminal(self) -> TerminalReceipt | None:
        with self._lock:
            request = self._center_request
        if request is None:
            return None
        request_id, token, generation = request
        raw = self._dispatcher.poll_terminal(request_id)
        if not isinstance(raw, dict):
            return None
        receipt = TerminalReceipt(
            request_id=str(raw.get("request_id", request_id)),
            session_token=str(raw.get("session_token", "")),
            connection_generation=int(raw.get("connection_generation", -1)),
            status=str(raw.get("status", "error")),
            detail=str(raw.get("detail", ""))[:120],
        )
        with self._lock:
            if (receipt.request_id == request_id and token == receipt.session_token
                    and generation == receipt.connection_generation):
                self._last_terminal = receipt
                if receipt.status == "done":
                    self._center_request = None
                elif receipt.status in ("error", "cancelled"):
                    # A failed center action is terminal too: stop polling it,
                    # the FSM cancels the run instead of guiding from a pose
                    # that was never reached.
                    self._center_request = None
        return receipt

    def release(self, *, session_token: str, connection_generation: int) -> None:
        """Give up the host-side exclusive head ownership.

        The head was already brought to neutral by its own validated action, so
        releasing *ownership* never invents a firmware operation. When the host
        supplies an explicit, validated release spec the same dispatcher path is
        used and a rejected dispatch keeps ownership (never "pretend free").
        """
        with self._lock:
            if self._owned is None:
                return
            if self._owned != (session_token, connection_generation):
                raise RuntimeError("refusing to release another owner's head")
            release_action = self._release_action
        if release_action is not None:
            payload = dict(release_action)
            payload.update({
                "type": "action",
                "request_id": "release-" + uuid.uuid4().hex[:12],
                "session_token": session_token,
                "connection_generation": connection_generation,
            })
            dispatched = self._dispatcher.dispatch(payload)
            if not isinstance(dispatched, str) or not dispatched:
                with self._lock:
                    self._release_failures += 1
                raise RuntimeError("release dispatch rejected")
        with self._lock:
            self._owned = None
            self._center_request = None
            self._release_failures = 0

    # ---- introspection -------------------------------------------------

    def owned(self) -> tuple[str, int] | None:
        with self._lock:
            return self._owned

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {"owned": self._owned is not None,
                    "owner_generation": self._owned[1] if self._owned else None,
                    "center_pending": self._center_request is not None,
                    "release_failures": self._release_failures}


class SerialVoicePort:
    """Non-blocking enrollment voice over a serial speaker.

    ``speaker`` is any object with ``begin(text, *, session_token,
    connection_generation, epoch) -> job_id``, ``status(job_id) -> str`` and
    ``cancel(job_id)``. In production this is
    ``device_ports.DeviceVoicePromptSpeaker`` over DeviceVoice's guided-prompt
    slot, which plays through the session worker's serial ownership and only
    reports ``done`` after the device acknowledged the whole stream.
    """

    def __init__(self, speaker: Any, *,
                 now_fn: Callable[[], float] = time.monotonic) -> None:
        self._speaker = speaker
        self._now = now_fn
        self._lock = threading.RLock()
        self._jobs: dict[str, tuple[str, int, int]] = {}

    def begin_say(self, text: str, *, session_token: str,
                  connection_generation: int, epoch: int,
                  after_turn_id: str | None = None) -> str | None:
        try:
            kwargs = {"session_token": session_token,
                      "connection_generation": connection_generation,
                      "epoch": epoch}
            if after_turn_id is not None:
                kwargs["after_turn_id"] = after_turn_id
            job_id = self._speaker.begin(text, **kwargs)
        except Exception:
            return None
        if not isinstance(job_id, str) or not job_id:
            return None
        with self._lock:
            self._jobs[job_id] = (session_token, connection_generation, epoch)
            while len(self._jobs) > 64:
                self._jobs.pop(next(iter(self._jobs)))
        return job_id

    def poll_say(self, say_id: str) -> str:
        with self._lock:
            if say_id not in self._jobs:
                return "unknown"
        try:
            status = self._speaker.status(say_id)
        except Exception:
            return "failed"
        if status in ("queued", "pending", "playing", "synthesizing"):
            return "pending"
        if status in ("done", "played", "completed"):
            with self._lock:
                self._jobs.pop(say_id, None)
            return "done"
        if status in ("cancelled", "failed", "error", "dropped"):
            with self._lock:
                self._jobs.pop(say_id, None)
            return "failed"
        return "pending"

    def cancel_say(self, say_id: str) -> None:
        with self._lock:
            self._jobs.pop(say_id, None)
        try:
            self._speaker.cancel(say_id)
        except Exception:
            pass

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {"jobs": len(self._jobs)}


def serial_voice_from_speaker(speaker: Any) -> SerialVoicePort:
    return SerialVoicePort(speaker)


class EnrollmentFrameSink:
    """Latest-only enrollment frame derived from face-worker outcomes."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._latest: EnrollmentFrame | None = None
        self._sequence = -1

    def update_from_outcome(self, outcome: Any, *, session_token: str,
                            connection_generation: int) -> bool:
        status = getattr(outcome, "status", None)
        if status != "ok":
            return False
        faces = getattr(outcome, "faces", None) or ()
        sequence = getattr(outcome, "sequence", None)
        captured_at = getattr(outcome, "captured_at", None)
        if not isinstance(sequence, int) or not isinstance(captured_at, (int, float)):
            return False
        primary = faces[0] if faces else None
        embedding = getattr(primary, "embedding", None) if primary is not None else None
        pose = getattr(primary, "pose", {}) if primary is not None else {}
        frame = EnrollmentFrame(
            sequence=sequence,
            captured_at=float(captured_at),
            session_token=session_token,
            connection_generation=connection_generation,
            face_count=len(faces),
            det_score=float(getattr(primary, "det_score", 0.0) or 0.0),
            blur_score=float(getattr(primary, "blur_score", 0.0) or 0.0),
            pose_roll=float(pose.get("roll", 0.0) if isinstance(pose, dict) else 0.0),
            pose_pitch=float(pose.get("pitch", 0.0) if isinstance(pose, dict) else 0.0),
            pose_yaw=float(pose.get("yaw", 0.0) if isinstance(pose, dict) else 0.0),
            embedding=tuple(embedding) if embedding else None,
        )
        with self._lock:
            if sequence <= self._sequence:
                return False
            self._sequence = sequence
            self._latest = frame
        return True

    def latest(self) -> EnrollmentFrame | None:
        with self._lock:
            return self._latest

    def clear(self) -> None:
        with self._lock:
            self._latest = None
            self._sequence = -1
