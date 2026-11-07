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
import math
import socket
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Mapping

from vector_embedding_cache import EMBEDDING_COMPAT_VERSION, GLOBAL_EMBEDDING_CACHE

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
    # 0029/0030：命中华交叉校验——judge_hit 兜底 overlap 低于该阈值时降级为 MISS
    "miss_on_low_overlap": 0.34,
    # 0030：Laya 同义二次复核（judge_hit 放行后再问一次"是不是同一件事"）
    "use_same_intent_check": True,
    "same_intent_min_prob": 0.6,
    # 0033 (③)：前置分流——kind=answer_only 且置信度达标且无动作词才走便宜直答
    #（fail-safe：默认走 agent；kind 判别方向可能反，必须有正面证据 + 动作词否决）
    # 0039 实测**不可用**，故默认关闭：
    #   - 原顺序下 5 句纯闲聊（今天天气/讲个笑话/你叫什么/谢谢/你好）**全被判成 remember**，
    #     answer_only 一支永不成立 → 便宜路径一次都没走过（A/B: ON 12.0s vs OFF 11.6s）；
    #   - 换 criteria 顺序后闲聊判对了，却把「往前走」这种**动作请求判成可以直接回答**
    #     （危险方向：机器人只会回话、不做动作）。
    # 这与 R3 的 noul、0022 的四分类是同一个失败模式：该 checkpoint 在中文细粒度
    # 意图判别上不可靠且对选项顺序敏感。速度收益改由已验证的三层召回承担。
    # 将来换到可靠的模型/判据时，把这里改回 True 即可重新启用。
    "use_preroute": False,
    "preroute_min_prob": 0.75,
    # 0034：逃生项两段判定——__none__ 的 p1 达到该阈值才算"确信不属于"；
    # 低于阈值（如近义改写时的 0.79~0.81）尝试改选概率最高的真实节点继续走
    "none_override_min_prob": 0.9,
    # 0035：改选落地地板——最佳真实节点 p1 也要 >= 此值才落地，否则保守 MISS
    #（0034 复验：没有地板时 Laya 会在 0.12~0.31 的噪声里瞎挑真实节点）
    "none_fallback_min_prob": 0.25,
    # 0036：单真实候选（n=2）改用相对逃生项占优——0.75 绝对门槛拦掉了 0.62~0.68
    # 的有效信号；要求 p1 >= two_way_min_prob 且 p1 >= two_way_margin_ratio × p_none
    "two_way_min_prob": 0.55,
    "two_way_margin_ratio": 1.2,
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
    # 0033 (③)：前置分流——这句话该 answer_only / action / remember / other 怎么处理，
    # 以及该判定的 top 概率。默认值保证既有构造点不受影响。
    kind: str = ""
    kind_p1: float = 0.0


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


