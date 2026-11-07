"""Action model for the robot processing stage (ROBOT-PROCESSING-STAGE §5).

An *action* is a timed keyframe spec over 6 servo joints (angles 0-180,
90 = neutral) plus 2 normalized track channels (``linear`` / ``turn`` in
-1.0..1.0).  The same semantics serve the UI 2D simulation today and the
future PC -> ESP32 download packet tomorrow:

    validate_action(spec) -> list[str]      # [] means valid
    sample(spec, t_ms)    -> full state     # linear interpolation
    builtin_actions()     -> name -> spec   # >= 12 ready-made actions
    load_action / dump_action               # JSON round trip

Keyframe semantics (shared with the design doc):

* ``joints`` only needs the joints that change; a joint missing from a
  keyframe keeps the previous keyframe's value, and the very first
  keyframe defaults to the neutral 90.
* ``tracks`` is optional and follows the same carry-forward rule with a
  default of 0 (stationary).
* ``sample`` ALWAYS returns all 6 joints and both tracks, so the UI can
  draw directly from its output.

Stdlib only, mirroring :mod:`protocol`.
"""

from __future__ import annotations

import copy
import json
from typing import Any, Mapping

# --- joints (angle 0-180, 90 = neutral) ---
JOINT_LEFT_ARM_ABDUCT = "left_arm_abduct"
JOINT_LEFT_ARM_LIFT = "left_arm_lift"
JOINT_RIGHT_ARM_ABDUCT = "right_arm_abduct"
JOINT_RIGHT_ARM_LIFT = "right_arm_lift"
JOINT_HEAD_LIFT = "head_lift"
JOINT_HEAD_YAW = "head_yaw"

JOINTS: tuple[str, ...] = (
    JOINT_LEFT_ARM_ABDUCT,
    JOINT_LEFT_ARM_LIFT,
    JOINT_RIGHT_ARM_ABDUCT,
    JOINT_RIGHT_ARM_LIFT,
    JOINT_HEAD_LIFT,
    JOINT_HEAD_YAW,
)
JOINT_SET = frozenset(JOINTS)

JOINT_MIN = 0
JOINT_MAX = 180
JOINT_NEUTRAL = 90

# --- track channels (normalized velocity commands) ---
TRACK_LINEAR = "linear"
TRACK_TURN = "turn"
TRACKS: tuple[str, ...] = (TRACK_LINEAR, TRACK_TURN)
TRACK_SET = frozenset(TRACKS)

TRACK_MIN = -1.0
TRACK_MAX = 1.0
TRACK_NEUTRAL = 0.0

# 0020 (R2)：动作能力边界（用户口径），供 agent 的 system prompt / build_action
# 工具描述拼接，避免两处文案漂移。校验仍以 JOINTS/TRACKS 为准（语义不变）。
JOINT_RULES_TEXT = (
    "动作能力（硬性规则）：整机有 6 个关节——left_arm_abduct / left_arm_lift / "
    "right_arm_abduct / right_arm_lift / head_lift / head_yaw，角度范围 0-180（90 为中立）。"
    "手臂可任意角度外展+上抬；head_lift 控制头部俯仰（低于90低头、高于90抬头），"
    "head_yaw 控制左右转头（高于90向左、低于90向右）。不要把俯仰和左右转头互相替代，"
    "不要发明 waist 之类的其它自由度。"
    "另有左右履带两个通道：linear（前后，-1.0..1.0）与 turn（转向，-1.0..1.0）。"
)

# --- spec fields ---
FIELD_NAME = "name"
FIELD_LABEL = "label"
FIELD_DURATION_MS = "duration_ms"
FIELD_LOOP = "loop"
FIELD_SPEECH = "speech"
FIELD_KEYFRAMES = "keyframes"
FIELD_T = "t"
FIELD_JOINTS = "joints"
FIELD_TRACKS = "tracks"


def clamp(value: float, lo: float, hi: float) -> float:
    """Clamp ``value`` into the closed interval [lo, hi]."""
    return lo if value < lo else hi if value > hi else value


def _is_int(value: Any) -> bool:
    # bool is an int subclass; a boolean timestamp/duration is nonsense.
    return isinstance(value, int) and not isinstance(value, bool)


