"""Processing-stage pipeline: text in -> route -> reply/agent -> device package
(ROBOT-PROCESSING-STAGE §4.5 / §6 / §7 / §8).

Wires the four modules together:

    Laya route (laya_client.route_text)
      HIT  + no agent flag -> ReplyGenerator.generate_with_fallback (§7)
      HIT  + need_agent / force_agent / route.need_agent -> AgentBrain.handle_miss (§6)
      MISS -> AgentBrain.handle_miss (§6)，或 0040 两段式（pipeline.reply_first）：
              先普通 LLM 秒回（stage="reply"、action_pending=True），agent 后台
              补动作进 _pending_actions，经 take_pending_actions() 由 UI 拉取
      Laya unreachable -> degrade per config laya.unavailable_policy
                          ("agent" default, or "reply"); NEVER raises (§4.5)

Every process() writes a hit_log row (outcome: hit / miss / action_memorized /
agent_created / laya_unavailable) and returns a :class:`ProcessResult` carrying the §8
``reply.package`` dict ready for the device.

All four dependencies are injectable (test doubles); the ``clock`` callable
returns epoch seconds and defaults to :func:`time.time`.  Stdlib only plus
the in-repo modules, mirroring :mod:`protocol` / :mod:`memory_store`.
"""

from __future__ import annotations

import inspect
import json
import logging
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Mapping

import action_model
import expression_model
import protocol
from agent_brain import AgentBrain, normalize_idle_interval, should_run_idle
from laya_client import LayaClient, LayaError
from llm_reply import ReplyGenerator, judge_same_intent
from memory_store import MemoryStore

log = logging.getLogger("xiaozhi.pipeline")

