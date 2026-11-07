"""Small, deterministic fusion layer for independently ranked memory evidence."""
from __future__ import annotations

from collections.abc import Mapping
from datetime import date, timedelta
import re
from typing import Any

_HISTORY = re.compile(r"以前|过去|曾经|之前|当时|历史|那时|去年|上周|上个月|几年前")
_FUTURE = re.compile(r"以后|将来|未来|计划|打算|准备|明天|下周|下个月|明年")
_RRF_K = 60


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _source_key(row: Mapping[str, Any]) -> tuple[Any, ...]:
    turn_id = row.get("source_turn_id")
    if turn_id is None:
        turn_id = row.get("turn_id")
    source_identity = _text(row.get("source_identity")) or "conversation"
    text = re.sub(r"\s+", " ", _text(row.get("text")).strip())
    start = row.get("source_start", row.get("start_offset"))
    end = row.get("source_end", row.get("end_offset"))
    if turn_id is not None and text:
        return ("turn", source_identity, str(turn_id), start, end, text)
    memory_id = row.get("source_memory_id", row.get("memory_id"))
    if memory_id is not None and text:
        return ("memory", source_identity, str(memory_id), text)
    evidence_id = _text(row.get("evidence_id"))
    return ("evidence", _text(row.get("source_type")), evidence_id or text)


def _verified_relation_source_key(row: Mapping[str, Any]) -> tuple[Any, ...] | None:
    """Return a source key only for a complete, source-verifiable typed edge."""
    turn_id = row.get("source_turn_id")
    if turn_id is None:
        turn_id = row.get("turn_id")
    start, end = row.get("source_start"), row.get("source_end")
    text = _text(row.get("text"))
    if (not _text(row.get("evidence_id")) or not _text(row.get("source_hash"))
            or type(turn_id) is not int or type(start) is not int or type(end) is not int
            or start < 0 or end < start or end - start != len(text) or not text
            or not _text(row.get("from_entity_id")) or not _text(row.get("to_entity_id"))
            or not _text(row.get("relation_type"))):
        return None
    return _source_key(row)


def _fusion_key(row: Mapping[str, Any]) -> tuple[Any, ...]:
    key = _source_key(row)
    if _text(row.get("source_type")) == "person_relation":
        # One utterance may support more than one edge. Keep distinct typed
        # endpoints visible so the answer layer can detect ambiguity.
        return (*key, "edge", _text(row.get("from_entity_id")),
                _text(row.get("relation_type")), _text(row.get("to_entity_id")))
    return key


def _date(value: Any) -> date | None:
    raw = _text(value)[:10]
    try:
        return date.fromisoformat(raw)
    except ValueError:
        return None


def _query_window(query: str, today: date | None) -> tuple[date, date] | None:
    if today is None:
        today = date.today()
    raw = _text(query)
    match = re.search(r"(?<!\d)(20\d{2})[-年](\d{1,2})[-月](\d{1,2})日?", raw)
    if match:
        try:
            point = date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
            return point, point
        except ValueError:
            return None
    match = re.search(r"(20\d{2})年", raw)
    if match:
        year = int(match.group(1))
        month_match = re.search(r"20\d{2}年(\d{1,2})月", raw)
        if month_match:
            month = int(month_match.group(1))
            try:
                start = date(year, month, 1)
                end = date(year + (month == 12), month % 12 + 1, 1) - timedelta(days=1)
                return start, end
            except ValueError:
                return None
        return date(year, 1, 1), date(year, 12, 31)
    if "去年" in raw:
        return date(today.year - 1, 1, 1), date(today.year - 1, 12, 31)
    if "上个月" in raw:
        end = date(today.year, today.month, 1) - timedelta(days=1)
        return end.replace(day=1), end
    if "上周" in raw:
        end = today - timedelta(days=today.weekday() + 1)
        return end - timedelta(days=6), end
    return None