class LayaClient:
    """Thin stdlib-only HTTP client for laya_service (design §2)."""

    def __init__(self, base_url: str = DEFAULT_BASE_URL, timeout: float = DEFAULT_TIMEOUT,
                 embedding_cache_enabled: bool = True,
                 candidate_ranking_enabled: bool = False) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        # Invalid cache configuration must select the legacy path, never enable
        # caching through truthiness (for example, bool("false") is True).
        self.embedding_cache_enabled = embedding_cache_enabled is True
        self.candidate_ranking_enabled = candidate_ranking_enabled is True

    def _embedding_cache_namespace(self) -> str:
        return f"{self.base_url}|{EMBEDDING_COMPAT_VERSION}"

    def _healthy_embedding_namespace(self) -> str | None:
        """Bind cached vectors to the currently serving encoder process."""
        try:
            status = self.health()
        except Exception:  # unavailable health must never authorize stale cache reads
            return None
        if (not isinstance(status, dict) or not status.get("embed_ready")
                or not isinstance(status.get("pid"), int)
                or not isinstance(status.get("device"), str)
                or not isinstance(status.get("loaded"), list)):
            return None
        try:
            signature = json.dumps(
                {"pid": status["pid"], "device": status["device"],
                 "loaded": status["loaded"], "embedding": EMBEDDING_COMPAT_VERSION},
                sort_keys=True, ensure_ascii=False, separators=(",", ":"),
            )
        except (TypeError, ValueError):
            return None
        return f"{self._embedding_cache_namespace()}|{signature}"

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
        kind = ""
        kind_p1 = 0.0
        while True:
            children = store.list_children(current or None)
            if not children:
                break  # current is a leaf (an empty tree was excluded above)
            level += 1
            if level > int(cfg["max_depth"]):
                return RouteResult(False, None, None, confidence, need_agent, trace, "超过最大深度", kind, kind_p1)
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
                # 0033 (③)：前置分流问题——与 bucket/need_agent 同一批，不额外发请求
                "kind": {
                    "type": "choice",
                    "instructions": "用户这句话该怎么处理？",
                    "criteria": {
                        "answer_only": "可以直接回答的普通问题或闲聊，不需要动作、不需要查个人记忆。例：今天天气怎么样、你叫什么、讲个笑话",
                        "action": "要求机器人做身体动作或移动，哪怕句子像招呼。例：挥挥手、往前走、左转、抬手、转个圈、停下",
                        "remember": "用户在介绍自己、表达喜好、或要求你记住某事。例：我叫小明、我喜欢吃苹果、记住我住北京",
                        "other": "其它：需要回忆之前聊过的内容、或意图不明",
                    },
                },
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
            # 0033 (③)：前置分流结果（最后一层的值生效）
            kind_answer = answers.get("kind") or {}
            kind_choice = str(kind_answer.get("choice") or "")
            if kind_choice:
                kind = kind_choice
                kind_p1 = (
                    _numeric((kind_answer.get("probabilities") or {}).get(kind_choice))
                    or _as_float(kind_answer.get("confidence"), 0.0)
                )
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
            two_way = len(children) == 1
            p_none = _numeric((probabilities or {}).get(NONE_LABEL))
            # 0034：逃生项两段判定。p1 达到 none_override_min_prob（默认 0.9）才算
            # "确信不属于"照旧 MISS；否则改选概率最高的真实子节点继续往下走——
            # 下游层的门槛与 judge_hit 守卫都还在，入口放宽不等于绕过校验。
            none_overridden = False
            none_p1 = None
            if choice == NONE_LABEL:
                none_p1 = p1  # 缺概率的降级模式下为 None
                if none_p1 is not None and none_p1 >= float(cfg["none_override_min_prob"]):
                    passed = False
                    fail_reason = f"第 {level} 层选择了逃生项：不属于任何已有分类"
                else:
                    override = _pick_real_override(children, probabilities)
                    override_p1 = (
                        _numeric(probabilities.get(override["label"]))
                        if override is not None else None
                    )
                    floor = float(cfg["none_fallback_min_prob"])
                    # 0035：落地也要有地板——最佳真实节点 p1 太低就是噪声，保守 MISS
                    if override is None or override_p1 is None or override_p1 < floor:
                        passed = False
                        detail = f"none_p1={none_p1:.2f}" if none_p1 is not None else "缺概率"
                        fail_reason = (
                            f"第 {level} 层逃生项概率不足且无高置信节点"
                            f"（保守 MISS，{detail}）"
                        )
                    else:
                        chosen = override
                        choice = chosen["label"]
                        p1 = override_p1
                        none_overridden = True
                        passed = True
                        fail_reason = ""
            elif chosen is None:
                passed = False
                fail_reason = f"第 {level} 层未能选出有效子节点"
            elif degraded:
                passed = confidence >= float(cfg["min_top_prob"])
                fail_reason = (
                    f"第 {level} 层概率不足（降级判定：缺 probabilities，confidence={confidence:g}）"
                )
            elif two_way:
                # 0036：n=2（1 真实候选 + 逃生项）改用相对逃生项占优——均匀分布是
                # 0.5，0.6~0.7 已是有效信号，旧的 0.75 绝对门槛拦掉了正确命中。
                # 要求：p1 >= two_way_min_prob 且 p1 >= two_way_margin_ratio × p_none。
                two_way_min = float(cfg["two_way_min_prob"])
                margin_ratio = float(cfg["two_way_margin_ratio"])
                p_none_value = p_none if p_none is not None else 0.0
                if p1 < two_way_min or p1 < margin_ratio * p_none_value:
                    passed = False
                    fail_reason = (
                        f"第 {level} 层仅一个真实候选且相对逃生项占优不足"
                        f"（p1={p1:g} < max({two_way_min:g}, {margin_ratio:g}×p_none={p_none_value:g}））"
                    )
                else:
                    # 0036 修复：原来这个分支只有失败侧，门通过时 passed 从未赋值，
                    # 导致 UnboundLocalError（一次回归炸了 28 个测试）。
                    passed = True
                    fail_reason = ""
            elif p1 < p_min:
                passed = False
                fail_reason = f"第 {level} 层概率不足（p1={p1:g} < {p_min:g}）"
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
                    "none_overridden": none_overridden,
                    "none_p1": none_p1,
                    "two_way": two_way,
                    "p_none": p_none,
                    "kind": kind,
                    "kind_p1": kind_p1,
                    "p1": p1,
                    "p2": p2,
                    "n_options": n_options,
                    "pass": passed,
                    "degraded": degraded,
                    "reason": fail_reason,
                }
            )
            if not passed:
                return RouteResult(False, None, None, confidence, need_agent, trace, fail_reason, kind, kind_p1)
            current = chosen["path"]
        memories = store.find_memories(current)
        if not memories:
            return RouteResult(False, None, None, confidence, need_agent, trace, "叶子下没有记忆", kind, kind_p1)
        # At a leaf, population is only a tie breaker. Check every memory against
        # this utterance and its direction/body-part guard before selecting it.
        eligible: list[tuple[float, int, dict[str, Any]]] = []
        rejected: list[tuple[dict[str, Any], str, float]] = []
        for memory in memories:
            score = overlap_score(text, memory)
            passed, reason = judge_hit(text, memory, overlap_threshold=float(cfg["miss_on_low_overlap"]))
            if passed:
                eligible.append((score, int(memory.get("hit_count") or 0), memory))
            else:
                rejected.append((memory, reason, score))
        if not eligible:
            rejected.sort(key=lambda item: (item[2], int(item[0].get("hit_count") or 0)), reverse=True)
            diagnostic = rejected[0] if rejected else None
            if diagnostic:
                trace[-1]["judge_reason"] = diagnostic[1]
            trace[-1]["memory_candidates"] = [
                {"id": m.get("id"), "score": round(score, 3), "guard": reason}
                for m, reason, score in rejected
            ]
            if diagnostic and diagnostic[1] == "reverse_coverage_miss":
                reason = f"命中 {diagnostic[0].get('title', '')} 但方向/部位与本轮输入不符（防错命中，reverse_coverage_miss）"
            elif diagnostic:
                reason = (f"命中 {diagnostic[0].get('title', '')} 但与本轮输入重合度过低"
                          f"（防错命中，score={diagnostic[2]:.2f}）")
            else:
                reason = "叶子下没有相关且通过守卫的记忆"
            return RouteResult(False, None, None, confidence, need_agent, trace, reason, kind, kind_p1)
        eligible.sort(key=lambda item: (item[0], item[1]), reverse=True)
        best = eligible[0][2]
        _, selected_guard_reason = judge_hit(
            text, best, overlap_threshold=float(cfg["miss_on_low_overlap"])
        )
        trace[-1]["judge_reason"] = selected_guard_reason
        trace[-1]["memory_candidates"] = [
            {"id": m.get("id"), "score": round(score, 3), "guard": "pass"}
            for score, _, m in eligible
        ] + [
            {"id": m.get("id"), "score": round(score, 3), "guard": reason}
            for m, reason, score in rejected
        ]
        # 0030 B：Laya 同义二次复核（第二条防线；复核不可用 → 按放行）
        same_p1 = self._same_intent_probe(text, best, cfg)
        if same_p1 is not None:
            trace[-1]["same_intent_p1"] = same_p1
            if same_p1 < float(cfg["same_intent_min_prob"]):
                return RouteResult(False, None, None, confidence, need_agent, trace, "laya_same_intent_reject")
        return RouteResult(True, current, best, confidence, need_agent, trace, f"命中记忆「{best['title']}」", kind, kind_p1)

    def _same_intent_probe(self, text: str, memory: Mapping[str, Any], cfg: Mapping[str, Any]) -> float | None:
        """0030 B：同义二次复核。返回 same 侧概率（0..1）；关闭/不可用/判不出 → None（按放行）。"""
        if not cfg.get("use_same_intent_check", True):
            return None
        questions = {
            "same_intent": {
                "type": "choice",
                "instructions": "这句话和这条记忆说的是同一件事吗？",
                "criteria": {
                    "same": "是同一件事、同一个意图",
                    "not_same": "不是同一件事，只是字面有点像",
                },
            },
        }
        action = memory.get("action") if isinstance(memory, Mapping) else None
        action_label = str(action.get("label") or "").strip() if isinstance(action, Mapping) else ""
        state = (
            f"用户这句话：{text}\n"
            f"记忆标题：{memory.get('title') or ''}\n"
            f"记忆关键词：{memory.get('keywords') or ''}\n"
            f"记忆动作：{action_label}"
        )
        try:
            result = self.decide(state, questions)
        except Exception:  # noqa: BLE001 - 复核服务挂了不能把命中全废掉
            return None
        bucket = (result.get("answers") or {}).get("same_intent") or {}
        choice = bucket.get("choice")
        probabilities = bucket.get("probabilities") or {}
        same_prob = _numeric(probabilities.get("same"))
        if same_prob is None:
            if choice == "same":
                same_prob = _as_float(bucket.get("confidence"), 0.0)
            elif choice == "not_same":
                same_prob = 0.0  # 明确选了「不是同一件事」
            else:
                return None  # 判不出来 → 容错放行
        return same_prob

    # --- 0039 B：语义初筛召回（三层召回的第 2 层） -------------------------

    def shortlist_memories(
        self, text: str, store: Any, *, k: int = 3, min_score: float = 0.45
    ) -> list[dict[str, Any]]:
        """0039 B：语义初筛召回——全库记忆里挑与输入最相似的前 k 条。

        每条记忆的对比文本 = keywords + title + reply_text（归一化）。优先用
        ``/embed``（Laya 自己的编码器）算余弦相似度；**服务不可用/端点不存在/
        返回不合法时自动退回字符 2-gram Dice 系数**（纯 Python，见
        :func:`_dice_ratio`）。过滤 ``score < min_score``，按分数降序取前 k。
        返回 ``[{"memory": {...}, "score": float}]``；纯读、绝不抛（内部异常
        返回空列表）。"""
        try:
            normalized_input = _normalize_for_overlap(text)
            if not normalized_input:
                return []
            candidates: list[dict[str, Any]] = []
            for memory in self._iter_all_memories(store):
                raw_compare = " ".join(filter(None, (
                    str(memory.get("keywords") or ""),
                    str(memory.get("title") or ""),
                    str(memory.get("reply_text") or ""),
                )))
                compare = _normalize_for_overlap(raw_compare)
                if compare:
                    # 0039 修复：把 keywords 逐条拆开、和 title / reply_text 一起作为
                    # **独立字段**参与相似度，最终取各字段的**最大值**。
                    # 只比对拼接后的整段文本会被长文本稀释：
                    # 「往前走」vs「往前跳,往前跳,往前跳」的 Dice 会从 0.5 掉到 0.45 以下，
                    # 导致本该召回的近义说法直接丢候选。
                    fields: list[str] = []
                    for keyword in str(memory.get("keywords") or "").split(","):
                        normalized_keyword = _normalize_for_overlap(keyword)
                        if normalized_keyword:
                            fields.append(normalized_keyword)
                    for extra in (memory.get("title"), memory.get("reply_text")):
                        normalized_extra = _normalize_for_overlap(str(extra or ""))
                        if normalized_extra:
                            fields.append(normalized_extra)
                    candidates.append({
                        "memory": memory,
                        "raw": raw_compare,
                        "norm": compare,
                        "fields": fields or [compare],
                    })
            if not candidates:
                return []
            # 优先 embedding（raw 文本语义最好）；不可用 → 退回 2-gram Dice
            candidate_texts = [item["raw"] for item in candidates]
            vectors = self._embed_texts_with_cache(text, candidate_texts)
            scored: list[dict[str, Any]] = []
            for index, item in enumerate(candidates):
                if vectors is not None:
                    score = _cosine(vectors[0], vectors[index + 1])
                else:
                    score = max(
                        (_dice_ratio(normalized_input, field) for field in item.get("fields") or [item["norm"]]),
                        default=0.0,
                    )
                score = min(1.0, max(0.0, score))
                if score >= min_score:
                    scored.append({"memory": item["memory"], "score": round(score, 4)})
            scored.sort(key=lambda item: item["score"], reverse=True)
            if self.candidate_ranking_enabled:
                from candidate_ranking import rank_candidates
                scored = rank_candidates(text, scored)
            return scored[: max(0, int(k))]
        except Exception:  # noqa: BLE001 - 召回失败不能影响主链路
            return []

    def _iter_all_memories(self, store: Any) -> list[dict[str, Any]]:
        """全库记忆（store 没有"列全部"接口 → 按索引路径逐个取，按 id 去重）。"""
        memories: dict[int, dict[str, Any]] = {}
        for path in store.all_paths() or []:
            for memory in store.find_memories(path) or []:
                memories[memory["id"]] = memory
        return list(memories.values())

    def _embed_texts(self, texts: list[str]) -> list[list[float]] | None:
        """``POST /embed``；服务不可用/返回不合法 → None（调用方退回 Dice）。"""
        try:
            body = json.dumps({"texts": texts}, ensure_ascii=False).encode("utf-8")
            data = self._request("POST", "/embed", body=body)
        except Exception:  # noqa: BLE001 - 任何失败都走本地兜底
            return None
        vectors = data.get("vectors")
        if not isinstance(vectors, list) or len(vectors) != len(texts):
            return None
        if not all(isinstance(vec, list) and vec for vec in vectors):
            return None
        dimensions = {len(vec) for vec in vectors}
        if len(dimensions) != 1:
            return None
        for vector in vectors:
            for value in vector:
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    return None
                try:
                    if not math.isfinite(float(value)):
                        return None
                except (OverflowError, ValueError):
                    return None
            if not any(float(value) != 0.0 for value in vector):
                return None
        return vectors

    def _embed_texts_with_cache(
        self, query: str, candidate_texts: list[str]
    ) -> list[list[float]] | None:
        """Encode query plus cache misses; cached candidates remain raw-text keyed."""
        if not self.embedding_cache_enabled:
            return self._embed_texts([query] + candidate_texts)
        namespace = self._healthy_embedding_namespace()
        if namespace is None:
            return self._embed_texts([query] + candidate_texts)
        cache = GLOBAL_EMBEDDING_CACHE
        cache.clear_prefix_except(self._embedding_cache_namespace() + "|", namespace)
        cached: dict[str, tuple[float, ...]] = {}
        misses: list[str] = []
        seen: set[str] = set()
        for raw_text in candidate_texts:
            if raw_text in seen:
                continue
            seen.add(raw_text)
            vector = cache.get(namespace, raw_text)
            if vector is None:
                misses.append(raw_text)
            else:
                cached[raw_text] = vector

        encoded = self._embed_texts([query] + misses)
        if encoded is None:
            return None
        # The service may restart after the first health read and before/during
        # /embed. Never combine vectors from different encoder processes.
        after_namespace = self._healthy_embedding_namespace()
        prefix = self._embedding_cache_namespace() + "|"
        if after_namespace != namespace:
            cache.clear_prefix_except(prefix, "")
            return None
        query_vector = encoded[0]
        all_candidates: list[tuple[float, ...]] = list(cached.values())
        all_candidates.extend(tuple(map(float, vector)) for vector in encoded[1:])
        if (any(len(vector) != len(query_vector) for vector in all_candidates)
                or (cache.dimension(namespace) is not None
                    and len(query_vector) != cache.dimension(namespace))):
            cache.clear_namespace(namespace)
            return None
        if misses:
            newly_encoded = encoded[1:]
            # A batch is all-or-nothing: invalid vectors never reach this path.
            cache.put_many(namespace, zip(misses, (tuple(map(float, v)) for v in newly_encoded)))
            cached.update(zip(misses, (tuple(map(float, v)) for v in newly_encoded)))
        if any(not any(value != 0.0 for value in vector) for vector in cached.values()):
            cache.clear_namespace(namespace)
            return None
        return [list(map(float, query_vector))] + [list(cached[item]) for item in candidate_texts]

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


