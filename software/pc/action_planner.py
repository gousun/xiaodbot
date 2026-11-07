"""Deterministic templates for a deliberately small ActionIntent vocabulary."""
from __future__ import annotations

import copy
from dataclasses import dataclass
from typing import Any, Mapping

import action_model
import action_policy
from action_intent import ActionIntent, IntentClause

SCHEMA_VERSION = "action-template-v1"


@dataclass(frozen=True)
class ActionPlan:
    status: str
    action: dict[str, Any] | None = None
    reason: str | None = None
    source: str = "template"
    schema_version: str = SCHEMA_VERSION
    expression: str | None = None


_BUILTIN = {
    "nod": "nod", "shake_head": "shake_head", "head_up": "head_up",
    "head_down": "head_up", "turn_left": "turn_left", "turn_right": "turn_right",
    "forward": "forward", "backward": "backward",
    "expression_happy": "happy",
}


def _spec_for(clause: IntentClause) -> dict[str, Any] | None:
    name = _BUILTIN.get(clause.kind)
    if clause.kind == "move":
        name = {"forward": "forward", "backward": "backward"}.get(clause.direction)
    elif clause.kind == "turn":
        name = {"left": "turn_left", "right": "turn_right"}.get(clause.direction)
    elif clause.kind == "look":
        name = {"left": "look_left", "right": "look_right"}.get(clause.direction)
    if clause.kind == "raise_arm":
        side = clause.body_part
        joint = {"left_arm": "left_arm_lift", "right_arm": "right_arm_lift",
                 "both_arms": None}.get(side)
        joints = (["left_arm_lift", "right_arm_lift"] if side == "both_arms" else [joint])
        if not all(joints):
            return None
        name = "template_raise_" + str(side)
        spec = {"name": name, "label": "抬臂", "duration_ms": 700, "loop": False,
                "keyframes": [{"t": 0, "joints": {j: 90 for j in joints}},
                              {"t": 300, "joints": {j: 130 for j in joints}},
                              {"t": 700, "joints": {j: 90 for j in joints}}]}
    elif name:
        spec = action_model.builtin_actions()[name]
        spec = copy.deepcopy(spec)
        if clause.kind == "head_down":
            spec["name"] = "head_down"
            spec["label"] = "低头"
            for frame in spec["keyframes"]:
                if "head_lift" in frame.get("joints", {}):
                    frame["joints"]["head_lift"] = 180 - frame["joints"]["head_lift"]
    else:
        return None
    speed_factor = {"slow": 1.5, "fast": 0.7}.get(clause.speed, 1.0)
    duration = clause.duration_ms or int(spec["duration_ms"] * speed_factor)
    if duration <= 0 or duration > 30_000:
        return None
    old_duration = int(spec["duration_ms"])
    scale = duration / old_duration
    for frame in spec["keyframes"]:
        frame["t"] = int(round(frame["t"] * scale))
        if clause.speed == "slow" and "tracks" in frame:
            for k, v in list(frame["tracks"].items()):
                frame["tracks"][k] = v * 0.65
        elif clause.speed == "fast" and "tracks" in frame:
            for k, v in list(frame["tracks"].items()):
                frame["tracks"][k] = max(-0.85, min(0.85, v * 1.2))
    spec["duration_ms"] = duration
    spec["loop"] = False
    if any(frame.get("tracks") for frame in spec["keyframes"]):
        last = spec["keyframes"][-1]
        tracks = dict(last.get("tracks", {}))
        tracks.update({"linear": 0.0, "turn": 0.0})
        last["tracks"] = tracks
    return spec