def _valid_for_query(row: Mapping[str, Any], historical: bool, future: bool,
                     as_of: tuple[date, date] | None, today: date | None) -> bool:
    status = _text(row.get("status") or "current").lower()
    if status in {"retracted", "revoked", "invalid", "superseded", "deleted"}:
        return False
    if status in {"historical", "expired"} and not historical and as_of is None:
        return False
    valid_from, valid_to = _date(row.get("valid_from")), _date(row.get("valid_to"))
    temporal_kind = _text(row.get("temporal_kind")).lower()
    if future and temporal_kind not in {"plan", "future", "future_plan"}:
        return False
    if temporal_kind in {"plan", "future", "future_plan"} and not future:
        return False
    if valid_from and today and valid_from > today and not future:
        return False
    if not future and valid_from and today and valid_from > today:
        return False
    if historical or as_of:
        if as_of:
            query_start, query_end = as_of
            if _text(row.get("source_type")) == "person_relation" and not valid_from:
                # recorded_at is only an evidence-availability lower bound,
                # never a claim that the relation began on that date.
                recorded_at = _date(row.get("recorded_at"))
                if recorded_at is None or query_start < recorded_at:
                    return False
            if valid_from and query_end < valid_from:
                return False
            if valid_to and query_start > valid_to:
                return False
            # A current-only statement without dates cannot establish a past state.
            if not valid_from and not valid_to and (status in {"current", "active", "conflict"}
                    and today is not None and query_end < today):
                return False
            return status in {"current", "active", "historical", "expired", "conflict"}
        if status in {"historical", "expired"}:
            return True
        return bool(valid_to and (today is None or valid_to < today)) or status == "conflict"
    if valid_to and today and valid_to < today:
        return False
    return status in {"", "current", "active", "unknown", "conflict"}


def _topic_relevant(row: Mapping[str, Any], query: str) -> bool:
    """Avoid spending a small prompt budget on evidence from another topic."""
    q = _text(query)
    topic = (_text(row.get("topic")) + " " + _text(row.get("scope")) + " " + _text(row.get("relation_type")) + " "
             + _text(row.get("text"))).lower()
    is_relation = row.get("source_type") == "person_relation" or "relationship" in str(row.get("source_type", ""))
    preference_match = re.search(r"(?:喜欢|爱吃|爱喝|偏好)([^，。；;！？!?、\s]{1,16})", q)
    requested_object = _text(preference_match.group(1)) if preference_match else ""
    requested_object = re.sub(r"(?:吗|呢|吧|啊|呀|嘛)+$", "", requested_object)
    requested_object = re.sub(r"^(?:吃|喝|选择|选)", "", requested_object)
    if re.match(r"^(?:什么|哪|哪些|啥)", requested_object):
        requested_object = ""
    if re.search(r"水果", q) and not requested_object:
        if not re.search(r"fruit|水果|preference:fruit", topic):
            return False
    if re.search(r"饮料|咖啡|喝什么|什么茶|茶", q) and not requested_object:
        # Only reject a clearly different scoped category. Generic preference
        # rows and unclassified items remain eligible for broad drink queries.
        if re.search(r"preference:fruit|水果", topic):
            return False
    if (requested_object and not requested_object.startswith(("什么", "哪", "哪些", "啥"))
            and not re.search(r"^(?:什么|哪|哪些|啥)", requested_object)):
        row_object = _text(row.get("object_value"))
        if row_object and row_object not in requested_object:
            return False
        if not row_object and requested_object not in _text(row.get("text")):
            return False
    if not _text(row.get("topic")) and not is_relation:
        return True  # legacy evidence may have no topic; keep it attributable and usable
    if re.search(r"住哪|住在哪里|住所|住址|搬到|搬去|现在住|居住", q):
        return (not is_relation and bool(re.search(r"住|居住|住所|地址|地点|搬|计划|行程|location|residence|plan", topic)))
    if re.search(r"去上海|去北京|去哪里|到哪里|来了吗|去了吗|已经去|是否去|有没有去|出发|到达", q):
        return (not is_relation and bool(re.search(r"旅行|出行|到访|地点|行程|计划|活动|visit|travel|location|plan", topic)))
    if re.search(r"喜欢|偏好|口味|爱吃|爱喝|水果|咖啡|饮料", q):
        return (not is_relation and bool(re.search(r"preference|喜欢|偏好|口味|食物|水果|饮料|咖啡|taste", topic)))
    if re.search(r"同事|朋友|关系|是什么人|什么关系", q):
        return is_relation or bool(re.search(r"identity|关系|同事|朋友", topic))
    if re.search(r"一起|共同|参加|参与|活动|展会|展览|聚会", q):
        return bool(re.search(r"活动|共同|一起|事件|展会|展览|聚会|event|activity", topic))
    return True