# --- 0029：命中华交叉校验（overlap_score） ------------------------------------
# 错误命中比 MISS 危险得多：MISS 只是慢，错误命中会让机器人做错动作。
# 这里不复用 memory_store 的归一化（避免循环依赖），自带一份轻量实现。

_OVERLAP_PUNCTUATION = (
    "!\"#$%&'()*+,-./:;<=>?@[\\]^_`{|}~"
    "，。！？；：、“”‘’（）《》【】—…·～"
)
_OVERLAP_PUNCT_TABLE = str.maketrans("", "", _OVERLAP_PUNCTUATION)


def _normalize_for_overlap(text: Any) -> str:
    """去标点、压缩空白、转小写（0029 交叉校验用）。"""
    if not isinstance(text, str):
        return ""
    return " ".join(text.translate(_OVERLAP_PUNCT_TABLE).split()).lower()


def _bigrams(text: str) -> set:
    if len(text) < 2:
        return {text} if text else set()
    return {text[i:i + 2] for i in range(len(text) - 1)}


def _overlap_ratio(a: str, b: str) -> float:
    """两个归一化串的重叠比例（0..1）：中文 2-gram 与英文空格词重叠取较大者。"""
    if not a or not b:
        return 0.0
    a_grams, b_grams = _bigrams(a.replace(" ", "")), _bigrams(b.replace(" ", ""))
    gram_ratio = (
        len(a_grams & b_grams) / max(1, min(len(a_grams), len(b_grams)))
        if a_grams and b_grams else 0.0
    )
    a_words, b_words = set(a.split()), set(b.split())
    word_ratio = (
        len(a_words & b_words) / max(1, min(len(a_words), len(b_words)))
        if a_words and b_words else 0.0
    )
    return max(gram_ratio, word_ratio)