def _combine(clauses: tuple[IntentClause, ...]) -> dict[str, Any] | None:
    specs = [_spec_for(c) for c in clauses if c.kind != "expression_happy"]
    if not specs or any(spec is None for spec in specs):
        return None
    typed = [s for s in specs if s is not None]
    # Simple concatenation or a single template only. Parallel and multi-component
    # composition is limited to independent channels and aligned keyframe times.
    if len(typed) > 1:
        if any(c.relation == "simultaneous" for c in clauses):
            ends = [int(s["duration_ms"]) for s in typed]
            times = sorted({0, *ends, *(int(f["t"]) for s in typed for f in s["keyframes"])})
            frames = []
            active = []
            for spec in typed:
                active_joints = {j for f in spec["keyframes"] for j, v in f.get("joints", {}).items()
                                 if v != action_model.JOINT_NEUTRAL}
                active_tracks = {k for f in spec["keyframes"] for k, v in f.get("tracks", {}).items()
                                 if v != action_model.TRACK_NEUTRAL}
                active.append((active_joints, active_tracks))
            for t in times:
                state = {"joints": {}, "tracks": {}}
                for spec, (active_joints, active_tracks) in zip(typed, active):
                    sampled = action_model.sample(spec, min(t, spec["duration_ms"]))
                    for channel, values, channels in (("joints", sampled["joints"], active_joints),
                                                      ("tracks", sampled["tracks"], active_tracks)):
                        for key in channels:
                            value = values[key]
                            # Simultaneous requests may share a channel only when
                            # they agree exactly; never silently choose a winner.
                            prior = state[channel].get(key)
                            if prior is not None and prior != value:
                                return None
                            state[channel][key] = value
                frames.append({"t": t, **state})
            if any(frame.get("tracks") for frame in frames):
                frames[-1].setdefault("tracks", {}).update({"linear": 0.0, "turn": 0.0})
            return {"name": "intent_parallel", "label": "同时动作",
                    "duration_ms": max(ends), "loop": False, "keyframes": frames}
        by_time: dict[int, dict[str, Any]] = {}
        offset = 0
        for index, spec in enumerate(typed):
            has_motion = any(
                value != action_model.TRACK_NEUTRAL
                for frame in spec["keyframes"]
                for value in frame.get("tracks", {}).values()
            )
            if index and has_motion:
                # Preserve an observable neutral interval between track segments.
                offset += 100
            for frame in spec["keyframes"]:
                t = int(frame["t"] + offset)
                merged = by_time.setdefault(t, {"t": t, "joints": {}, "tracks": {}})
                merged["joints"].update(copy.deepcopy(frame.get("joints", {})))
                merged["tracks"].update(copy.deepcopy(frame.get("tracks", {})))
            offset += int(spec["duration_ms"])
        # Explicit neutral end state guarantees sequential motion terminates.
        merged = by_time.setdefault(offset, {"t": offset, "joints": {}, "tracks": {}})
        merged["tracks"].update({"linear": 0, "turn": 0})
        frames = [by_time[t] for t in sorted(by_time)]
        return {"name": "intent_sequence", "label": "顺序动作", "duration_ms": offset,
                "loop": False, "keyframes": frames}
    return typed[0]


def _authorize(intent: ActionIntent, action: Mapping[str, Any], *, expressive_actions_enabled: bool = False
               ) -> tuple[dict[str, Any] | None, str | None]:
    errors = action_model.validate_action(action)
    if errors:
        return None, "动作参数无效：" + "；".join(errors)
    selected, reason = action_policy.authorize_action(
        intent.raw_text, action, expressive_actions_enabled=expressive_actions_enabled)
    if selected is None:
        return None, reason
    if not action_policy.action_covers_intent(
            intent.raw_text, action, expressive_actions_enabled=expressive_actions_enabled):
        return None, "动作未覆盖本轮完整意图"
    return dict(selected), None