def _has_retracted_scope(row: Mapping[str, Any], entity: Mapping[str, Any]) -> bool:
    topic = _text(row.get("topic")).lower()
    scope = _text(row.get("scope")).lower()
    global_topics = {_text(value).lower() for value in entity.get("retracted_topics", [])
                     if isinstance(value, str)}
    if topic and topic in global_topics:
        return True
    revoked_scopes = {_text(value).lower() for value in entity.get("retracted_scopes", [])
                      if isinstance(value, str)}
    if scope and any(scope == revoked or scope.startswith(revoked + ":")
                     or revoked.startswith(scope + ":") for revoked in revoked_scopes):
        return True
    retracted_objects = entity.get("retracted_objects", [])
    if not isinstance(retracted_objects, list):
        return False
    value = _text(row.get("object_value"))
    source_text = _text(row.get("text"))
    return any(
        isinstance(item, Mapping)
        and (obj_value := _text(item.get("object_value")))
        and (value == obj_value or (not value and obj_value in source_text))
        and (not topic or not _text(item.get("topic")) or _text(item.get("topic")).lower() == topic)
        and (not _text(item.get("scope")) or not scope or _text(item.get("scope")).lower() == scope
             or scope.startswith(_text(item.get("scope")).lower() + ":"))
        for item in retracted_objects
    )


def _revoked_relation_material(entity: Mapping[str, Any],
                               as_of: tuple[date, date] | None = None) -> tuple[set[str], list[tuple[str, str, str]]]:
    objects = entity.get("retracted_objects") if isinstance(entity.get("retracted_objects"), list) else []
    scopes = entity.get("retracted_scopes") if isinstance(entity.get("retracted_scopes"), list) else []
    relation_scope = any(_text(scope).lower().rsplit(":", 1)[-1] == "relationship" for scope in scopes)
    revoked_values = {
        _text(item.get("object_value")) for item in objects if isinstance(item, Mapping)
        and (_text(item.get("topic")).lower() == "relationship"
             or _text(item.get("scope")).lower().rsplit(":", 1)[-1] == "relationship")
        and _text(item.get("object_value"))
    }
    blocked_ids: set[str] = set()
    signatures: list[tuple[str, str, str]] = []
    relationships = entity.get("relationships") if isinstance(entity.get("relationships"), list) else []
    for relation in relationships:
        if not isinstance(relation, Mapping):
            continue
        target_id = _text(relation.get("to_entity_id"))
        revoked = (relation_scope and (not revoked_values or target_id in revoked_values)) or target_id in revoked_values
        if not revoked:
            continue
        # A normal stop preserves a historical edge before its effective end.
        # A retroactive retraction has no matching valid interval and remains blocked.
        if as_of and _text(relation.get("status")).lower() in {"historical", "expired"}:
            valid_from = (_date(relation.get("valid_from")) or _date(relation.get("recorded_at"))
                          or _date(relation.get("timestamp")))
            valid_to = _date(relation.get("valid_to"))
            if valid_from and valid_to and valid_to >= as_of[1] and valid_from <= as_of[0]:
                continue
        evidence_id = _text(relation.get("evidence_id"))
        if evidence_id:
            blocked_ids.add(evidence_id)
        name = _text(entity.get("name"))
        relation_type = _text(relation.get("relation_type"))
        target_name = _text(relation.get("to_name"))
        if name and relation_type and target_name:
            signatures.append((name, relation_type, target_name))
    return blocked_ids, signatures


def _primary_matches_revoked_relation(row: Mapping[str, Any],
                                      entities: Any,
                                      as_of: tuple[date, date] | None = None) -> bool:
    source_text = _text(row.get("text"))
    evidence_id = _text(row.get("evidence_id"))
    for entity in entities if isinstance(entities, list) else []:
        if not isinstance(entity, Mapping):
            continue
        blocked_ids, signatures = _revoked_relation_material(entity, as_of)
        if evidence_id and evidence_id in blocked_ids:
            return True
        if any(all(term in source_text for term in signature) for signature in signatures):
            return True
    return False


