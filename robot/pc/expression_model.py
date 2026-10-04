"""Facial expression model for the 240x240 round-face robot (design §9.1).

Modelled after the classic open-source RoboEyes library (FluxGarage /
M5Stack_RoboEyes: moods default/happy/tired/angry, animations blink/look/
confused/laugh/sleepy) — re-implemented from scratch as a parameterised,
JSON-friendly spec so EXPRESSIONS CAN BE STORED IN MEMORY just like actions:

    {"name": "happy", "label": "开心",
     "eyes": {"openness": 0.72, "width": 1.0, "squint": 0.25,
              "pupil_x": 0.0, "pupil_y": -0.08, "shape": "round"},
     "mouth": {"curve": 0.8, "open": 0.25},
     "color": "#7CE0FF",
     "animation": {"type": "bounce", "period_ms": 900, "amplitude": 0.15,
                   "blink_ms": 3200},
     "ttl_ms": 2500}

Field domains (validated per-field):
* ``openness``/``width``/``open``/``amplitude``: 0.0..1.0
* ``squint``/``curve``/``pupil_x``/``pupil_y``: -1.0..1.0 (negative = angry/
  frown direction)
* ``shape``: EYE_SHAPES whitelist; ``animation.type``: ANIMATION_TYPES
  whitelist; ``color``: ``#RRGGBB``; ``*_ms``: positive integers

:func:`sample` mirrors :func:`action_model.sample`'s contract: a pure
function of ``(expr, t_ms)`` returning the CURRENT dynamic parameters
(``{"eyes": {...}, "mouth": {...}, "color": "..."}``), always returning a
complete structure for any input (missing fields fall back to defaults,
invalid periods are swallowed).  Stdlib only, mirroring :mod:`action_model`.
"""

from __future__ import annotations

import copy
import json
import math
from typing import Any, Mapping

# --- fields -----------------------------------------------------------------

FIELD_NAME = "name"
FIELD_LABEL = "label"
FIELD_EYES = "eyes"
FIELD_MOUTH = "mouth"
FIELD_COLOR = "color"
FIELD_ANIMATION = "animation"
FIELD_TTL_MS = "ttl_ms"

EYE_SHAPES = ("round", "arc_up", "arc_down", "line", "star", "heart")
ANIMATION_TYPES = ("none", "blink", "bounce", "shake", "pulse", "look_around", "sleepy", "spin")
ANIMATION_FIELDS = ("type", "period_ms", "amplitude", "blink_ms")
DEFAULT_COLOR = "#7CE0FF"
DEFAULT_SHAPE = "round"

# per-field numeric domains (design: each field states its own range)
EYE_NUMERIC_FIELDS = {"openness": (0.0, 1.0), "width": (0.0, 1.0), "squint": (-1.0, 1.0),
                      "pupil_x": (-1.0, 1.0), "pupil_y": (-1.0, 1.0)}
MOUTH_NUMERIC_FIELDS = {"curve": (-1.0, 1.0), "open": (0.0, 1.0)}
EYE_KNOWN_FIELDS = frozenset(EYE_NUMERIC_FIELDS) | {"shape"}
MOUTH_KNOWN_FIELDS = frozenset(MOUTH_NUMERIC_FIELDS)

SAMPLE_EYE_KEYS = ("openness", "width", "squint", "pupil_x", "pupil_y", "shape")
SAMPLE_MOUTH_KEYS = ("curve", "open")

# sample() defaults (a plain open pair of eyes)
_DEFAULTS = {
    "openness": 0.75, "width": 1.0, "squint": 0.0, "pupil_x": 0.0, "pupil_y": 0.0,
    "shape": DEFAULT_SHAPE, "curve": 0.0, "open": 0.1,
}
DEFAULT_BLINK_MS = 3200
DEFAULT_LOOK_AMPLITUDE = 0.35
BLINK_CLOSED_FRACTION = 0.88  # 最后 ~12% 的 blink 周期里把 openness 压到 0.05
BLINK_CLOSED_VALUE = 0.05