def _dice_ratio(a: str, b: str) -> float:
    """0039 B：字符 2-gram Dice 系数（2|A∩B| / (|A|+|B|)，0..1）——/embed
    不可用时的本地相似度兜底。"""
    a_grams, b_grams = _bigrams(a), _bigrams(b)
    if not a_grams or not b_grams:
        return 0.0
    return 2 * len(a_grams & b_grams) / (len(a_grams) + len(b_grams))


def _cosine(a: list, b: list) -> float:
    """0039 B：两个等长向量的余弦相似度（0..1，负值截为 0）；形状不合法 → 0.0。"""
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    norm_a = sum(x * x for x in a) ** 0.5
    norm_b = sum(x * x for x in b) ** 0.5
    if norm_a <= 0 or norm_b <= 0:
        return 0.0
    return max(0.0, min(1.0, dot / (norm_a * norm_b)))


def overlap_score(text: Any, memory: Mapping[str, Any]) -> float:
    """0029：输入与记忆可比文本（keywords/title/reply_text）的重合度（0..1）。

    - keywords（逗号分隔）里任一条长度 >= 2 且是输入的子串 → 直接 0.9；
    - 否则对 keywords 拼串 / title / reply_text 分别算重叠，取最大值；
    - 记忆无可比文本 → 0.0（调用方据此跳过校验，不因此 MISS）。"""
    if not isinstance(memory, Mapping):
        return 0.0
    normalized_input = _normalize_for_overlap(text)
    if not normalized_input:
        return 0.0
    keywords_raw = memory.get("keywords")
    keyword_items = (
        [kw.strip().lower() for kw in keywords_raw.split(",")]
        if isinstance(keywords_raw, str) else []
    )
    for keyword in keyword_items:
        if len(keyword) >= 2 and keyword in normalized_input:
            return 0.9
    keyword_blob = " ".join(kw for kw in keyword_items if kw)
    best = 0.0
    for field_text in (keyword_blob, memory.get("title"), memory.get("reply_text")):
        candidate = _normalize_for_overlap(field_text)
        if candidate:
            best = max(best, _overlap_ratio(normalized_input, candidate))
    return best