def build_context(query: str, person_context: Any = None, fact_memory: Any = None,
                  primary_memory: Any = None, *, today: date | None = None) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Normalize lanes, remove invalid/duplicate evidence, then fuse by RRF.

    Lanes contribute only rank positions; incomparable lane scores are never added.
    The returned context is a prompt-only snapshot and must not replace index data.
    """
    as_of = _query_window(query, today)
    query_text = _text(query)
    if today is None:
        today = date.today()
    historical = bool(_HISTORY.search(query_text)) or bool(as_of and as_of[1] < today)
    future = bool(_FUTURE.search(query_text)) or bool(as_of and as_of[0] > today)
    lanes: dict[str, list[dict[str, Any]]] = {"primary": [], "person": [], "fact": [], "relationship": []}
    entities = person_context.get("entities", []) if isinstance(person_context, Mapping) else []
    if isinstance(entities, list):
        for entity in entities:
            if not isinstance(entity, Mapping):
                continue
            blocked_relation_ids, _ = _revoked_relation_material(entity, as_of)
            envelopes = {}
            for evidence in entity.get("evidence", []) if isinstance(entity.get("evidence"), list) else []:
                if isinstance(evidence, Mapping):
                    envelopes[_text(evidence.get("evidence_id"))] = evidence
            # A typed, endpoint-anchored relation row is more informative than
            # the generic entity_evidence copy of the same source span. Keep
            # its key even when the relation is later filtered for this query:
            # otherwise a generic row with missing validity could leak through.
            typed_relation_keys = {
                key for relation in entity.get("relationships", [])
                if isinstance(relation, Mapping)
                and _text(relation.get("from_entity_id")) == _text(entity.get("entity_id"))
                and (key := _verified_relation_source_key(relation)) is not None
            } if isinstance(entity.get("relationships"), list) else set()
            for source in entity.get("sources", []) if isinstance(entity.get("sources"), list) else []:
                if not isinstance(source, Mapping):
                    continue
                row = dict(source)
                envelope = envelopes.get(_text(source.get("evidence_id")))
                if isinstance(envelope, Mapping):
                    row.update({key: value for key, value in envelope.items() if value is not None})
                    row.setdefault("text", envelope.get("source_text"))
                row.update(entity_id=entity.get("entity_id"), entity_name=entity.get("name"),
                           qualifier=entity.get("qualifier"), source_type="person")
                if (_source_key(row) not in typed_relation_keys
                        and _text(row.get("evidence_id")) not in blocked_relation_ids
                        and not _has_retracted_scope(row, entity)
                        and _topic_relevant(row, query_text)
                        and _valid_for_query(row, historical, future, as_of, today)):
                    lanes["person"].append(row)
            for rel in entity.get("relationships", []) if isinstance(entity.get("relationships"), list) else []:
                if not isinstance(rel, Mapping):
                    continue
                row = dict(rel)
                # Relationship rows are a distinct lane even when the core
                # reuses a generic person evidence envelope's source_type.
                row["source_type"] = "person_relation"
                row.setdefault("entity_id", row.get("from_entity_id", entity.get("entity_id")))
                row.setdefault("entity_name", entity.get("name"))
                row.setdefault("qualifier", entity.get("qualifier"))
                if (_text(row.get("evidence_id")) not in blocked_relation_ids
                        and not _has_retracted_scope(row, entity)
                        and _topic_relevant(row, query_text)
                        and _valid_for_query(row, historical, future, as_of, today)):
                    lanes["relationship"].append(row)
    if isinstance(fact_memory, Mapping):
        for source in fact_memory.get("sources", []) if isinstance(fact_memory.get("sources"), list) else []:
            if not isinstance(source, Mapping):
                continue
            row = dict(source)
            row.update(entity_id="user", entity_name="用户本人", qualifier="", source_type="fact")
            if _topic_relevant(row, query_text) and _valid_for_query(row, historical, future, as_of, today):
                lanes["fact"].append(row)
    typed_relations_by_source: dict[tuple[Any, ...], list[Mapping[str, Any]]] = {}
    for entity in entities if isinstance(entities, list) else []:
        if not isinstance(entity, Mapping):
            continue
        blocked_ids, _ = _revoked_relation_material(entity, as_of)
        for relation in entity.get("relationships", []) if isinstance(entity.get("relationships"), list) else []:
            if not isinstance(relation, Mapping):
                continue
            key = _verified_relation_source_key(relation)
            if (key is None or _text(relation.get("from_entity_id")) != _text(entity.get("entity_id"))
                    or _text(relation.get("evidence_id")) in blocked_ids):
                continue
            typed_relations_by_source.setdefault(key, []).append(relation)

    if isinstance(primary_memory, Mapping):
        for source in primary_memory.get("sources", []) if isinstance(primary_memory.get("sources"), list) else []:
            if not isinstance(source, Mapping):
                continue
            source_turn_id = source.get("turn_id")
            if source_turn_id is None:
                source_turn_id = source.get("source_turn_id")
            if source_turn_id is None or not _text(source.get("text")):
                continue  # cached replies/notes without attributable original evidence are not facts
            row = dict(source)
            row.update(entity_id="", entity_name="主记忆来源", qualifier="", source_type="primary")
            # A primary quote that is the exact same verified source span as a
            # typed relation must inherit that relation's temporal/status
            # envelope before validity filtering. This cannot create an edge:
            # the edge and endpoints come only from the core relationship lane.
            matching_relations = typed_relations_by_source.get(_source_key(row), [])
            if len(matching_relations) == 1:
                row.update(matching_relations[0])
                row["source_type"] = "person_relation"
            elif matching_relations:
                continue
            scoped_retraction = any(isinstance(entity, Mapping) and _has_retracted_scope(row, entity)
                                    for entity in (entities if isinstance(entities, list) else []))
            if (not scoped_retraction
                    and not _primary_matches_revoked_relation(row, entities, as_of)
                    and _topic_relevant(row, query_text)
                    and _valid_for_query(row, historical, future, as_of, today)):
                lanes["primary"].append(row)

    fused: dict[tuple[Any, ...], dict[str, Any]] = {}
    for lane, rows in lanes.items():
        for position, row in enumerate(rows, 1):
            key = _fusion_key(row)
            item = fused.get(key)
            if item is None:
                item = {**row, "channels": [], "rrf_score": 0.0}
                fused[key] = item
            elif (_text(row.get("source_type")) == "person_relation"
                  and _text(item.get("source_type")) != "person_relation"):
                # Preserve the validated typed edge's endpoint and temporal
                # fields when a generic person/primary lane ranked first.
                channels, score = item["channels"], item["rrf_score"]
                item.update(row)
                item["channels"], item["rrf_score"] = channels, score
            if lane not in item["channels"]:
                item["channels"].append(lane)
                item["rrf_score"] += 1.0 / (_RRF_K + position)
            # Preserve a conflict annotation if any lane reports one.
            if _text(row.get("status")) == "conflict":
                item["status"] = "conflict"
    ordered = sorted(fused.values(), key=lambda row: (-row["rrf_score"],
                    -int(row.get("turn_id", row.get("source_turn_id", 0)) or 0),
                    _text(row.get("evidence_id")), _text(row.get("text"))))
    identity_entities = []
    if isinstance(person_context, Mapping):
        for entity in entities if isinstance(entities, list) else []:
            if not isinstance(entity, Mapping):
                continue
            # Keep only identity resolution and a current, independently verified profile.
            identity = {key: entity.get(key) for key in (
                "entity_id", "name", "qualifier", "matched_terms", "status", "candidates",
                "retracted_topics", "retracted_scopes", "retracted_objects",
                "conflict_topics", "conflict_scopes", "conflict_objects") if key in entity}
            profile = entity.get("profile")
            if isinstance(profile, Mapping) and profile.get("status") == "current":
                relevant = {str(row.get("turn_id", row.get("source_turn_id"))) for row in ordered
                            if row.get("entity_id") == entity.get("entity_id") and row.get("status") == "current"}
                basis = {str(sid) for sid in profile.get("source_turn_ids", [])} if isinstance(
                    profile.get("source_turn_ids"), list) else set()
                if relevant.intersection(basis):
                    identity["profile"] = dict(profile)
            identity_entities.append(identity)
    context = {"version": 1, "entities": identity_entities, "fused_evidence": ordered,
               "identity_entities": [], "query_as_of": ({"from": as_of[0].isoformat(), "to": as_of[1].isoformat()} if as_of else None),
               "historical_query": historical, "future_query": future}
    context["identity_entities"] = identity_entities
    diagnostics = {"candidate_counts": {key: len(value) for key, value in lanes.items()},
                   "valid_candidates": sum(len(value) for value in lanes.values()),
                   "fused_sources": len(ordered), "deduplicated_sources": max(0, sum(len(v) for v in lanes.values())-len(ordered)),
                   "historical_query": historical, "ranking": "rrf", "rrf_k": _RRF_K}
    # Keep ambiguous identity cues even when no evidence survived validity filtering.
    diagnostics["query_as_of"] = ({"from": as_of[0].isoformat(), "to": as_of[1].isoformat()}
                                  if as_of else None)
    diagnostics["future_query"] = future
    return (context if ordered or context["entities"] else None), diagnostics


def without_primary_evidence(context: Any) -> dict[str, Any] | None:
    """Drop primary-only rows; retain cross-lane evidence for attribution/counting."""
    if not isinstance(context, Mapping):
        return None
    result = dict(context)
    rows = context.get("fused_evidence")
    if isinstance(rows, list):
        result["fused_evidence"] = []
        for row in rows:
            if not isinstance(row, Mapping):
                continue
            channels = row.get("channels", [])
            if "primary" not in channels:
                result["fused_evidence"].append(row)
            elif any(channel != "primary" for channel in channels):
                result["fused_evidence"].append({**row, "channels": [c for c in channels if c != "primary"]})
    return result
