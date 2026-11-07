"""Pure, conservative ranking for local memory candidates.

This module only decides which retrieved memories are relevant enough to show
first. It does not authorize an action. In particular, ``ranking_score`` is
never an action-confidence or semantic-cosine score.
"""
from __future__ import annotations

import re
import math
from collections.abc import Mapping, Sequence
from typing import Any

import action_intent
import action_policy
import fact_recall


_PUNCT = re.compile(r"[\s\W_]+", re.UNICODE)


def _norm(value: Any) -> str:
    return _PUNCT.sub("", str(value or "").lower())


def _memory_text(memory: Mapping[str, Any]) -> str:
    parts = [memory.get(key) for key in ("title", "keywords", "reply_text", "text", "description")]
    action = memory.get("action")
    if isinstance(action, Mapping):
        parts.append(action.get("label"))
    elif isinstance(action, str):
        parts.append(action)
    return " ".join(str(part) for part in parts if part)


def memory_subject_compatible(query: Any, memory: Mapping[str, Any]) -> bool:
    """Reject only explicit memories about the robot when the user asks about themself.

    The activity question is intentionally narrow. ``reply_text`` is excluded:
    its first-person wording belongs to the robot's answer, not the stored fact.
    Unknown or user-authored subjects stay eligible for recall.
    """
    question = str(query or "")
    if not re.search(r"我(?:现在|刚才|此刻)?(?:在干什么|在做什么|在干嘛|在做啥)", question):
        return True
    if not isinstance(memory, Mapping):
        return True
    description = " ".join(
        str(memory.get(key) or "")
        for key in ("title", "keywords", "notes", "description", "index_path")
    )
    # Explicit second-person framing or an explicit user-to-robot question
    # establishes the stored memory's subject. Do not infer subject from a bare
    # first-person reply such as "我在吃苹果".
    robot_subject = re.search(
        r"(?:你(?:现在|刚才|此刻)?(?:在干什么|在做什么|在干嘛|在做啥)|"
        r"用户(?:曾)?(?:问|询问|问过)我(?:现在|刚才|此刻)?(?:在干什么|在做什么|在干嘛|在做啥))",
        description,
    )
    return robot_subject is None


def _named_pet_constraint(query: str, statement: str) -> bool:
    """Constrain explicitly named pets when the query and evidence expose one."""
    match = re.search(
        r"(?:我家|我的|我养的)([^，,。；;！？!?（）()]{1,12}?)(?:是什么品种|的品种是什么|叫什么|名字是什么|的名字是什么)",
        query,
    )
    if not match:
        return True
    entity = match.group(1).strip()
    generic = {"猫", "猫咪", "狗", "狗狗", "宠物"}
    if entity in generic:
        return True
    entity = _norm(entity)
    for kind in ("猫咪", "猫", "狗狗", "狗", "宠物"):
        entity = entity.replace(kind, "")
    # Unclassified/legacy text cannot establish a different pet identity.
    normalized_statement = _norm(statement)
    return not entity or entity in normalized_statement


def _lexical_features(query: str, candidate: str) -> tuple[float, float]:
    """Return character-bigram Dice and exact normalized phrase match."""
    q, c = _norm(query), _norm(candidate)
    if not q or not c:
        return 0.0, 0.0
    exact = float(q == c or q in c or c in q)
    qgrams = {q[i:i + 2] for i in range(max(1, len(q) - 1))} if len(q) > 1 else {q}
    cgrams = {c[i:i + 2] for i in range(max(1, len(c) - 1))} if len(c) > 1 else {c}
    dice = 2 * len(qgrams & cgrams) / (len(qgrams) + len(cgrams))
    return dice, exact


def _relevance_clauses(query: str) -> tuple[Any, ...]:
    """Parse action meaning for relevance, including non-executable phrasing.

    Question, quote, and negation wrappers are removed only for the semantic
    parse. This is deliberately not an authorization decision.
    """
    # action_intent currently treats the bare phrase ``左转头`` as a track
    # turn. Do not hard-filter from that known parser ambiguity.
    if re.search(r"[左右]转头", query) and action_policy._head_yaw_request(query) is None:
        return ()
    parsed = action_intent.parse_action_intent(query)
    if parsed.clauses and parsed.rejection_reason is None:
        return parsed.clauses
    # The command parser correctly classifies questions, quotations and
    # negations as no_action. For retrieval, recover the mentioned motion so a
    # wrong-direction action does not crowd out the relevant candidate.
    cleaned = re.sub(r"[“”\"「」『』‘’'?？]", "", query)
    cleaned = re.sub(r"(?:他说|她说|有人说|朋友说|同事说|请问|能不能|可以不可以|可不可以)", "", cleaned)
    cleaned = re.sub(r"(?:不要|別|别|不许|不准|禁止|不想|不需要|不用|不能)", "", cleaned)
    cleaned = re.sub(r"(?:吗|么|呢)[。.!！]*$", "", cleaned)
    recovered = action_intent.parse_action_intent(cleaned)
    if recovered.clauses and recovered.rejection_reason is None:
        return recovered.clauses
    return ()


