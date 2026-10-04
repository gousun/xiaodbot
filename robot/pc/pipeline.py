"""Processing-stage pipeline: text in -> route -> reply/agent -> device package
(ROBOT-PROCESSING-STAGE §4.5 / §6 / §7 / §8).

Wires the four modules together:

    Laya route (laya_client.route_text)
      HIT  + no agent flag -> ReplyGenerator.generate_with_fallback (§7)
      HIT  + need_agent / force_agent / route.need_agent -> AgentBrain.handle_miss (§6)
      MISS -> AgentBrain.handle_miss (§6)
      Laya unreachable -> degrade per config laya.unavailable_policy
                          ("agent" default, or "reply"); NEVER raises (§4.5)

Every process() writes a hit_log row (outcome: hit / miss / miss_trivial_llm /
agent_created / laya_unavailable) and returns a :class:`ProcessResult` carrying the §8
``reply.package`` dict ready for the device.

All four dependencies are injectable (test doubles); the ``clock`` callable
returns epoch seconds and defaults to :func:`time.time`.  Stdlib only plus
the in-repo modules, mirroring :mod:`protocol` / :mod:`memory_store`.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Mapping

import action_model
import expression_model
import protocol
from agent_brain import AgentBrain, normalize_idle_interval, should_run_idle
from laya_client import LayaClient, LayaError
from llm_reply import ReplyGenerator
from memory_store import MemoryStore

log = logging.getLogger("xiaozhi.pipeline")

DEFAULT_LAYA_BASE_URL = "http://127.0.0.1:7861"
DEFAULT_LAYA_TIMEOUT = 10.0
DEFAULT_IDLE_INTERVAL_SEC = 600


@dataclass
class ProcessResult:
    """One utterance's full processing outcome (§4.5-§8)."""

    input_text: str
    hit: bool
    route_path: str | None
    memory_id: int | None
    reply_text: str
    action: dict | None
    # 0012b 追加 expression；给它和其后字段都补上默认值，
    # 否则既有的 ProcessResult(...) 构造点会因为缺一个必填位置参数直接炸（Lead 端到端时踩到）。
    expression: dict | None = None
    used_agent: bool = False
    need_agent: bool = False
    fallback_used: bool = False
    package: dict | None = None
    trace: list[dict] = field(default_factory=list)
    route_reason: str = ""
    latency_ms: int = 0


def _read_config_file(path: str = "config.json") -> dict:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            full = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return {}
    return full if isinstance(full, dict) else {}


def _normalize_config(raw: Mapping[str, Any] | None) -> dict:
    raw = raw or {}
    laya = dict(raw.get("laya") or {})
    laya.setdefault("unavailable_policy", "agent")
    agent = dict(raw.get("agent") or {})
    agent.setdefault("idle_interval_sec", DEFAULT_IDLE_INTERVAL_SEC)
    return {
        "laya": laya,
        "agent": agent,
        "tts": dict(raw.get("tts") or {}),
        "memory": dict(raw.get("memory") or {}),
        "llm": dict(raw.get("llm") or {}),
    }


def _to_iso(value: Any) -> str:
    """Normalize epoch seconds / datetime / ISO string to an ISO timestamp."""
    if isinstance(value, datetime):
        return value.isoformat(timespec="seconds")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return datetime.fromtimestamp(value).isoformat(timespec="seconds")
    if isinstance(value, str) and value.strip():
        return value.strip()
    return datetime.now().isoformat(timespec="seconds")


# --- 0022 (R3 修正)：确定性寒暄/简单问题判定 ---------------------------------
# 0019 用 Laya noul 判「是不是寒暄」实测不可靠（方向会反，见
# .agent-bridge/inbox/0019-r3-finding.md），改为纯规则：子串匹配、不分词、
# 英文统一 lower；动作线索词一票否决，防止动作请求被当寒暄只回话不做动作。

ACTION_CUES: tuple[str, ...] = (
    "挥手", "挥挥", "招招", "招手", "摆手", "前进", "往前", "后退", "往后",
    "左转", "右转", "转圈", "停下", "抬手", "抬头", "低头", "点头", "摇头",
    "伸手", "举起", "外展", "过来", "过去", "转向", "走一走", "开过去",
)
GREETING_WORDS: tuple[str, ...] = (
    "你好", "您好", "嗨", "哈喽", "在吗", "在不在", "早上好", "中午好",
    "下午好", "晚上好", "晚安", "再见", "拜拜", "谢谢",
    "hi", "hello", "hey",  # 英文（文本统一 lower 后子串匹配）
)
MEMORY_CUES: tuple[str, ...] = ("记住", "我叫", "我喜欢", "我的", "帮我记", "别忘了")

