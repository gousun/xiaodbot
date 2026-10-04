"""HTTP client for the resident Laya service + multi-level index routing
(ROBOT-PROCESSING-STAGE §4 / §4.5).

Two concerns:

* :class:`LayaClient` — stdlib-only (``urllib.request``) HTTP client for
  :mod:`laya_service` (``127.0.0.1:7861``).  Every failure mode (unreachable,
  timeout, non-200, ``ok: false``) raises :class:`LayaError`; callers (the
  pipeline) decide how to degrade, nothing here silently swallows errors.
* :meth:`LayaClient.route_text` — the multi-level memory-index walk: from the
  root, each level packs the children of the current node as a ``choice``
  question plus a ``need_agent`` ``noul`` question into ONE Laya call, picks
  the chosen child, and repeats until a leaf with memories (HIT) or a
  threshold/depth/existence rule says MISS (see ``RouteResult``).  Per-level
  gating follows design §4.6: raw top probability ``p1`` must clear
  ``max(min_top_prob, 1.5/max(n_options, 2))`` AND beat the runner-up by
  ``min_margin_ratio``; Laya's ``confidence`` is display-only and gates only
  in degraded mode (when ``probabilities`` are missing).

Laya is never imported here (this module runs in the system Python);
questions follow Laya's own schema — ``{"type": "choice", "instructions":
..., "criteria": {label: description}}`` / ``{"type": "noul", "instructions":
...}`` — as verified against ``F:\\laya`` sources.

Stdlib only, mirroring :mod:`protocol` and :mod:`memory_store`.
"""

from __future__ import annotations

import json
import socket
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Mapping

DEFAULT_BASE_URL = "http://127.0.0.1:7861"
DEFAULT_TIMEOUT = 10.0

# Uniform-probability floor (design §4.6): the scaled part of the top-prob
# floor is 1.5 / n_options.  The denominator is clamped to >= 2 because
# 1.5/1 = 1.5 would make single-candidate levels impossible to pass (a forced
# choice is at least as decisive as a binary one); n >= 3 values are unchanged.
_UNIFORM_FLOOR_SCALE = 1.5

# Routing defaults (design §11 + §4.6); config.json's "laya" section overrides
# these.  Connection keys ("enabled"/"base_url"/"timeout") configure the CLIENT
# itself and are read by the pipeline, not by route_text.
DEFAULT_CONFIG: dict[str, Any] = {
    "max_depth": 4,
    "min_top_prob": 0.25,
    "min_margin_ratio": 1.5,
    "need_agent_threshold": 0.5,
    "shortlist_k": 20,
    "use_shortlist": True,
    # Legacy key (design §4.6): still read for compatibility with old
    # config.json files, but NOT used in gating — Laya's `confidence` is
    # display-only (trace) because it is uncalibrated for >=11 options.
    "confidence_threshold": 0.45,
}

ROUTE_INSTRUCTIONS = "根据用户这句话的意思，从候选分类中选出最匹配的一个分类。"
NEED_AGENT_INSTRUCTIONS = (
    "判断用户这句话是否超出已有记忆索引所能覆盖的范围、需要更聪明的 agent 介入处理；"
    "超出为 true，未超出为 false。"
)


class LayaError(Exception):
    """The Laya service is unreachable, timed out, or answered with an error."""


@dataclass
class RouteResult:
    """Outcome of one multi-level index walk.

    ``confidence`` is the confidence of the LAST evaluated level (0.0 when no
    level ran); ``path`` is only set on HIT; ``trace`` records one entry per
    evaluated level for the UI route visualisation.
    """

    hit: bool
    path: str | None
    memory: dict[str, Any] | None
    confidence: float
    need_agent: bool
    trace: list[dict[str, Any]] = field(default_factory=list)
    reason: str = ""