def _is_num(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def validate_action(spec: Any) -> list[str]:
    """Return a list of error strings; an empty list means the spec is valid."""
    if not isinstance(spec, Mapping):
        return ["spec must be a JSON object (dict)"]
    errors: list[str] = []

    name = spec.get(FIELD_NAME)
    if not isinstance(name, str) or not name.strip():
        errors.append("name must be a non-empty string")

    duration = spec.get(FIELD_DURATION_MS)
    if not _is_int(duration) or duration <= 0:
        errors.append("duration_ms must be a positive integer")

    if FIELD_LOOP in spec:
        loop = spec[FIELD_LOOP]
        if loop is not None and not isinstance(loop, bool):
            errors.append("loop must be a boolean")
    if FIELD_SPEECH in spec:
        speech = spec[FIELD_SPEECH]
        if speech is not None and not isinstance(speech, str):
            errors.append("speech must be a string")

    keyframes = spec.get(FIELD_KEYFRAMES)
    if not isinstance(keyframes, list) or not keyframes:
        errors.append("keyframes must be a non-empty list")
        return errors

    prev_t: int | None = None
    for idx, frame in enumerate(keyframes):
        where = f"keyframes[{idx}]"
        if not isinstance(frame, Mapping):
            errors.append(f"{where} must be an object")
            continue
        t = frame.get(FIELD_T)
        if not _is_int(t) or t < 0:
            errors.append(f"{where}.t must be a non-negative integer")
        else:
            if prev_t is not None and t <= prev_t:
                errors.append(f"{where}.t must be strictly increasing")
            if _is_int(duration) and duration > 0 and t > duration:
                errors.append(f"{where}.t {t} exceeds duration_ms {duration}")
            prev_t = t

        joints = frame.get(FIELD_JOINTS, {})
        if not isinstance(joints, Mapping):
            errors.append(f"{where}.joints must be an object")
        else:
            for joint, angle in joints.items():
                if joint not in JOINT_SET:
                    errors.append(f"{where}.joints: unknown joint {joint!r}")
                elif not _is_num(angle) or not JOINT_MIN <= angle <= JOINT_MAX:
                    errors.append(
                        f"{where}.joints.{joint} must be a number in "
                        f"{JOINT_MIN}..{JOINT_MAX}"
                    )

        tracks = frame.get(FIELD_TRACKS, {})
        if not isinstance(tracks, Mapping):
            errors.append(f"{where}.tracks must be an object")
        else:
            for track, value in tracks.items():
                if track not in TRACK_SET:
                    errors.append(f"{where}.tracks: unknown track {track!r}")
                elif not _is_num(value) or not TRACK_MIN <= value <= TRACK_MAX:
                    errors.append(
                        f"{where}.tracks.{track} must be a number in "
                        f"{TRACK_MIN}..{TRACK_MAX}"
                    )
    return errors


def _resolve_frames(spec: Mapping[str, Any]) -> list[tuple[int, dict[str, Any], dict[str, Any]]]:
    """Expand keyframes into full joint/track states (carry-forward fill)."""
    joints_state = {joint: JOINT_NEUTRAL for joint in JOINTS}
    tracks_state = {track: TRACK_NEUTRAL for track in TRACKS}
    resolved: list[tuple[int, dict[str, Any], dict[str, Any]]] = []
    for frame in spec.get(FIELD_KEYFRAMES) or []:
        if not isinstance(frame, Mapping):
            continue
        frame_joints = frame.get(FIELD_JOINTS) or {}
        frame_tracks = frame.get(FIELD_TRACKS) or {}
        joints_state = {
            **joints_state,
            **{k: v for k, v in frame_joints.items() if k in JOINT_SET},
        }
        tracks_state = {
            **tracks_state,
            **{k: v for k, v in frame_tracks.items() if k in TRACK_SET},
        }
        resolved.append((frame.get(FIELD_T) or 0, dict(joints_state), dict(tracks_state)))
    return resolved


def _state_at(frames: list[tuple[int, dict[str, Any], dict[str, Any]]], idx: int) -> dict[str, Any]:
    _, joints, tracks = frames[idx]
    return {"joints": dict(joints), "tracks": dict(tracks)}


def sample(spec: Mapping[str, Any], t_ms: float) -> dict[str, Any]:
    """Sample the action at ``t_ms`` with linear interpolation.

    Returns ``{"joints": {...all 5...}, "tracks": {"linear": x, "turn": y}}``.
    Out-of-range ``t_ms`` is clamped to the first/last keyframe; when
    ``loop`` is true it wraps around ``duration_ms`` instead.
    """
    frames = _resolve_frames(spec)
    if not frames:
        raise ValueError("cannot sample an action without keyframes")
    first_t, last_t = frames[0][0], frames[-1][0]
    duration = spec.get(FIELD_DURATION_MS)
    duration = duration if _is_int(duration) and duration > 0 else last_t

    t = t_ms
    if spec.get(FIELD_LOOP):
        t = t_ms % duration
    else:
        t = clamp(t_ms, first_t, last_t)

    if t <= first_t:
        return _state_at(frames, 0)
    if t >= last_t:
        return _state_at(frames, len(frames) - 1)
    for i in range(len(frames) - 1):
        t0, joints0, tracks0 = frames[i]
        t1, joints1, tracks1 = frames[i + 1]
        if not t0 <= t <= t1:
            continue
        if t == t0:
            return _state_at(frames, i)
        if t == t1:
            return _state_at(frames, i + 1)
        u = (t - t0) / (t1 - t0)
        return {
            "joints": {
                joint: joints0[joint] + (joints1[joint] - joints0[joint]) * u
                for joint in JOINTS
            },
            "tracks": {
                track: tracks0[track] + (tracks1[track] - tracks0[track]) * u
                for track in TRACKS
            },
        }
    return _state_at(frames, len(frames) - 1)  # pragma: no cover (t < last_t)


def _action(
    name: str,
    label: str,
    duration_ms: int,
    keyframes: list[dict[str, Any]],
    loop: bool = False,
    speech: str | None = None,
) -> dict[str, Any]:
    spec: dict[str, Any] = {
        FIELD_NAME: name,
        FIELD_LABEL: label,
        FIELD_DURATION_MS: duration_ms,
        FIELD_LOOP: loop,
        FIELD_KEYFRAMES: keyframes,
    }
    if speech is not None:
        spec[FIELD_SPEECH] = speech
    return spec


_BUILTINS: dict[str, dict[str, Any]] = {
    "standby": _action(
        "standby", "待机站姿", 400,
        [{"t": 0, "joints": {"left_arm_abduct": 30, "right_arm_abduct": 30}}],
    ),
    "nod": _action(
        "nod", "点头", 700,
        [
            {"t": 0, "joints": {"head_lift": 90}},
            {"t": 250, "joints": {"head_lift": 55}},
            {"t": 450, "joints": {"head_lift": 95}},
            {"t": 700, "joints": {"head_lift": 90}},
        ],
    ),
    "shake_head": _action(
        "shake_head", "摇头", 900,
        [
            {"t": 0, "joints": {"head_yaw": 90}},
            {"t": 200, "joints": {"head_yaw": 120}},
            {"t": 400, "joints": {"head_yaw": 60}},
            {"t": 600, "joints": {"head_yaw": 120}},
            {"t": 900, "joints": {"head_yaw": 90}},
        ],
    ),
    "head_left": _action(
        "head_left", "头转向左边", 700,
        [{"t": 0, "joints": {"head_yaw": 90}},
         {"t": 350, "joints": {"head_yaw": 120}},
         {"t": 700, "joints": {"head_yaw": 90}}],
    ),
    "head_right": _action(
        "head_right", "头转向右边", 700,
        [{"t": 0, "joints": {"head_yaw": 90}},
         {"t": 350, "joints": {"head_yaw": 60}},
         {"t": 700, "joints": {"head_yaw": 90}}],
    ),
    "wave": _action(
        "wave", "挥手打招呼", 1800,
        [
            {"t": 0, "joints": {"right_arm_lift": 90, "right_arm_abduct": 30, "head_lift": 45}},
            {"t": 500, "joints": {"right_arm_lift": 140, "right_arm_abduct": 60, "head_lift": 60}},
            {"t": 1100, "joints": {"right_arm_lift": 130, "right_arm_abduct": 40}},
            {"t": 1800, "joints": {"right_arm_lift": 90, "right_arm_abduct": 30, "head_lift": 45}},
        ],
        speech="你好呀！",
    ),
    "look_left": _action(
        "look_left", "看向左边", 700,
        [{"t": 0, "joints": {"head_yaw": 90}},
         {"t": 350, "joints": {"head_yaw": 120}},
         {"t": 700, "joints": {"head_yaw": 90}}],
    ),
    "look_right": _action(
        "look_right", "看向右边", 700,
        [{"t": 0, "joints": {"head_yaw": 90}},
         {"t": 350, "joints": {"head_yaw": 60}},
         {"t": 700, "joints": {"head_yaw": 90}}],
    ),
    "head_up": _action(
        "head_up", "抬头", 800,
        [
            {"t": 0, "joints": {"head_lift": 90}},
            {"t": 400, "joints": {"head_lift": 145}},
            {"t": 800, "joints": {"head_lift": 90}},
        ],
    ),
    "forward": _action(
        "forward", "前进", 1200,
        [
            {"t": 0, "tracks": {"linear": 0.6}},
            {"t": 600, "tracks": {"linear": 0.7}},
            {"t": 1200, "tracks": {"linear": 0.6}},
        ],
        loop=True,
    ),
    "backward": _action(
        "backward", "后退", 1200,
        [
            {"t": 0, "tracks": {"linear": -0.6}},
            {"t": 1200, "tracks": {"linear": -0.6}},
        ],
        loop=True,
    ),
    "turn_left": _action(
        "turn_left", "左转", 1200,
        [
            {"t": 0, "tracks": {"linear": 0.0, "turn": 0.5}},
            {"t": 1200, "tracks": {"linear": 0.0, "turn": 0.5}},
        ],
        loop=True,
    ),
    "turn_right": _action(
        "turn_right", "右转", 1200,
        [
            {"t": 0, "tracks": {"linear": 0.0, "turn": -0.5}},
            {"t": 1200, "tracks": {"linear": 0.0, "turn": -0.5}},
        ],
        loop=True,
    ),
    "stop": _action(
        "stop", "停下", 300,
        [{"t": 0, "tracks": {"linear": 0.0, "turn": 0.0}}],
    ),
    "happy": _action(
        "happy", "开心", 1400,
        [
            {"t": 0, "joints": {"left_arm_abduct": 30, "right_arm_abduct": 30, "head_lift": 90}},
            {"t": 400, "joints": {"left_arm_abduct": 75, "right_arm_abduct": 75, "head_lift": 115}},
            {"t": 800, "joints": {"left_arm_abduct": 40, "right_arm_abduct": 40, "head_lift": 95}},
            {"t": 1400, "joints": {"left_arm_abduct": 30, "right_arm_abduct": 30, "head_lift": 90}},
        ],
        speech="太好了！",
    ),
    "sad": _action(
        "sad", "沮丧", 1600,
        [
            {"t": 0, "joints": {"left_arm_abduct": 30, "right_arm_abduct": 30, "head_lift": 90}},
            {"t": 600, "joints": {"left_arm_abduct": 12, "right_arm_abduct": 12, "head_lift": 55}},
            {"t": 1600, "joints": {"left_arm_abduct": 12, "right_arm_abduct": 12, "head_lift": 55}},
        ],
        speech="呜……",
    ),
}

_BUILTIN_ORDER: tuple[str, ...] = (
    "standby", "nod", "shake_head", "head_left", "head_right", "wave", "look_left", "look_right",
    "head_up", "forward", "backward", "turn_left", "turn_right", "stop",
    "happy", "sad",
)


def builtin_actions() -> dict[str, dict[str, Any]]:
    """Return fresh copies of the built-in action library (>= 12 actions)."""
    return {name: copy.deepcopy(_BUILTINS[name]) for name in _BUILTIN_ORDER}


def dump_action(spec: Mapping[str, Any]) -> str:
    """Serialize an action spec to a compact JSON string."""
    return json.dumps(spec, separators=(",", ":"), ensure_ascii=False)


def load_action(data: str | bytes | Mapping[str, Any]) -> dict[str, Any]:
    """Parse JSON text (or accept an already-built dict) into an action spec.

    Raises ``ValueError`` on invalid JSON or an invalid structure; the
    message includes the full :func:`validate_action` result.
    """
    if isinstance(data, (str, bytes, bytearray)):
        try:
            spec = json.loads(bytes(data).decode("utf-8") if isinstance(data, (bytes, bytearray)) else data)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise ValueError(f"invalid action JSON: {exc}") from exc
    elif isinstance(data, Mapping):
        spec = data
    else:
        raise ValueError(f"action data must be JSON text or a dict, got {type(data).__name__}")
    if not isinstance(spec, dict):
        raise ValueError(f"action must be a JSON object, got {type(spec).__name__}")
    errors = validate_action(spec)
    if errors:
        raise ValueError("invalid action spec: " + "; ".join(errors))
    return spec