DEFAULT_LAYA_BASE_URL = "http://127.0.0.1:7861"
DEFAULT_LAYA_TIMEOUT = 10.0
DEFAULT_IDLE_INTERVAL_SEC = 600
# 0040：待处理动作队列上限（超过丢最旧，记日志）
MAX_PENDING_ACTIONS = 32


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
    memory = dict(raw.get("memory") or {})
    memory.setdefault("exact_match_enabled", True)  # 0037：确定性记忆匹配默认开
    # 0039：三层召回的第 2/3 层（Laya 初筛召回 + LLM 精排）
    memory.setdefault("semantic_recall_enabled", True)
    memory.setdefault("semantic_top_k", 3)
    # 0039 实测：Laya 编码器的余弦被压缩在 0.80~0.93 的窄带里，**没有区分度** ——
    # 「今天天气怎么样」对移动记忆得 0.877，正确说法「往前走」也只有 0.886，
    # 而「完全无关的一句话测试」能得 0.901（比正确答案还高）。
    # 所以**绝对分数不能用来做命中决定**，只能排序取候选；默认设成不可达的 1.01，
    # 强制走 LLM 精排（= Laya 初筛 + LLM 决断）。将来换到有区分度的编码器时调低即可恢复捷径。
    memory.setdefault("semantic_hit_score", 1.01)
    memory.setdefault("semantic_min_score", 0.45)
    # 0040 回复优先：MISS 时普通 LLM 秒回（实测 1.4~2.0s，满足 ≤3s 目标），
    # agent 转后台补动作并经 /api/pending_actions 补发（动作可以延迟）。
    # 代码里**默认 false**（保持既有同步行为，避免影响既有测试与旧部署）；
    # 本项目实际在 config.json 里显式开启："pipeline": {"reply_first": true}。
    pipeline_cfg = dict(raw.get("pipeline") or {})
    pipeline_cfg.setdefault("reply_first", False)
    # 仅供测试注入：>0 时 process() 派发后台任务后最多等这么多毫秒（0 = 完全不阻塞主链路）
    pipeline_cfg.setdefault("action_wait_ms", 0)
    # 0040 提速：reply_first 模式下，语义层的「LLM 精排」会给每次 MISS 增加约 1~2s，
    # 而实测它带来的命中增量是 0（keywords 写全后确定性层已覆盖）。既然用户要求
    # "语音回复尽量 3s 内"，就让快速路径跳过这次 LLM 调用（确定性匹配仍然保留）。
    # 需要语义层时把它设成 false。
    pipeline_cfg.setdefault("reply_first_skip_semantic_judge", True)
    return {
        "laya": laya,
        "agent": agent,
        "tts": dict(raw.get("tts") or {}),
        "memory": memory,
        "llm": dict(raw.get("llm") or {}),
        "pipeline": pipeline_cfg,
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


# 0033 (③)：前置分流的一票否决词表——文本命中任一词就不许走便宜直答
#（动作请求被当寒暄 → 机器人只回话不做动作，比 MISS 危险）
PREROUTE_ACTION_CUES: tuple[str, ...] = (
    "挥手", "挥挥", "招招", "招手", "前进", "往前", "后退", "往后",
    "左转", "右转", "转圈", "停下", "抬手", "抬头", "点头", "摇头",
    "伸手", "举起", "外展",
)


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
        # 0040 回复优先：后台 agent 补发的待处理动作队列（线程安全；取走即清空）
        self._pending_actions: deque = deque()
        self._pending_lock = threading.Lock()
        self._bg_threads: list[threading.Thread] = []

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
        # 0040 两段式：阶段 1 包里 action_pending=True，收尾后再派发后台 agent
        action_pending = False
        history_for_agent: list[dict] | None = None

        # 0037：确定性匹配优先（第 1 层）；0039：未命中走三层召回的第 2/3 层
        #（Laya 初筛召回 → LLM 精排）。force_agent、开关关闭、need_agent 记忆时跳过。
        exact_match: dict[str, Any] | None = None
        if not force_agent and self._config["memory"].get("exact_match_enabled", True):
            exact_match = self._store.match_memory_exact(text)
        exact_hit = (
            exact_match is not None
            and not (exact_match["memory"] or {}).get("need_agent")
        )

        recall_memory: dict[str, Any] | None = None
        recall_reason = ""
        if exact_hit:
            recall_memory = exact_match["memory"]
            recall_reason = "确定性匹配：{}={}".format(exact_match["source"], exact_match["matched"])
        elif (
            not force_agent
            and self._config["memory"].get("semantic_recall_enabled", True)
            and not self._skip_semantic_for_speed()
        ):
            recall_memory, recall_reason = self._semantic_recall(text)

        route = None
        if recall_memory is None:
            try:
                route = self._ensure_laya().route_text(text, self._store, config=self._config["laya"])
            except LayaError as exc:
                log.warning("laya unavailable, degrading: %s", exc)

        if recall_memory is not None:
            memory = recall_memory
            memory_id = memory.get("id")
            route_path = memory.get("index_path")
            hit = True
            outcome = "hit"
            used_agent = False
            route_reason = recall_reason
            history_arg = history if history is not None else self._recent_history(user_turn_id)
            reply_text, fallback_used = self._ensure_reply().generate_with_fallback(
                text, memory=memory, history=history_arg
            )
            action = memory.get("action")
            expression = memory.get("expression")
            try:
                self._store.touch_memory(memory_id)  # 命中累加 hit_count
            except Exception:  # noqa: BLE001 - 自增失败不影响回复
                log.exception("failed to touch memory %s", memory_id)
        elif route is None:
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
            # 0033 (③)：Laya 前置分流——fail-safe，默认走 agent。四条同时成立才走
            # 便宜直答：use_preroute 开、kind=answer_only、置信度达标、无动作词、非强制。
            #（R3 教训：Laya 判别方向可能反，必须有正面证据 + 动作词一票否决。）
            use_answer_only = (
                bool(self._config["laya"].get("use_preroute", False))
                and route.kind == "answer_only"
                and route.kind_p1 >= float(self._config["laya"].get("preroute_min_prob", 0.75))
                and not any(word in str(text or "") for word in PREROUTE_ACTION_CUES)
                and not force_agent
            )
            outcome = "miss"
            if use_answer_only:
                route_reason = "preroute_answer_only"
                used_agent = False
                history_arg = history if history is not None else self._recent_history(user_turn_id)
                reply_text, fallback_used = self._ensure_reply().generate_with_fallback(
                    text, memory=None, history=history_arg
                )
            elif self._config["pipeline"].get("reply_first", False):
                # 0040 回复优先：先同步秒回（唯一阻塞调用，目标 ≤3s），agent 转后台
                # 补动作/表情/记忆，完成后进 _pending_actions 由 UI 拉取补发。
                history_arg = history if history is not None else self._recent_history(user_turn_id)
                history_for_agent = history_arg
                reply_text, fallback_used = self._ensure_reply().generate_with_fallback(
                    text, memory=None, history=history_arg
                )
                route_reason = "miss_reply_first"
                used_agent = False
                action_pending = True
            else:
                used_agent = True
                agent_result = self._ensure_agent().handle_miss(text, history=history)
                reply_text, action, expression, memory_id, route_path = _take_agent_result(agent_result)

        ended = self._clock()
        latency_ms = int((ended - started) * 1000)
        # 0027 (④)：带动作的回答都进记忆——agent 造了动作没建记忆（或 HIT 无记忆）时
        # 由 pipeline 补建；HIT 带不同动作则更新原记忆，不新建；失败不许抛。
        if action is not None:
            try:
                memory_id, outcome = self._memorize_action(
                    reply_text=reply_text, action=action, expression=expression,
                    memory_id=memory_id, route_path=route_path, outcome=outcome,
                )
            except Exception as exc:  # noqa: BLE001 - 补建失败不影响回复下发
                log.warning("action memorize failed: %s", exc)
                route_reason = (route_reason + "；" if route_reason else "") + "action_memorize_failed"
        package = self.package_for_device(
            text=reply_text, action=action, expression=expression, memory_id=memory_id, ts=ended,
            action_pending=action_pending,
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

        # 0040：同步链路（包/对话/日志）收尾完毕后再派发后台 agent，带已播报的
        # 回复供一致性对齐；action_wait_ms>0 仅用于测试注入的确定性等待。
        if action_pending:
            background = self._spawn_background_agent(
                text, reply_text,
                history_for_agent if history_for_agent is not None else history,
            )
            try:
                wait_ms = float(self._config["pipeline"].get("action_wait_ms") or 0)
            except (TypeError, ValueError):
                wait_ms = 0.0
            if background is not None and wait_ms > 0:
                background.join(wait_ms / 1000.0)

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
        stage: str = protocol.STAGE_REPLY,
        action_pending: bool = False,
    ) -> dict:
        """Design §8 reply.package (+0012a expression, +0040 两段式 stage/action_pending);
        invalid action/expression specs are dropped, not sent.

        - ``stage="reply"``（默认）+ ``action_pending=False``：整包一次到齐（既有行为）；
        - ``stage="reply"`` + ``action_pending=True``：0040 阶段 1，只带回复，动作稍后补发；
        - ``stage="action"``：0040 阶段 2（后台补发的动作包，经 /api/pending_actions 下发）。
        """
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
            "stage": stage or protocol.STAGE_REPLY,
            "action_pending": bool(action_pending),
            "ts": float(ts if ts is not None else self._clock()),
            "tts": {
                "format": str(tts_cfg.get("format") or protocol.FMT_PCM_S16LE),
                "sample_rate": int(tts_cfg.get("sample_rate") or protocol.DEFAULT_SAMPLE_RATE),
                "channels": int(tts_cfg.get("channels") or protocol.DEFAULT_CHANNELS),
            },
        }

    # --- 0040 reply-first: background agent + pending action queue ---------------

    def take_pending_actions(self) -> list[dict]:
        """取走全部后台 agent 补发的待处理动作（取走即清空）；线程安全，绝不抛。"""
        try:
            with self._pending_lock:
                items = list(self._pending_actions)
                self._pending_actions.clear()
            return items
        except Exception:  # noqa: BLE001 - 队列操作绝不影响调用方
            log.exception("failed to take pending actions")
            return []

    def pending_action_count(self) -> int:
        """待处理动作数量（只读，不取走）；供 /api/state 决定何时拉取。"""
        try:
            with self._pending_lock:
                return len(self._pending_actions)
        except Exception:  # noqa: BLE001
            return 0

    def _spawn_background_agent(self, text: str, spoken_reply: str,
                                history: list[dict] | None) -> threading.Thread | None:
        """后台线程调 agent.handle_miss 补动作；结果进 _pending_actions。
        任务异常一律吞掉（记日志），绝不影响主链路。返回线程引用（供测试注入等待）。"""
        try:
            agent = self._ensure_agent()
        except Exception:  # noqa: BLE001
            log.exception("background agent unavailable")
            return None
        context = {"spoken_reply": spoken_reply, "reply_first": True}
        # 真实 AgentBrain.handle_miss 没有 context 形参；支持则传 context，
        # 否则把已播报回复与一致性要求并入 history 尾部（_run_loop 会原样带入 prompt）。
        kwargs: dict[str, Any] = {"history": history}
        try:
            params = inspect.signature(agent.handle_miss).parameters
            accepts_context = "context" in params or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
            )
        except (TypeError, ValueError):
            accepts_context = False
        if accepts_context:
            kwargs["context"] = context

        def task() -> None:
            try:
                if not accepts_context and spoken_reply:
                    consistency_tail = [
                        {"role": "assistant", "content": spoken_reply},
                        {"role": "user",
                         "content": "（系统提示）上面你的回复已经说给用户听了，"
                                    "请生成与这句话一致的动作，不要反驳或改口。"},
                    ]
                    kwargs["history"] = list(history or []) + consistency_tail
                result = agent.handle_miss(text, **kwargs)
                self._enqueue_pending_action(text, spoken_reply, result)
            except Exception:  # noqa: BLE001 - 后台任务异常必须吞掉
                log.exception("background reply-first agent task failed")

        thread = threading.Thread(target=task, name="reply-first-agent", daemon=True)
        self._bg_threads = [t for t in self._bg_threads if t.is_alive()]
        self._bg_threads.append(thread)
        thread.start()
        return thread

    def _enqueue_pending_action(self, original_text: str, spoken_reply: str,
                                agent_result: Any) -> None:
        """把后台 agent 的产出转成阶段 2 待处理项入队（上限 32，超了丢最旧）。"""
        reply_text, action, expression, memory_id, route_path = _take_agent_result(agent_result)
        if action is None and expression is None and memory_id is None:
            return  # agent 没有产出任何可补发的东西
        if action is not None:
            # 0027 一致性：agent 造了动作却没建记忆 → 后台补建；失败不影响入队
            try:
                memory_id, _ = self._memorize_action(
                    reply_text=spoken_reply or reply_text, action=action,
                    expression=expression, memory_id=memory_id,
                    route_path=route_path, outcome="miss",
                )
            except Exception as exc:  # noqa: BLE001
                log.warning("background action memorize failed: %s", exc)
        # 复用 package_for_device 校验动作/表情（非法 spec 丢弃），并落阶段 2 语义
        package = self.package_for_device(
            text=spoken_reply, action=action, expression=expression,
            memory_id=memory_id, stage=protocol.STAGE_ACTION, action_pending=False,
        )
        item = {
            "text": original_text,
            "reply_text": spoken_reply,
            "action": package["action"],
            "expression": package["expression"],
            "memory_id": package["memory_id"],
            "stage": protocol.STAGE_ACTION,
            "ts": _to_iso(self._clock()),
        }
        with self._pending_lock:
            while len(self._pending_actions) >= MAX_PENDING_ACTIONS:
                dropped = self._pending_actions.popleft()
                log.warning("pending action queue full, dropping oldest: %s",
                            dropped.get("text"))
            self._pending_actions.append(item)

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

    def _memorize_action(self, *, reply_text: str, action: Any, expression: Any,
                         memory_id: int | None, route_path: str | None,
                         outcome: str) -> tuple[int | None, str]:
        """0027 (④)：带动作的回答进记忆。返回 ``(memory_id, outcome)``。

        - 无 memory_id → 补建：索引优先 ``route_path``，节点不存在/为空则
          ``ensure_path(["action"])`` 兜底；outcome 记 ``"action_memorized"``。
        - 有 memory_id 且记忆里 action 与本轮不同 → 更新该记忆的
          action/expression/reply_text（不新建），outcome 不变。
        - action 相同 → 不重复写，原样返回。
        调用方兜异常：补建失败只记日志并在 route_reason 打标，process 绝不抛。"""
        if memory_id is None:
            index_path = route_path or ""
            if not index_path or self._store.get_index(index_path) is None:
                index_path = self._store.ensure_path(["action"])
            title = (reply_text or "").strip()[:20] \
                or (str(action.get("label") or "").strip() if isinstance(action, dict) else "") \
                or "动作记忆"
            new_id = self._store.create_memory(
                index_path,
                title,
                reply_text=reply_text or "",
                keywords="",
                action=action,
                expression=expression,
            )
            return new_id, "action_memorized"
        memory = self._store.get_memory(memory_id)
        if memory is None or memory.get("action") == action:
            return memory_id, outcome
        patch: dict[str, Any] = {"action": action}
        if expression is not None:
            patch["expression"] = expression
        if reply_text:
            patch["reply_text"] = reply_text
        self._store.update_memory(memory_id, **patch)
        return memory_id, outcome

    def _skip_semantic_for_speed(self) -> bool:
        """0040：reply_first 快速路径下是否跳过语义层的 LLM 精排（默认跳过）。"""
        pipeline_cfg = self._config.get("pipeline") or {}
        if not pipeline_cfg.get("reply_first", False):
            return False
        return bool(pipeline_cfg.get("reply_first_skip_semantic_judge", True))

    def _semantic_recall(self, text: str) -> tuple[dict[str, Any] | None, str]:
        """0039：三层召回的第 2/3 层。返回 ``(记忆, 命中原因)``；都不中 → ``(None, "")``。

        第 2 层：Laya 初筛召回（``shortlist_memories``，embedding 优先、Dice 兜底）——
        top1 分数达到 ``memory.semantic_hit_score``（默认 0.86）直接命中；
        第 3 层：否则把候选交给普通 LLM 精排（:func:`llm_reply.judge_same_intent`），
        选中某条即命中，none/判不出 → 交回后续 Laya 路由。**永不抛**。"""
        try:
            laya = self._ensure_laya()
            shortlist = getattr(laya, "shortlist_memories", None)
            if not callable(shortlist):
                return None, ""  # 测试替身/旧客户端没实现该方法 → 跳过该层
            candidates = shortlist(
                text,
                self._store,
                k=int(self._config["memory"].get("semantic_top_k", 3)),
                min_score=float(self._config["memory"].get("semantic_min_score", 0.45)),
            ) or []
            if not candidates:
                return None, ""
            top = candidates[0]
            if top.get("score", 0.0) >= float(self._config["memory"].get("semantic_hit_score", 1.01)):
                memory = top.get("memory")
                if isinstance(memory, dict):
                    return memory, "语义召回直接命中"
                return None, ""
            llm_cfg = self._config.get("llm") or {}
            judged = judge_same_intent(
                text,
                [item.get("memory") for item in candidates if isinstance(item, dict)],
                base_url=str(llm_cfg.get("base_url") or ""),
                api_key=str(llm_cfg.get("api_key") or ""),
                model=str(llm_cfg.get("model") or ""),
                timeout=float(llm_cfg.get("timeout") or 8.0),
            )
            index = judged.get("index")
            if isinstance(index, int) and 0 <= index < len(candidates):
                memory = candidates[index].get("memory")
                if isinstance(memory, dict):
                    return memory, "LLM 精排命中"
            return None, ""
        except Exception:  # noqa: BLE001 - 召回层绝不影响主链路
            return None, ""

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