def _action_relevance_mismatch(query: str, memory: Mapping[str, Any]) -> bool:
    clauses = _relevance_clauses(query)
    action = memory.get("action")
    if not clauses or not isinstance(action, Mapping):
        return False
    # Compare track turns and head turns in their own channels.
    track_requested = {c.direction for c in clauses if c.direction and c.kind in {"move", "turn"}}
    head_requested = {c.direction for c in clauses if c.direction and c.kind == "look"}
    head_shake_requested = any(c.kind == "shake_head" for c in clauses)
    action_directions = action_policy._action_directions(action)
    head_directions = action_policy._action_head_yaw_directions(action)
    active = action_policy._active_action_joints(action)
    requested_parts = {c.body_part for c in clauses if c.body_part}
    arm_requested = {part for part in requested_parts if part and "arm" in part}
    head_yaw_requested = bool(head_requested or "head_yaw" in requested_parts)
    lift_kinds = {c.kind for c in clauses if c.body_part == "head_lift"}
    head_lift_requested = bool(lift_kinds)
    # A candidate is classifiable only when it has an actual non-neutral
    # motion channel. A static/neutral keyframe is not evidence of a mismatch.
    recognized = bool(action_directions or head_directions or active)
    compatible = False
    if track_requested and action_directions:
        compatible |= bool(track_requested & action_directions)
    if head_yaw_requested and head_directions:
        compatible |= bool(head_requested & head_directions)

    actual_arms = {j for j in active if j.startswith(("left_arm_", "right_arm_"))}
    if arm_requested and actual_arms:
        if "left_arm" in arm_requested and any(j.startswith("left_arm_") for j in actual_arms):
            compatible = True
        if "right_arm" in arm_requested and any(j.startswith("right_arm_") for j in actual_arms):
            compatible = True
        if "both_arms" in arm_requested and actual_arms:
            compatible = True
        if "unspecified_arm" in arm_requested and actual_arms:
            compatible = True
    if head_yaw_requested and "head_yaw" in active and head_directions:
        if head_shake_requested:
            compatible |= head_directions == {"left", "right"}
        else:
            compatible |= bool(not head_requested or head_requested & head_directions)
    if head_lift_requested and "head_lift" in active:
        neutral = action_policy.action_model.JOINT_NEUTRAL
        lift_values = [frame.get("joints", {}).get("head_lift")
                       for frame in action.get("keyframes", [])
                       if isinstance(frame, Mapping) and isinstance(frame.get("joints"), Mapping)
                       and isinstance(frame.get("joints", {}).get("head_lift"), (int, float))]
        goes_up = any(value > neutral for value in lift_values)
        goes_down = any(value < neutral for value in lift_values)
        if "head_up" in lift_kinds and goes_up:
            compatible = True
        if "head_down" in lift_kinds and goes_down:
            compatible = True
        if "nod" in lift_kinds and (goes_up or goes_down):
            compatible = True
    # Only reject a candidate if its known action channel is wholly contrary
    # to a parsed request. Composite requests keep any partially relevant
    # candidate; final action coverage remains the caller's responsibility.
    return recognized and not compatible