# 0030：部位/方向互斥组（同组内是近义写法，跨组互斥）。输入命中某组、
# 而记忆文本里一个同组词都没有时，几乎必然是串线（如"左转"命中前进）。
_HIT_GUARD_GROUPS: tuple[tuple[str, ...], ...] = (
    ("前", "前进", "向前", "往前"),
    ("后", "后退", "向后", "往后"),
    ("左", "左转", "往左"),
    ("右", "右转", "往右"),
    ("手", "手臂", "胳膊"),
    ("头", "脖子"),
    ("停", "停下"),
    ("转圈", "旋转"),
    ("挥手", "招手"),
    ("点头",),
    ("抬头", "仰头"),
)

# 0039b：部位互斥按**动作实际驱动的关节**判，而不是看关键词里有没有那个字。
# 反例（实测）：agent 把「抬头」也写进了抬手记忆的 keywords，于是
# 「把头抬起来」既命中了关键词子串、又因为记忆里含"头"字而绕过上面的互斥组，
# 两层守卫同时失效 → 机器人抬手而不是抬头。关节名来自动作 spec 的 keyframes。
_ARM_JOINT_MARKERS: tuple[str, ...] = ("arm_abduct", "arm_lift")
_HEAD_JOINT_MARKERS: tuple[str, ...] = ("head_lift", "head_yaw")
_HEAD_WORDS: tuple[str, ...] = ("头", "脖子")
_ARM_WORDS: tuple[str, ...] = ("手", "手臂", "胳膊")