def load_config(path: str = "config.json") -> dict[str, Any]:
    """Read config.json's ``laya`` section, defaults filled from DEFAULT_CONFIG.

    Routing keys (max_depth / confidence_threshold / need_agent_threshold /
    shortlist_k / use_shortlist) feed :meth:`LayaClient.route_text`; connection
    keys (enabled / base_url / timeout) are for building the client itself.
    """
    with open(path, "r", encoding="utf-8") as fh:
        full = json.load(fh)
    section = full.get("laya", {}) if isinstance(full, dict) else {}
    merged = dict(DEFAULT_CONFIG)
    if isinstance(section, dict):
        merged.update(section)
    return merged


# 每层固定追加的「逃生项」。没有它时，某层只有一个候选 → Laya 的 top 概率恒为 1.00，
# 阈值形同虚设，任何输入都会被强行命中。0016 实测：用户说「往前开一点然后左转」，
# 却命中了 greeting/wave，动作被配成挥手。
NONE_LABEL = "__none__"
NONE_DESCRIPTION = "以上都不属于，这是一个全新的、和现有分类都不同的意图"
# 该层只有 1 个真实候选（+逃生项）时属于低信息量场景，收紧门槛
TWO_WAY_MIN_PROB = 0.75


class LayaClient:
    """Thin stdlib-only HTTP client for laya_service (design §2)."""

    def __init__(self, base_url: str = DEFAULT_BASE_URL, timeout: float = DEFAULT_TIMEOUT) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def health(self) -> dict[str, Any]:
        """``GET /health``; raises :class:`LayaError` on any failure."""
        return self._request("GET", "/health")

    def decide(
        self,
        state: Any,
        questions: Mapping[str, Any],
        shortlist: Mapping[str, Any] | None = None,
        model: str | None = None,
    ) -> dict[str, Any]:
        """``POST /decide``; returns the full response body (answers/routing/
        shortlist/latency_ms); raises :class:`LayaError` on any failure."""
        payload = {"state": state, "questions": dict(questions), "model": model, "shortlist": shortlist}
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        return self._request("POST", "/decide", body=body)

    # --- multi-level index routing (design §4 / §4.5) --------------------

    def route_text(self, text: str, store: Any, config: Mapping[str, Any] | None = None) -> RouteResult:
        """Walk the memory index tree level by level with Laya choosing.

        Per-level gate (design §4.6): the raw top probability ``p1`` must be
        >= ``max(min_top_prob, 1.5/max(n_options, 2))`` and >=
        ``min_margin_ratio`` * p2 (margin skipped with a single candidate).
        When ``probabilities`` are missing the gate degrades to Laya's
        ``confidence`` vs ``min_top_prob`` (trace marks ``degraded=True``).

        ``store`` is a :class:`memory_store.MemoryStore` (read-only here:
        hit counting and logging stay with the pipeline).  Raises
        :class:`LayaError` when the service is unusable — degradation is the
        caller's decision.
        """
        cfg = _merge_config(config)
        trace: list[dict[str, Any]] = []
        if not store.all_paths():
            return RouteResult(False, None, None, 0.0, False, trace, "索引为空")
        current = ""
        level = 0
        confidence = 0.0
        need_agent = False
        while True:
            children = store.list_children(current or None)
            if not children:
                break  # current is a leaf (an empty tree was excluded above)
            level += 1
            if level > int(cfg["max_depth"]):
                return RouteResult(False, None, None, confidence, need_agent, trace, "超过最大深度")
            # 0028：空 description 的节点用兜底描述（label+子节点+记忆），绝不把空串传给
            # Laya——空描述的选项在路由竞争中必败，用户会看到「写入记忆后仍然 MISS」。
            criteria: dict[str, str] = {}
            desc_fallbacks: list[str] = []
            for child in children:
                description = child.get("description")
                description = description.strip() if isinstance(description, str) else ""
                if description:
                    criteria[child["label"]] = description
                else:
                    criteria[child["label"]] = _fallback_node_description(store, child)
                    desc_fallbacks.append(child["label"])
            questions = {
                "bucket": {
                    "type": "choice",
                    "instructions": ROUTE_INSTRUCTIONS,
                    "criteria": {
                        **criteria,
                        # 逃生项：让模型有权说「都不属于」，避免树小就乱命中
                        NONE_LABEL: NONE_DESCRIPTION,
                    },
                },
                "need_agent": {"type": "noul", "instructions": NEED_AGENT_INSTRUCTIONS},
            }
            shortlist = None
            if cfg["use_shortlist"] and len(children) > int(cfg["shortlist_k"]):
                shortlist = {"enabled": True, "k": int(cfg["shortlist_k"])}
            result = self.decide(text, questions, shortlist=shortlist)
            answers = result.get("answers", {})
            bucket = answers.get("bucket", {})
            choice = bucket.get("choice")
            probabilities = dict(bucket.get("probabilities") or {})
            confidence = _as_float(bucket.get("confidence"), 0.0)
            need_prob = _as_float(answers.get("need_agent", {}).get("noul"), 0.0)
            if need_prob >= float(cfg["need_agent_threshold"]):
                need_agent = True
            chosen = next((child for child in children if child["label"] == choice), None)
            # 候选数要算上逃生项（它也是模型可选项之一）
            n_options = _effective_n_options(len(children) + 1, result.get("shortlist"))
            p1 = _numeric(probabilities.get(choice)) if choice is not None else None
            other_values = (
                _numeric(value) for key, value in probabilities.items() if key != choice
            )
            p2 = max((value for value in other_values if value is not None), default=None)
            # Design §4.6: decide on the RAW top probability.  Laya's
            # `confidence` is a normalized-entropy value, uncalibrated for
            # >=11 options — display-only, and only gates in degraded mode.
            degraded = p1 is None  # missing/invalid probabilities -> fall back
            p_min = max(float(cfg["min_top_prob"]), _UNIFORM_FLOOR_SCALE / max(n_options, 2))
            if choice == NONE_LABEL:
                passed = False
                fail_reason = f"第 {level} 层选择了逃生项：不属于任何已有分类"
            elif chosen is None:
                passed = False
                fail_reason = f"第 {level} 层未能选出有效子节点"
            elif degraded:
                passed = confidence >= float(cfg["min_top_prob"])
                fail_reason = (
                    f"第 {level} 层概率不足（降级判定：缺 probabilities，confidence={confidence:g}）"
                )
            elif p1 < p_min:
                passed = False
                fail_reason = f"第 {level} 层概率不足（p1={p1:g} < {p_min:g}）"
            elif len(children) == 1 and p1 < TWO_WAY_MIN_PROB:
                # 只有一个真实候选时 top 概率天然虚高，收紧到 0.75
                passed = False
                fail_reason = (
                    f"第 {level} 层仅一个真实候选且概率不足"
                    f"（p1={p1:g} < {TWO_WAY_MIN_PROB:g}）"
                )
            elif p2 is not None and p1 < float(cfg["min_margin_ratio"]) * p2:
                passed = False
                fail_reason = f"第 {level} 层与次高项差距不够（p1={p1:g}, p2={p2:g}）"
            else:
                passed = True
                fail_reason = ""
            trace.append(
                {
                    "level": level,
                    "parent": current,
                    "criteria": [child["label"] for child in children],
                    "choice": choice,
                    "confidence": confidence,
                    "probabilities": probabilities,
                    "need_agent_prob": need_prob,
                    "desc_fallbacks": desc_fallbacks,
                    "p1": p1,
                    "p2": p2,
                    "n_options": n_options,
                    "pass": passed,
                    "degraded": degraded,
                    "reason": fail_reason,
                }
            )
            if not passed:
                return RouteResult(False, None, None, confidence, need_agent, trace, fail_reason)
            current = chosen["path"]
        memories = store.find_memories(current)
        if not memories:
            return RouteResult(False, None, None, confidence, need_agent, trace, "叶子下没有记忆")
        best = max(memories, key=lambda memory: memory["hit_count"])
        return RouteResult(True, current, best, confidence, need_agent, trace, f"命中记忆「{best['title']}」")

    # --- internals ---------------------------------------------------------

    def _request(self, method: str, path: str, body: bytes | None = None) -> dict[str, Any]:
        headers = {"Accept": "application/json"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(self.base_url + path, data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                status = response.status
                raw = response.read()
        except urllib.error.HTTPError as exc:
            try:
                detail = _error_detail(exc.read())
            except Exception:
                detail = ""
            raise LayaError(f"laya service HTTP {exc.code}{detail}") from exc
        except (urllib.error.URLError, socket.timeout, OSError) as exc:
            raise LayaError(f"laya service unreachable: {exc}") from exc
        if status != 200:
            raise LayaError(f"laya service HTTP {status}{_error_detail(raw)}")
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise LayaError(f"laya service returned invalid JSON: {exc}") from exc
        if not isinstance(data, dict):
            raise LayaError("laya service returned a non-object JSON body")
        if data.get("ok") is not True:
            raise LayaError(f"laya service error: {data.get('error') or 'unknown error'}")
        return data


def _merge_config(config: Mapping[str, Any] | None) -> dict[str, Any]:
    """DEFAULT_CONFIG overridden by known keys from ``config``; unknown keys
    (e.g. connection settings or typos) fall back to the defaults."""
    merged = dict(DEFAULT_CONFIG)
    if config:
        merged.update({key: value for key, value in config.items() if key in DEFAULT_CONFIG})
    return merged


def _as_float(value: Any, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _numeric(value: Any) -> float | None:
    """``float(value)`` for real numbers, else ``None`` (bools excluded)."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return None


def _effective_n_options(children_count: int, shortlist_meta: Any) -> int:
    """How many options Laya actually scored this level (design §4.5/§4.6).

    Usually the children count, but when the service ran the embedding
    shortlist the choice was scored over the kept labels only — the
    probability floor must use that reduced count, not the full one.
    """
    if isinstance(shortlist_meta, dict):
        meta = shortlist_meta.get("bucket")
        if isinstance(meta, dict) and meta.get("passthrough") is False:
            kept = meta.get("labels")
            if isinstance(kept, list) and kept:
                return min(children_count, len(kept))
    return children_count


def _fallback_node_description(store: Any, node: Mapping[str, Any]) -> str:
    """0028：为空 description 的索引节点生成兜底描述（只读，不写库）。

    组成：label + 子节点 label（最多 5 个）+ 直接挂着的记忆 title（最多 5 个）；
    什么都没有 → 「与 <label> 相关的内容」。形如
    ``movement（涉及：forward）；相关记忆：向前走``。
    绝不允许把空字符串传给 Laya——空描述的选项在路由竞争中必败。"""
    label = str(node.get("label") or "").strip() or str(node.get("path") or "").strip()
    child_labels: list[str] = []
    for child in store.list_children(node.get("path") or None) or []:
        child_label = str(child.get("label") or "").strip()
        if child_label:
            child_labels.append(child_label)
        if len(child_labels) >= 5:
            break
    memory_titles: list[str] = []
    node_path = str(node.get("path") or "").strip()
    if node_path:
        # 含子孙节点（简报示例：movement 下无直接记忆，但 movement/forward 有 → 也要出现）
        for memory in store.find_memories(node_path, include_descendants=True) or []:
            title = str(memory.get("title") or "").strip()
            if title:
                memory_titles.append(title)
            if len(memory_titles) >= 5:
                break
    if child_labels and memory_titles:
        return f"{label}（涉及：{'、'.join(child_labels)}）；相关记忆：{'、'.join(memory_titles)}"
    if child_labels:
        return f"{label}（涉及：{'、'.join(child_labels)}）"
    if memory_titles:
        return f"{label}（相关记忆：{'、'.join(memory_titles)}）"
    return f"与 {label} 相关的内容"


def _error_detail(raw: bytes) -> str:
    """Extract the service's ``error`` message from a JSON error body."""
    if not raw:
        return ""
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return ""
    if isinstance(data, dict) and data.get("error"):
        return f" ({data['error']})"
    return ""
