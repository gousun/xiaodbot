"""Strict configuration flags for LayaClient retrieval optimizations."""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any


def laya_client_flag_kwargs(config: Mapping[str, Any] | None) -> dict[str, bool]:
    """Return only cache/ranking switches with conservative JSON-bool parsing.

    A missing cache flag preserves the client default (enabled); malformed
    values disable it. Candidate ranking remains opt-in unless exactly true.
    """
    section = config if isinstance(config, Mapping) else {}
    return {
        "embedding_cache_enabled": section.get("embedding_cache_enabled", True) is True,
        "candidate_ranking_enabled": section.get("candidate_ranking_enabled", False) is True,
    }
