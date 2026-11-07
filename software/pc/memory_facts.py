"""Small deterministic fact semantics shared by the person index.

This module deliberately handles only explicit Chinese date cues and relations;
unsupported language stays unknown instead of being guessed.
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from typing import Any


def parse_temporal(text: str, recorded_at: str = "", fact_type: str = "fact") -> dict[str, Any]:
    """Parse a narrow set of dates relative to the source turn timestamp.

    Separates the date phrase's range from the fact's validity interval.
    Relative dates resolve only when the source timestamp is parseable. A
    state fact (for example, residence) starts at the mentioned date and stays
    open until another state fact supersedes it; an event uses its occurrence
    range as its validity range.
    """
    text = str(text or "")
    out = {"time_start": None, "time_end": None, "valid_from": None, "valid_to": None,
           "temporal_kind": "fact", "precision": "unknown"}
    if re.search(r"计划|打算|准备|将要|想要|以后会|明天|后天|下周|下个月|将来|约定", text):
        out["temporal_kind"] = "future_plan"
        return out
    dt = None
    raw = str(recorded_at or "")
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00")).date()
    except (ValueError, TypeError):
        try:
            dt = date.fromisoformat(raw[:10])
        except (ValueError, TypeError):
            pass
    exact = re.search(r"(?P<y>19\d{2}|20\d{2})年(?P<m>\d{1,2})月(?P<d>\d{1,2})日?", text)
    if exact:
        try:
            day = date(int(exact['y']), int(exact['m']), int(exact['d'])).isoformat()
            out.update(time_start=day, time_end=day, precision="day")
        except ValueError:
            pass
        return _validity_projection(out, fact_type)
    month = re.search(r"(?P<y>19\d{2}|20\d{2})年(?P<m>\d{1,2})月", text)
    if month:
        try:
            y, m = int(month['y']), int(month['m'])
            start = date(y, m, 1)
            end = date(y + (m == 12), 1 if m == 12 else m + 1, 1) - timedelta(days=1)
            out.update(time_start=start.isoformat(), time_end=end.isoformat(), precision="month")
        except ValueError:
            pass
        return _validity_projection(out, fact_type)
    cue = re.search(r"昨天|前天|今天|上周(?:末)?|去年|上个月|今年", text)
    if not cue or dt is None:
        if "现在" in text and dt is not None:
            out.update(time_start=dt.isoformat(), time_end=dt.isoformat(), precision="day")
        return _validity_projection(out, fact_type)
    token = cue.group()
    if token == "昨天":
        d = dt - timedelta(days=1); end = d; precision = "day"
    elif token == "前天":
        d = dt - timedelta(days=2); end = d; precision = "day"
    elif token == "今天":
        d = dt; end = d; precision = "day"
    elif token in ("去年", "今年"):
        year = dt.year - (token == "去年")
        d, end, precision = date(year, 1, 1), date(year, 12, 31), "year"
    elif token == "上个月":
        year = dt.year - (dt.month == 1); month = 12 if dt.month == 1 else dt.month - 1
        d = date(year, month, 1)
        end = date(year + (month == 12), 1 if month == 12 else month + 1, 1) - timedelta(days=1)
        precision = "month"
    elif token == "上周末":
        monday = dt - timedelta(days=dt.weekday() + 7)
        d, end, precision = monday + timedelta(days=5), monday + timedelta(days=6), "weekend"
    else:
        d = dt - timedelta(days=dt.weekday() + 7)
        end, precision = d + timedelta(days=6), "week"
    out.update(time_start=d.isoformat(), time_end=end.isoformat(), precision=precision)
    return _validity_projection(out, fact_type)


def _validity_projection(value: dict[str, Any], fact_type: str) -> dict[str, Any]:
    """Keep compatibility fields while applying event/state semantics."""
    value["valid_from"] = value["time_start"]
    if fact_type == "state":
        value["valid_to"] = None
    else:
        value["valid_to"] = value["time_end"]
    if fact_type == "event":
        value["temporal_kind"] = "event"
    return value


def evidence_envelope(row: Any, entity_id: str, *, predicate: str | None = None,
                      scope: str | None = None) -> dict[str, Any]:
    """Return a stable, source-bearing evidence object from a SQLite row/mapping."""
    get = row.__getitem__
    return {
        "evidence_id": str(get("evidence_id")), "entity_id": entity_id,
        "predicate": predicate if predicate is not None else get("topic"),
        "object_value": get("object_value") if "object_value" in row.keys() else get("value"),
        "scope": scope if scope is not None else (get("scope") if "scope" in row.keys() else get("topic")),
        "recorded_at": get("recorded_at") if "recorded_at" in row.keys() else get("timestamp"),
        "time_start": get("time_start") if "time_start" in row.keys() else None,
        "time_end": get("time_end") if "time_end" in row.keys() else None,
        "valid_from": get("valid_from") if "valid_from" in row.keys() else None,
        "valid_to": get("valid_to") if "valid_to" in row.keys() else None,
        "temporal_kind": get("temporal_kind") if "temporal_kind" in row.keys() else "fact",
        "precision": get("temporal_precision") if "temporal_precision" in row.keys() else "unknown",
        "source_turn_id": int(get("turn_id") if "turn_id" in row.keys() else get("source_turn_id")),
        "source_hash": get("source_hash"), "source_text": get("text"), "status": get("status"),
        "source_start": int(get("source_start")) if "source_start" in row.keys() else None,
        "source_end": int(get("source_end")) if "source_end" in row.keys() else None,
    }