GREETING_MAX_LEN = 12
QUESTION_MAX_LEN = 30


def is_trivial_input(text: Any) -> tuple[bool, str]:
    """确定性判定这句话是否寒暄/可直接回答的普通问题。返回 (是否寒暄, 规则名)。

    规则按顺序：
      1. 命中 ``ACTION_CUES`` 任一 → 一票否决 ``(False, "action_cue")``；
      2. 纯招呼：命中 ``GREETING_WORDS`` 且去空白后长度 <= 12 → ``(True, "greeting")``；
      3. 简单提问：以 ？/? 结尾、长度 <= 30、不含 ``MEMORY_CUES`` → ``(True, "simple_question")``；
      4. 其余（含空串/纯空白）→ ``(False, "default_agent")``。
    """
    lowered = str(text or "").strip().lower()
    for cue in ACTION_CUES:
        if cue in lowered:
            return False, "action_cue"
    for word in GREETING_WORDS:
        if word in lowered and len(lowered) <= GREETING_MAX_LEN:
            return True, "greeting"
    if lowered.endswith(("？", "?")) and len(lowered) <= QUESTION_MAX_LEN:
        if not any(cue in lowered for cue in MEMORY_CUES):
            return True, "simple_question"
    return False, "default_agent"


class ProcessingPipeline:
    """总装：路由 -> 回复/agent -> 下发包 + hit_log（设计 §4.5/§6/§7/§8）。"""

    def __init__(
        self,
        store: MemoryStore,
        *,
        laya: Any = None,
        reply: Any = None,
        agent: Any = None,
        config: Mapping[str, Any] | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._store = store
        self._raw_config = dict(config) if isinstance(config, Mapping) else _read_config_file()
        self._config = _normalize_config(self._raw_config)
        self._clock = clock or time.time
        self._laya = laya
        self._reply = reply
        self._agent = agent
        self._last_idle_ts: str | None = None
        self._processed = 0

    # --- lazy real dependencies (only built when a branch needs them) -------

    def _ensure_laya(self) -> Any:
        if self._laya is None:
            laya_cfg = self._config["laya"]
            self._laya = LayaClient(
                base_url=str(laya_cfg.get("base_url") or DEFAULT_LAYA_BASE_URL),
                timeout=float(laya_cfg.get("timeout") or DEFAULT_LAYA_TIMEOUT),
            )
        return self._laya

    def _ensure_reply(self) -> Any:
        if self._reply is None:
            self._reply = ReplyGenerator(config=self._raw_config)
        return self._reply

    def _ensure_agent(self) -> Any:
        if self._agent is None:
            self._agent = AgentBrain(self._store, config=self._raw_config)
        return self._agent

    # --- main entry -----------------------------------------------------------

    def process(self, text: str, *, history: list[dict] | None = None, force_agent: bool = False) -> ProcessResult:
        """Never raises: every failure degrades into a ProcessResult."""
        started = self._clock()
        text = "" if text is None else str(text)
        force_agent = bool(force_agent)
        user_turn_id = self._append_turn("user", text or "（空输入）")

        hit = False
        route_path: str | None = None
        memory: dict | None = None
        memory_id: int | None = None
        reply_text = ""
        action: dict | None = None
        expression: dict | None = None
        used_agent = False
        need_agent = force_agent
        fallback_used = False
        trace: list[dict] = []
        route_reason = ""
        outcome: str

        route = None
        try:
            route = self._ensure_laya().route_text(text, self._store, config=self._config["laya"])
        except LayaError as exc:
            log.warning("laya unavailable, degrading: %s", exc)

        if route is None:
            # 路由不可用（LayaError 或未注入客户端）：按策略降级，绝不抛。
            outcome = "laya_unavailable"
            route_reason = "laya_unavailable"
            policy = str(self._config["laya"].get("unavailable_policy") or "agent")
            if policy == "reply":
                reply_text, fallback_used = self._ensure_reply().generate_with_fallback(
                    text, memory=None, history=history
                )
            else:
                used_agent = True
                agent_result = self._ensure_agent().handle_miss(text, history=history)
                reply_text, action, expression, memory_id, route_path = _take_agent_result(agent_result)
        elif route.hit:
            trace = list(route.trace or [])
            route_reason = route.reason or ""
            route_path = route.path
            hit = True
            memory = route.memory if isinstance(route.memory, dict) else None
            memory_id = memory.get("id") if memory else None
            need_agent = bool(force_agent or route.need_agent or (memory or {}).get("need_agent"))
            if need_agent:
                outcome = "agent_created"
                used_agent = True
                agent_result = self._ensure_agent().handle_miss(text, history=history)
                agent_reply, agent_action, agent_expression, agent_memory_id, agent_index_path = _take_agent_result(agent_result)
                reply_text = agent_reply or reply_text
                action = agent_action if agent_action is not None else (memory or {}).get("action")
                expression = agent_expression if agent_expression is not None else (memory or {}).get("expression")
                memory_id = agent_memory_id if agent_memory_id is not None else memory_id
                route_path = agent_index_path or route_path
            else:
                outcome = "hit"
                history_arg = history if history is not None else self._recent_history(user_turn_id)
                reply_text, fallback_used = self._ensure_reply().generate_with_fallback(
                    text, memory=memory, history=history_arg
                )
                action = (memory or {}).get("action")
                expression = (memory or {}).get("expression")
        else:
            trace = list(route.trace or [])
            route_reason = route.reason or ""
            need_agent = bool(force_agent or route.need_agent)
            # 0022 (R3 修正)：寒暄/简单询问改用确定性规则判定（不依赖 Laya，索引为空的
            # 短路 MISS 也能判）；use_laya_trivial=true 时 Laya 判定作为二次确认
            #（两者都为真才算寒暄）。force_agent 显式强制仍然优先。
            trivial, rule = is_trivial_input(text)
            if trivial and self._config["laya"].get("use_laya_trivial") and not route.trivial:
                trivial = False
            if trivial and not force_agent:
                outcome = "miss_trivial_llm"
                route_reason = "miss_trivial_llm:" + rule
                history_arg = history if history is not None else self._recent_history(user_turn_id)
                reply_text, fallback_used = self._ensure_reply().generate_with_fallback(
                    text, memory=None, history=history_arg
                )
            else:
                outcome = "miss"
                used_agent = True
                agent_result = self._ensure_agent().handle_miss(text, history=history)
                reply_text, action, expression, memory_id, route_path = _take_agent_result(agent_result)

        ended = self._clock()
        latency_ms = int((ended - started) * 1000)
        package = self.package_for_device(
            text=reply_text, action=action, expression=expression, memory_id=memory_id, ts=ended
        )
        self._append_turn(
            "assistant", reply_text or "（无文本回复）", memory_id=memory_id, outcome=outcome
        )
        detail = json.dumps(
            {
                "route_reason": route_reason,
                "need_agent": need_agent,
                "used_agent": used_agent,
                "fallback_used": fallback_used,
            },
            ensure_ascii=False,
        )
        try:
            self._store.log_hit(
                input_text=text,
                route_path=route_path,
                confidence=route.confidence if route is not None else None,
                memory_id=memory_id,
                outcome=outcome,
                detail=detail,
            )
        except Exception:  # noqa: BLE001 - logging must never break processing
            log.exception("failed to write hit_log")
        self._processed += 1

        return ProcessResult(
            input_text=text,
            hit=hit,
            route_path=route_path,
            memory_id=memory_id,
            reply_text=reply_text,
            action=action,
            expression=expression,
            used_agent=used_agent,
            need_agent=need_agent,
            fallback_used=fallback_used,
            package=package,
            trace=trace,
            route_reason=route_reason,
            latency_ms=latency_ms,
        )

    # --- device package ---------------------------------------------------------

    def package_for_device(
        self,
        *,
        text: str,
        action: dict | None = None,
        expression: dict | None = None,
        memory_id: int | None = None,
        ts: float | None = None,
    ) -> dict:
        """Design §8 reply.package (+0012a expression); invalid action/expression
        specs are dropped, not sent."""
        if action is not None:
            errors = action_model.validate_action(action)
            if errors:
                log.warning("dropping invalid action from package: %s", errors)
                action = None
        if expression is not None:
            errors = expression_model.validate_expression(expression)
            if errors:
                log.warning("dropping invalid expression from package: %s", errors)
                expression = None
        tts_cfg = self._config["tts"]
        return {
            "type": protocol.TYPE_REPLY_PACKAGE,
            "proto": protocol.PROTO_VERSION,
            "text": text or "",
            "action": action,
            "expression": expression,
            "memory_id": memory_id,
            "ts": float(ts if ts is not None else self._clock()),
            "tts": {
                "format": str(tts_cfg.get("format") or protocol.FMT_PCM_S16LE),
                "sample_rate": int(tts_cfg.get("sample_rate") or protocol.DEFAULT_SAMPLE_RATE),
                "channels": int(tts_cfg.get("channels") or protocol.DEFAULT_CHANNELS),
            },
        }

    # --- conversation / history --------------------------------------------------

    def _append_turn(self, role: str, text: str, memory_id: int | None = None,
                     outcome: str | None = None) -> int | None:
        """写 conversation 表（0012b）；失败只记日志，绝不阻断处理。"""
        try:
            return self._store.append_turn(role, text, memory_id=memory_id, outcome=outcome)
        except Exception:  # noqa: BLE001
            log.exception("failed to append conversation turn")
            return None

    def _recent_history(self, exclude_turn_id: int | None) -> list[dict] | None:
        """近期对话上下文（§7）：llm.history_turns（默认 8）条、
        llm.history_window_sec（默认 600）秒内，排除本轮刚写入的 user 记录，
        按时间正序返回；失败返回 None（本次不带历史）。"""
        llm_cfg = self._config.get("llm") or {}
        try:
            turns_n = max(0, int(llm_cfg.get("history_turns", 8)))
            window = max(0, int(llm_cfg.get("history_window_sec", 600)))
            turns = self._store.recent_turns(limit=turns_n + 1, within_sec=window)
        except Exception:  # noqa: BLE001
            return None
        mapped = [
            {"role": turn["role"], "content": turn["text"]}
            for turn in turns
            if turn.get("id") != exclude_turn_id and turn.get("role") in ("user", "assistant")
        ]
        return mapped[-turns_n:] if mapped else None

    # --- satisfaction / regeneration ------------------------------------------------

    def record_satisfaction(self, memory_id: Any, ok: Any, *, feedback: str = "", user_text: str = "") -> dict:
        """§6 满意度：ok=True 记满意；ok=False 调 agent.regenerate 拿新动作并回写。
        不存在/非法 id 返回 ``{"error": ...}``，不抛。"""
        try:
            mid = int(memory_id)
        except (TypeError, ValueError):
            return {"error": "memory_id must be an integer"}
        memory = self._store.get_memory(mid)
        if memory is None:
            return {"error": f"memory does not exist: id={mid}"}
        try:
            self._store.set_satisfaction(mid, bool(ok))
        except ValueError as exc:
            return {"error": str(exc)}
        if ok:
            return {"ok": True, "regenerated": False, "memory_id": mid}
        try:
            agent_result = self._ensure_agent().regenerate(
                user_text or _clean_str(memory.get("title")),
                memory.get("action"),
                feedback,
                previous_expression=memory.get("expression"),
            )
        except TypeError:
            # 兼容不支持 previous_expression 的旧 agent 实现/测试桩
            agent_result = self._ensure_agent().regenerate(
                user_text or _clean_str(memory.get("title")),
                memory.get("action"),
                feedback,
            )
        new_action = agent_result.get("action") if isinstance(agent_result, dict) else None
        result: dict[str, Any] = {"ok": True, "regenerated": True, "memory_id": mid}
        if isinstance(new_action, dict):
            errors = action_model.validate_action(new_action)
            if errors:
                result["warning"] = f"agent action invalid, not saved: {errors}"
            else:
                try:
                    self._store.update_memory(mid, action=new_action)
                    result["action"] = new_action
                except ValueError as exc:
                    result["warning"] = f"action not saved: {exc}"
        result["reply_text"] = _clean_str(agent_result.get("reply_text")) if isinstance(agent_result, dict) else ""
        return result

    # --- idle organizing ----------------------------------------------------------

    def maybe_run_idle(self, now: Any = None) -> dict | None:
        """§6 空闲整理：到点（agent.idle_interval_sec，最短 60、默认 600，0021 统一夹取）才调 organize。"""
        if now is None:
            now = self._clock()
        now_iso = _to_iso(now)
        interval = normalize_idle_interval(self._config["agent"].get("idle_interval_sec"))
        if not should_run_idle(self._last_idle_ts, now_iso, interval):
            return None
        result = self._ensure_agent().organize("idle")
        self._last_idle_ts = now_iso
        return result

    # --- stats --------------------------------------------------------------------

    def stats(self) -> dict:
        out = dict(self._store.stats())
        out["last_idle_ts"] = self._last_idle_ts
        out["processed"] = self._processed
        return out


def _take_agent_result(agent_result: Any) -> tuple[str, dict | None, dict | None, int | None, str | None]:
    """Extract (reply_text, action, expression, memory_id, index_path) tolerating
    missing fields / non-dict agent results — the pipeline must never raise on them."""
    if not isinstance(agent_result, dict):
        return "", None, None, None, None
    reply_text = agent_result.get("reply_text")
    reply_text = _clean_str(reply_text) if isinstance(reply_text, str) else ""
    action = agent_result.get("action")
    action = action if isinstance(action, dict) else None
    expression = agent_result.get("expression")
    expression = expression if isinstance(expression, dict) else None
    memory_id = agent_result.get("memory_id")
    memory_id = int(memory_id) if isinstance(memory_id, (int, float)) and not isinstance(memory_id, bool) else None
    index_path = agent_result.get("index_path")
    index_path = _clean_str(index_path) if isinstance(index_path, str) else None
    return reply_text, action, expression, memory_id, index_path


def _clean_str(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""