def _candidate_allowed(query: str, memory: Mapping[str, Any], *, query_topics: set[str]) -> bool:
    # This is a relevance-only direction/part filter. It never calls the
    # execution authorization API and cannot authorize a returned candidate.
    if _action_relevance_mismatch(query, memory):
        return False

    if query_topics:
        text = _memory_text(memory)
        candidate_topics = set(fact_recall.indexable_fact_topics(text))
        # Only apply a topic hard-filter if the candidate itself declares a
        # topic. Unclassified/legacy records remain candidates for recall.
        family_scope = "family_member_name" in query_topics
        query_role = fact_recall._family_role(query)
        candidate_role = fact_recall._family_role(text)
        if candidate_role and "family_member_name" not in query_topics and candidate_role != query_role:
            # A relative's fact cannot satisfy a self fact. When the query
            # names a relative, only the matching relative's known fact fits.
            return False
        candidate_is_explicit_self = bool(re.search(
            r"(?:^|[，,。；;\s])(?:我|本人)(?:的|生日|名字|姓名|今年|最|喜欢|住在|来自|是)", text
        ))
        if query_role and candidate_is_explicit_self and "family_member_name" not in query_topics:
            return False
        if family_scope:
            # Existing recall constraints distinguish known family roles. If
            # either role is unknown, preserve the candidate conservatively.
            if query_role and candidate_role and query_role != candidate_role:
                return False
            family_mention = bool(re.search(r"家人|亲属|家属", text))
            if (candidate_topics and "family_member_name" not in candidate_topics
                    and not candidate_role and not family_mention):
                return False
        else:
            compatible_topics = set(query_topics)
            if "pet_name" in compatible_topics:
                compatible_topics.update({"cat_name", "dog_name"})
            if "cat_name" in compatible_topics or "dog_name" in compatible_topics:
                compatible_topics.add("pet_name")
            if candidate_topics and not (compatible_topics & candidate_topics):
                return False
        if query_topics & {"cat_breed", "dog_breed", "cat_name", "dog_name", "pet_name"}:
            if not fact_recall._breed_subject_constraint(query, text):
                return False
            if not _named_pet_constraint(query, text):
                return False
    return True


def rank_candidates(
    query: str,
    candidates: Sequence[Mapping[str, Any]],
    *,
    k: int | None = None,
    min_semantic_score: float | None = None,
) -> list[dict[str, Any]]:
    """Filter and hybrid-rank candidate records without external/model calls.

    Accepts either ``{"memory": ..., "score": cosine}`` records (the current
    Laya shortlist shape) or memory mappings directly. The source ``score`` is
    copied unchanged; ``raw_score`` and ``semantic_score`` alias that raw
    source value while ``ranking_score`` combines it with local lexical
    evidence for ordering. The source may be cosine or a local Dice fallback,
    so consumers must not assume it is always cosine.
    ``min_semantic_score`` (if supplied) is applied only to that raw value.

    Negated, quoted and question-shaped input returns related candidates as
    normal; this function is a relevance stage, never execution authorization.
    """
    text = str(query or "").strip()
    if not text:
        return []
    if min_semantic_score is not None:
        if isinstance(min_semantic_score, bool):
            raise ValueError("min_semantic_score must be a finite number from 0 to 1")
        try:
            min_semantic_score = float(min_semantic_score)
        except (TypeError, ValueError) as exc:
            raise ValueError("min_semantic_score must be a finite number from 0 to 1") from exc
        if not math.isfinite(min_semantic_score) or not 0.0 <= min_semantic_score <= 1.0:
            raise ValueError("min_semantic_score must be a finite number from 0 to 1")
    query_topics = set(fact_recall._query_topics(text))
    ranked: list[dict[str, Any]] = []
    for record in candidates or ():
        if not isinstance(record, Mapping):
            continue
        nested = record.get("memory")
        memory = nested if isinstance(nested, Mapping) else record
        if not _candidate_allowed(text, memory, query_topics=query_topics):
            continue
        raw_score = record.get("score") if nested is not None else record.get("semantic_score")
        if isinstance(raw_score, bool):
            continue
        try:
            semantic = float(raw_score) if raw_score is not None else None
        except (TypeError, ValueError):
            semantic = None
        if semantic is not None and (not math.isfinite(semantic) or not 0.0 <= semantic <= 1.0):
            continue
        if min_semantic_score is not None and (semantic is None or semantic < min_semantic_score):
            continue
        candidate_text = _memory_text(memory)
        lexical, exact = _lexical_features(text, candidate_text)
        semantic_part = max(0.0, min(1.0, semantic)) if semantic is not None else lexical
        # Keep this score strictly for ordering. No acceptance threshold is
        # defined here and exact text does not alter raw semantic confidence.
        ranking_score = 0.65 * semantic_part + 0.25 * lexical + 0.10 * exact
        item = dict(record)
        if nested is not None:
            item["memory"] = dict(memory)
        item["semantic_score"] = semantic
        item["raw_score"] = raw_score
        item["ranking_score"] = round(ranking_score, 6)
        item["ranking_features"] = {
            "lexical_dice": round(lexical, 6),
            "exact_text_match": bool(exact),
        }
        ranked.append(item)
    ranked.sort(key=lambda item: (
        item["ranking_score"],
        item.get("semantic_score") if item.get("semantic_score") is not None else -1.0,
    ), reverse=True)
    return ranked[:max(0, int(k))] if k is not None else ranked


__all__ = ["rank_candidates"]