def _action_driven_parts(action: Any) -> tuple[bool, bool]:
    """返回 ``(是否驱动手臂关节, 是否驱动头部关节)``；结构不认识时两者皆 False。"""
    if isinstance(action, str):
        raw = action
    elif isinstance(action, Mapping):
        raw = json.dumps(action, ensure_ascii=False)
    else:
        return False, False
    return (
        any(marker in raw for marker in _ARM_JOINT_MARKERS),
        any(marker in raw for marker in _HEAD_JOINT_MARKERS),
    )


def judge_hit(text: Any, memory: Mapping[str, Any], *, overlap_threshold: float = 0.34) -> tuple[bool, str]:
    """0030：命中判别（放行/拒绝 + 原因）。规则按顺序：

    1. 正向覆盖：keywords 任一条（长度 >= 2）是输入的子串 → 放行
       （``"keyword_substring"``）；
    2. 反向覆盖：输入命中某互斥组的词，而记忆 keywords+title+reply 里一个同组词
       都没有 → 拒绝（``"reverse_coverage_miss"``）；记忆没有 keywords 时跳过此条
       （退回兜底，不因反向覆盖拒绝）；
    3. 兜底：overlap_score < overlap_threshold → 拒绝（``"low_overlap"``），
       否则放行（``"overlap_pass"``）。"""
    normalized_input = _normalize_for_overlap(text)
    if not normalized_input:
        return True, "empty_input"
    # 0039b：部位互斥必须排在「关键词子串放行」**之前**，否则会被它抢先放行。
    drives_arm, drives_head = _action_driven_parts(
        memory.get("action") if isinstance(memory, Mapping) else None
    )
    if drives_arm or drives_head:
        input_head = any(word in normalized_input for word in _HEAD_WORDS)
        input_arm = any(word in normalized_input for word in _ARM_WORDS)
        if input_head and drives_arm and not drives_head:
            return False, "part_mismatch_head"
        if input_arm and drives_head and not drives_arm:
            return False, "part_mismatch_arm"
    keywords_raw = memory.get("keywords") if isinstance(memory, Mapping) else None
    # 注意：空字符串 keywords 经 split(",") 会得到 [""]，那是**真值**，会让下面的
    # 反向覆盖规则在本该跳过时照旧触发（0030 的两个红测试就是这么来的）。必须过滤空项。
    keyword_items = (
        [kw.strip().lower() for kw in keywords_raw.split(",") if kw.strip()]
        if isinstance(keywords_raw, str) else []
    )
    for keyword in keyword_items:
        if len(keyword) >= 2 and keyword in normalized_input:
            return True, "keyword_substring"
    memory_text = _normalize_for_overlap(" ".join(filter(None, (
        str(memory.get("keywords") or ""),
        str(memory.get("title") or ""),
        str(memory.get("reply_text") or ""),
    )))) if isinstance(memory, Mapping) else ""
    if keyword_items and memory_text:
        for group in _HIT_GUARD_GROUPS:
            input_hit = any(word in normalized_input for word in group)
            memory_hit = any(word in memory_text for word in group)
            if input_hit and not memory_hit:
                return False, "reverse_coverage_miss"
    if overlap_score(text, memory) < overlap_threshold:
        return False, "low_overlap"
    return True, "overlap_pass"