def _is_num(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _is_pos_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _is_color(value: Any) -> bool:
    if not isinstance(value, str) or len(value) != 7 or not value.startswith("#"):
        return False
    return all(ch in "0123456789abcdefABCDEF" for ch in value[1:])


def _clamp(value: float, lo: float, hi: float) -> float:
    return lo if value < lo else hi if value > hi else value


# --- validation ----------------------------------------------------------------

def validate_expression(spec: Any) -> list[str]:
    """Return a list of error strings; an empty list means the spec is valid."""
    if not isinstance(spec, Mapping):
        return ["spec must be a JSON object (dict)"]
    errors: list[str] = []

    name = spec.get(FIELD_NAME)
    if not isinstance(name, str) or not name.strip():
        errors.append("name must be a non-empty string")
    label = spec.get(FIELD_LABEL)
    if not isinstance(label, str) or not label.strip():
        errors.append("label must be a non-empty string")

    color = spec.get(FIELD_COLOR)
    if color is not None and not _is_color(color):
        errors.append(f"color must be #RRGGBB, got {color!r}")

    for section, numeric, known in ((FIELD_EYES, EYE_NUMERIC_FIELDS, EYE_KNOWN_FIELDS),
                                    (FIELD_MOUTH, MOUTH_NUMERIC_FIELDS, MOUTH_KNOWN_FIELDS)):
        value = spec.get(section)
        if value is None:
            continue
        if not isinstance(value, Mapping):
            errors.append(f"{section} must be an object")
            continue
        for key, item in value.items():
            if key not in known:
                errors.append(f"{section}.{key} is not a known field")
            elif key in numeric:
                lo, hi = numeric[key]
                if not _is_num(item) or not lo <= item <= hi:
                    errors.append(f"{section}.{key} must be in [{lo}, {hi}], got {item!r}")
        if section == FIELD_EYES and "shape" in value:
            shape = value["shape"]
            if shape not in EYE_SHAPES:
                errors.append(f"eyes.shape must be one of {list(EYE_SHAPES)}, got {shape!r}")

    animation = spec.get(FIELD_ANIMATION)
    if animation is not None:
        if not isinstance(animation, Mapping):
            errors.append("animation must be an object")
        else:
            for key in animation:
                if key not in ANIMATION_FIELDS:
                    errors.append(f"animation.{key} is not a known field")
            anim_type = animation.get("type")
            if anim_type is not None and anim_type not in ANIMATION_TYPES:
                errors.append(f"animation.type must be one of {list(ANIMATION_TYPES)}, got {anim_type!r}")
            amplitude = animation.get("amplitude")
            if amplitude is not None and (not _is_num(amplitude) or not 0.0 <= amplitude <= 1.0):
                errors.append(f"animation.amplitude must be in [0.0, 1.0], got {amplitude!r}")
            for key in ("period_ms", "blink_ms"):
                if key in animation and animation[key] is not None and not _is_pos_int(animation[key]):
                    errors.append(f"animation.{key} must be a positive integer, got {animation[key]!r}")

    ttl = spec.get(FIELD_TTL_MS)
    if ttl is not None and not _is_pos_int(ttl):
        errors.append(f"ttl_ms must be a positive integer, got {ttl!r}")
    return errors


# --- built-in library (>= 14, RoboEyes-flavoured) ---------------------------------

def _expression(
    name: str,
    label: str,
    *,
    eyes: dict[str, Any] | None = None,
    mouth: dict[str, Any] | None = None,
    color: str = DEFAULT_COLOR,
    animation: dict[str, Any] | None = None,
    ttl_ms: int = 2500,
) -> dict[str, Any]:
    spec: dict[str, Any] = {FIELD_NAME: name, FIELD_LABEL: label}
    if eyes is not None:
        spec[FIELD_EYES] = dict(eyes)
    if mouth is not None:
        spec[FIELD_MOUTH] = dict(mouth)
    spec[FIELD_COLOR] = color
    if animation is not None:
        spec[FIELD_ANIMATION] = dict(animation)
    spec[FIELD_TTL_MS] = ttl_ms
    return spec


_BUILTIN_LIBRARY: dict[str, dict[str, Any]] = {
    "neutral": _expression("neutral", "平静", ttl_ms=3000,
                           eyes={"openness": 0.75, "width": 1.0, "squint": 0.0, "shape": "round"},
                           mouth={"curve": 0.05, "open": 0.1},
                           animation={"type": "blink", "period_ms": 4000, "blink_ms": 3600}),
    "happy": _expression("happy", "开心",
                         eyes={"openness": 0.65, "width": 1.0, "squint": 0.35, "shape": "arc_up"},
                         mouth={"curve": 0.9, "open": 0.2},
                         animation={"type": "bounce", "period_ms": 900, "amplitude": 0.15, "blink_ms": 3200}),
    "sad": _expression("sad", "难过",
                       eyes={"openness": 0.45, "width": 0.9, "squint": -0.2, "pupil_y": -0.3, "shape": "arc_down"},
                       mouth={"curve": -0.7, "open": 0.1}, color="#7CB8FF", ttl_ms=3000),
    "angry": _expression("angry", "生气",
                         eyes={"openness": 0.6, "width": 1.0, "squint": -0.6, "pupil_y": 0.15, "shape": "line"},
                         mouth={"curve": -0.8, "open": 0.15}, color="#FF6B6B",
                         animation={"type": "shake", "period_ms": 500, "amplitude": 0.2, "blink_ms": 3200}),
    "surprised": _expression("surprised", "惊讶", ttl_ms=1500,
                             eyes={"openness": 0.98, "width": 1.0, "shape": "round"},
                             mouth={"curve": 0.1, "open": 0.8}, color="#FFE066"),
    "sleepy": _expression("sleepy", "犯困", ttl_ms=4000,
                          eyes={"openness": 0.15, "width": 0.9, "shape": "line"},
                          mouth={"curve": 0.0, "open": 0.05}, color="#A0B8C8",
                          animation={"type": "sleepy", "period_ms": 3000, "amplitude": 0.1, "blink_ms": 4000}),
    "tired": _expression("tired", "疲惫", ttl_ms=3500,
                         eyes={"openness": 0.35, "width": 0.9, "squint": 0.2, "shape": "round"},
                         mouth={"curve": -0.1, "open": 0.1}, color="#9FB8C8",
                         animation={"type": "blink", "period_ms": 2500, "blink_ms": 2200}),
    "love": _expression("love", "喜欢", ttl_ms=3000,
                        eyes={"openness": 0.7, "width": 1.0, "shape": "heart"},
                        mouth={"curve": 0.7, "open": 0.2}, color="#FF7D9C",
                        animation={"type": "pulse", "period_ms": 800, "amplitude": 0.15, "blink_ms": 3200}),
    "thinking": _expression("thinking", "思考中", ttl_ms=3500,
                            eyes={"openness": 0.55, "width": 1.0, "pupil_x": 0.4, "pupil_y": -0.2, "shape": "round"},
                            mouth={"curve": 0.0, "open": 0.05},
                            animation={"type": "look_around", "period_ms": 1600, "amplitude": 0.35, "blink_ms": 3200}),
    "confused": _expression("confused", "困惑", ttl_ms=2500,
                            eyes={"openness": 0.7, "width": 1.0, "squint": -0.15, "shape": "round"},
                            mouth={"curve": -0.3, "open": 0.15}, color="#C8B8FF",
                            animation={"type": "shake", "period_ms": 700, "amplitude": 0.1, "blink_ms": 3200}),
    "wink": _expression("wink", "眨眼", ttl_ms=1200,
                        eyes={"openness": 0.7, "width": 1.0, "squint": 0.55, "shape": "arc_up"},
                        mouth={"curve": 0.5, "open": 0.2},
                        animation={"type": "blink", "period_ms": 900, "blink_ms": 700}),
    "laugh": _expression("laugh", "大笑", ttl_ms=2000,
                         eyes={"openness": 0.5, "width": 1.0, "squint": 0.45, "shape": "arc_up"},
                         mouth={"curve": 0.95, "open": 0.7},
                         animation={"type": "bounce", "period_ms": 450, "amplitude": 0.2, "blink_ms": 3200}),
    "dizzy": _expression("dizzy", "晕", ttl_ms=2500,
                         eyes={"openness": 0.6, "width": 1.0, "shape": "round"},
                         mouth={"curve": -0.2, "open": 0.3}, color="#C8C8FF",
                         animation={"type": "spin", "period_ms": 900, "amplitude": 0.3, "blink_ms": 3200}),
    "alert": _expression("alert", "警觉", ttl_ms=1500,
                         eyes={"openness": 0.9, "width": 0.85, "shape": "round"},
                         mouth={"curve": 0.0, "open": 0.2}, color="#FFB84D"),
}

BUILTIN_LIBRARY = _BUILTIN_LIBRARY


def builtin_expressions() -> dict[str, dict[str, Any]]:
    """Return fresh copies of the built-in expression library (14 moods)."""
    return {name: copy.deepcopy(spec) for name, spec in _BUILTIN_LIBRARY.items()}


# --- resolve / json round-trip ------------------------------------------------------

def resolve_expression(name_or_spec: Any) -> dict[str, Any]:
    """Return a VALID expression spec for a builtin name, a full spec, or
    anything else (falls back to ``neutral``; never raises)."""
    lib = _BUILTIN_LIBRARY
    if isinstance(name_or_spec, str) and name_or_spec.strip() in lib:
        return copy.deepcopy(lib[name_or_spec.strip()])
    if isinstance(name_or_spec, Mapping) and not validate_expression(name_or_spec):
        return copy.deepcopy(dict(name_or_spec))
    return copy.deepcopy(lib["neutral"])


def dump_expression(spec: Mapping[str, Any]) -> str:
    """Serialize a VALID expression spec to compact JSON; invalid -> ValueError."""
    errors = validate_expression(spec)
    if errors:
        raise ValueError("invalid expression spec: " + "; ".join(errors))
    return json.dumps(spec, separators=(",", ":"), ensure_ascii=False)


def load_expression(data: Any) -> dict[str, Any]:
    """Parse + validate JSON text into an expression spec; bad data -> ValueError."""
    if not isinstance(data, (str, bytes, bytearray)):
        raise ValueError(f"expression must be JSON text, got {type(data).__name__}")
    try:
        spec = json.loads(bytes(data).decode("utf-8") if isinstance(data, (bytes, bytearray)) else data)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"expression is not valid JSON: {exc}") from exc
    errors = validate_expression(spec)
    if errors:
        raise ValueError("invalid expression spec: " + "; ".join(errors))
    return spec