def build_action_plan(intent: ActionIntent, *, expressive_actions_enabled: bool = False,
                      allow_partial: bool = False) -> ActionPlan:
    if intent.status in ("no_action", "unsupported", "ambiguous"):
        return ActionPlan(intent.status, reason=intent.clarification or intent.rejection_reason,
                          expression=intent.expression)
    if intent.stop:
        return ActionPlan("ready", reason="stop request", source="intent", expression=None)
    if intent.status != "planning" or not intent.clauses:
        return ActionPlan("planning", reason=intent.rejection_reason or "intent not fully parsed")
    if intent.rejection_reason:
        hard_parameter_error = any(token in intent.rejection_reason for token in
                                   ("时长", "角度", "距离", "重复次数", "参数暂不支持"))
        if not (allow_partial and intent.clauses and not hard_parameter_error
                and intent.rejection_reason == "one or more clauses are not understood"):
            return ActionPlan("planning", reason=intent.rejection_reason, expression=intent.expression)
    if intent.expression and all(c.kind == "expression_happy" for c in intent.clauses):
        if expressive_actions_enabled:
            action = copy.deepcopy(action_model.builtin_actions()["happy"])
            action["loop"] = False
            action, reason = _authorize(intent, action, expressive_actions_enabled=True)
            if reason:
                return ActionPlan("planning", reason=reason)
            return ActionPlan("ready", action, source="template")
        return ActionPlan("ready", action=None, source="expression", expression="happy")
    if intent.expression:
        return ActionPlan("planning", reason="expression and motion combination needs Agent planning",
                          expression=intent.expression)
    action = _combine(intent.clauses)
    if action is None and allow_partial and intent.clauses:
        action = _combine((intent.clauses[0],))
    if action is None:
        return ActionPlan("planning", reason="template cannot safely compose this request")
    action, reason = _authorize(intent, action, expressive_actions_enabled=expressive_actions_enabled)
    if reason:
        return ActionPlan("planning", reason=reason)
    return ActionPlan("ready", action, source="template")


def adapt_recalled_action(intent: ActionIntent, action: Any, *,
                          expressive_actions_enabled: bool = False) -> ActionPlan:
    """Reuse a recall only when exact requested semantics match; otherwise MISS."""
    if (intent.status != "planning" or intent.stop or intent.expression
            or not isinstance(action, Mapping)):
        return ActionPlan("planning", reason="recalled action needs exact single-clause match", source="recall")
    hard_parameter_error = any(token in str(intent.rejection_reason or "") for token in
                               ("时长", "角度", "距离", "重复次数", "参数暂不支持"))
    if expressive_actions_enabled:
        if hard_parameter_error:
            return ActionPlan("planning", reason="recalled action cannot satisfy unsupported parameters",
                              source="recall")
        candidate = copy.deepcopy(dict(action))
        authorized, reason = _authorize(
            intent, candidate, expressive_actions_enabled=True)
        if reason:
            return ActionPlan("planning", reason="recalled action failed current authorization", source="recall")
        return ActionPlan("ready", authorized, source="recall")
    if intent.rejection_reason or len(intent.clauses) != 1:
        return ActionPlan("planning", reason="recalled action needs exact single-clause match", source="recall")
    clause = intent.clauses[0]
    if _spec_for(clause) is None:
        return ActionPlan("planning", reason="no compatible template", source="recall")
    candidate = copy.deepcopy(dict(action))
    if candidate.get("loop") is True:
        return ActionPlan("planning", reason="recalled looping action is not authorized by a single-turn intent",
                          source="recall")
    # Compare effective joint/track channels and explicit duration/speed. A cache
    # hit is not allowed to silently substitute a different body part or direction.
    if action_policy._intent_channel_mismatches(intent.raw_text, candidate):
        return ActionPlan("planning", reason="recalled action does not cover current intent", source="recall")
    if clause.speed or clause.duration_ms:
        # No evidence that cached velocity trajectories scale linearly: force MISS.
        return ActionPlan("planning", reason="parameterized cache reuse is not calibrated", source="recall")
    authorized, reason = _authorize(intent, candidate)
    if reason:
        return ActionPlan("planning", reason="recalled action failed current authorization", source="recall")
    return ActionPlan("ready", authorized, source="recall")