def _pick_real_override(children: list, probabilities: Mapping[str, Any]) -> dict | None:
    """0034：逃生项被推翻时，从真实子节点里挑概率最高者（忽略 __none__ 与
    无概率/未知 label 的项）；没有任何真实节点有概率 → None（调用方保持 MISS）。"""
    best_label: str | None = None
    best_prob: float | None = None
    for label, value in probabilities.items():
        if label == NONE_LABEL:
            continue
        prob = _numeric(value)
        if prob is None:
            continue
        if not any(child.get("label") == label for child in children):
            continue
        if best_prob is None or prob > best_prob:
            best_label, best_prob = label, prob
    if best_label is None:
        return None
    return next(child for child in children if child["label"] == best_label)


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
    keywords: list[str] = []
    node_path = str(node.get("path") or "").strip()
    if node_path:
        # 含子孙节点（简报示例：movement 下无直接记忆，但 movement/forward 有 → 也要出现）
        for memory in store.find_memories(node_path, include_descendants=True) or []:
            if len(memory_titles) < 5:
                title = str(memory.get("title") or "").strip()
                if title:
                    memory_titles.append(title)
            # 0035：keywords 里存的正是用户的真实说法，必须拼进兜底描述
            #（去重、最多 12 条、每条截断到 12 字）
            raw_keywords = memory.get("keywords")
            if isinstance(raw_keywords, str):
                for kw in raw_keywords.split(","):
                    kw = kw.strip()[:12]
                    if kw and kw not in keywords and len(keywords) < 12:
                        keywords.append(kw)
    head = f"{label}（用户说法：{', '.join(keywords)}）" if keywords else label
    sections: list[str] = []
    if child_labels:
        sections.append(f"涉及：{'、'.join(child_labels)}")
    if memory_titles:
        sections.append(f"相关记忆：{'、'.join(memory_titles)}")
    if not keywords and not sections:
        return f"与 {label} 相关的内容"
    return head + ("；" + "；".join(sections) if sections else "")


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