# --- sampling ---------------------------------------------------------------------

def _base_params(expr: Mapping[str, Any]) -> dict[str, Any]:
    params = dict(_DEFAULTS)
    eyes = expr.get(FIELD_EYES)
    mouth = expr.get(FIELD_MOUTH)
    if isinstance(eyes, Mapping):
        for key in EYE_NUMERIC_FIELDS:
            if _is_num(eyes.get(key)):
                params[key] = float(eyes[key])
        if eyes.get("shape") in EYE_SHAPES:
            params["shape"] = eyes["shape"]
    if isinstance(mouth, Mapping):
        for key in MOUTH_NUMERIC_FIELDS:
            if _is_num(mouth.get(key)):
                params[key] = float(mouth[key])
    return params


def _anim_phase(t_ms: float, period_ms: Any) -> float | None:
    """Normalized cycle position in [0, 1); None when the period is unusable."""
    if not _is_pos_int(period_ms):
        return None
    return ((t_ms % period_ms) / period_ms) % 1.0


def sample(expr: Any, t_ms: float) -> dict[str, Any]:
    """Sample the expression at ``t_ms``; ALWAYS returns a complete structure.

    Returns ``{"eyes": {...6 keys...}, "mouth": {...2 keys...}, "color": str}``.
    Pure function of ``(expr, t_ms)`` — same input, same output.
    """
    expr = expr if isinstance(expr, Mapping) else {}
    params = _base_params(expr)
    color = expr.get(FIELD_COLOR)
    color = color if _is_color(color) else DEFAULT_COLOR
    animation = expr.get(FIELD_ANIMATION)
    animation = animation if isinstance(animation, Mapping) else {}

    anim_type = animation.get("type")
    amplitude = animation.get("amplitude")
    amplitude = float(amplitude) if _is_num(amplitude) else 0.15
    amplitude = _clamp(amplitude, 0.0, 1.0)
    phase = _anim_phase(t_ms, animation.get("period_ms"))

    if anim_type == "blink":
        blink_ms = animation.get("blink_ms")
        blink_ms = blink_ms if _is_pos_int(blink_ms) else DEFAULT_BLINK_MS
        if ((t_ms % blink_ms) / blink_ms) >= BLINK_CLOSED_FRACTION:
            params["openness"] = min(params["openness"], BLINK_CLOSED_VALUE)
    elif anim_type == "bounce" and phase is not None:
        params["pupil_y"] = _clamp(params["pupil_y"] + amplitude * math.sin(2 * math.pi * phase), -1.0, 1.0)
    elif anim_type == "shake" and phase is not None:
        params["pupil_x"] = _clamp(params["pupil_x"] + amplitude * math.sin(2 * math.pi * phase), -1.0, 1.0)
    elif anim_type == "pulse" and phase is not None:
        params["openness"] = _clamp(params["openness"] + amplitude * 0.5 * math.sin(2 * math.pi * phase), 0.0, 1.0)
    elif anim_type == "look_around":
        period = animation.get("period_ms")
        period = period if _is_pos_int(period) else 1600
        direction = int((t_ms % period) // (period / 4)) % 4
        dx, dy = ((1.0, 0.0), (0.0, -1.0), (-1.0, 0.0), (0.0, 1.0))[direction]
        params["pupil_x"] = _clamp(dx * amplitude, -1.0, 1.0)
        params["pupil_y"] = _clamp(dy * amplitude, -1.0, 1.0)
    elif anim_type == "sleepy":
        period = animation.get("period_ms")
        period = period if _is_pos_int(period) else 3000
        drift = (t_ms % period) / period
        params["pupil_y"] = _clamp(params["pupil_y"] + amplitude * drift, -1.0, 1.0)
        blink_ms = animation.get("blink_ms")
        blink_ms = blink_ms if _is_pos_int(blink_ms) else DEFAULT_BLINK_MS
        if ((t_ms % blink_ms) / blink_ms) >= 0.92:
            params["openness"] = min(params["openness"], BLINK_CLOSED_VALUE)
    elif anim_type == "spin" and phase is not None:
        params["curve"] = _clamp(params["curve"] + amplitude * math.sin(2 * math.pi * phase), -1.0, 1.0)

    return {
        "eyes": {key: params[key] for key in SAMPLE_EYE_KEYS},
        "mouth": {key: params[key] for key in SAMPLE_MOUTH_KEYS},
        "color": color,
    }
