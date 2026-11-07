"""Small, deterministic helpers for bounding serialized agent requests.

The limits here count JSON characters, not provider tokens. They are intended
to prevent unexpectedly large payloads while leaving semantic truncation to
the caller.
"""

from __future__ import annotations

import json
import math
from typing import Any, Mapping

DEFAULT_SERIALIZED_CONTEXT_MAX_CHARS = 60000
DEFAULT_IMPLICIT_SCAN_BATCH_MAX_CHARS = 50000


def strict_nonnegative_int(value: Any, default: int, *, maximum: int) -> int:
    """Accept only actual integers or canonical integer strings; bool is invalid."""
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        number = value
    elif isinstance(value, str):
        text = value.strip()
        if not text or text in ("+", "-"):
            return default
        digits = text[1:] if text[0] in "+-" else text
        if not digits.isdigit():
            return default
        try:
            number = int(text)
        except (ValueError, OverflowError):
            return default
    else:
        # Reject floats (including integral floats), NaN and infinity.
        if isinstance(value, float) and not math.isfinite(value):
            return default
        return default
    if number < 0:
        return default
    return number if number <= maximum else default


def serialized_request_chars(messages: Any, tools: Any) -> int:
    """Count compact UTF-8-independent JSON characters for messages and tools."""
    encoded = json.dumps(
        {"messages": messages, "tools": tools},
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    )
    return len(encoded)


def serialized_budget_config(config: Mapping[str, Any] | None) -> tuple[bool, int, int]:
    section: Any = config.get("agent") if isinstance(config, Mapping) else None
    if not isinstance(section, Mapping):
        section = config if isinstance(config, Mapping) else {}
    enabled_value = section.get("context_budget_enabled", True)
    enabled = enabled_value is not False
    total = strict_nonnegative_int(
        section.get("serialized_context_max_chars", DEFAULT_SERIALIZED_CONTEXT_MAX_CHARS),
        DEFAULT_SERIALIZED_CONTEXT_MAX_CHARS,
        maximum=2_000_000,
    )
    batch = strict_nonnegative_int(
        section.get("implicit_scan_batch_max_chars", DEFAULT_IMPLICIT_SCAN_BATCH_MAX_CHARS),
        DEFAULT_IMPLICIT_SCAN_BATCH_MAX_CHARS,
        maximum=500_000,
    )
    if batch == 0:
        batch = DEFAULT_IMPLICIT_SCAN_BATCH_MAX_CHARS
    return enabled, total, batch
