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

import asyncio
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
from llm_cloud import CloudLLM
from llm_reply import ReplyGenerator, judge_same_intent
from memory_store import MemoryStore

log = logging.getLogger("xiaozhi.pipeline")

DEFAULT_LAYA_BASE_URL = "http://127.0.0.1:7861"
DEFAULT_LAYA_TIMEOUT = 10.0
DEFAULT_IDLE_INTERVAL_SEC = 600
# 0040：待处理动作队列上限（超过丢最旧，记日志）
MAX_PENDING_ACTIONS = 32
# 0043：人格 idle 进化参数默认值（config 的 persona 段可覆盖）
PERSONA_IDLE_SECONDS = 1800        # 旧闸门（30 分钟无对话）——0055 后已不再作为触发条件，保留常量兼容旧配置
# 0055（用户要求）：人格进化改为**累计满这么多轮对话**后触发（原为 30 分钟无对话）。
PERSONA_EVOLVE_EVERY_TURNS = 200
PERSONA_MAX_REVISIONS_PER_DAY = 3  # 每天最多改进 2~3 次（仍是独立闸门）
PERSONA_MAX_CHARS = 400            # 进化输出超过该长度直接丢弃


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
    # 0052：idle 隐式事实提取——开关 + 最少候选轮数（不足则跳过，不调模型）
    agent.setdefault("implicit_fact_scan", True)
    agent.setdefault("implicit_fact_min_turns", 6)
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
    # 0042b：idle 上下文压缩（滚动摘要）——开关、最少未覆盖轮数、摘要长度上限、
    # 近期窗口（最近 keep_recent 条不参与压缩，天然保护刚聊过的内容）
    memory.setdefault("context_summary_enabled", True)
    memory.setdefault("context_compress_min_turns", 10)
    memory.setdefault("context_summary_max_chars", 300)
    memory.setdefault("context_recent_keep", 8)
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
    # 0043 人格 idle 进化：30 分钟没对话才进化、每天最多 3 次、输出超 400 字丢弃
    persona = dict(raw.get("persona") or {})
    persona.setdefault("evolve_every_turns", PERSONA_EVOLVE_EVERY_TURNS)  # 0055：按轮次触发
    persona.setdefault("idle_seconds", PERSONA_IDLE_SECONDS)  # 兼容旧配置，已不作闸门
    persona.setdefault("max_revisions_per_day", PERSONA_MAX_REVISIONS_PER_DAY)
    persona.setdefault("max_chars", PERSONA_MAX_CHARS)
    return {
        "laya": laya,
        "agent": agent,
        "tts": dict(raw.get("tts") or {}),
        "memory": memory,
        "llm": dict(raw.get("llm") or {}),
        "pipeline": pipeline_cfg,
        "persona": persona,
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


def _parse_iso_dt(value: Any) -> datetime | None:
    """Parse an ISO timestamp string produced by ``_to_iso``/``memory_store``;
    ``None`` when it is not parseable (never raises)."""
    try:
        return datetime.fromisoformat(str(value).strip())
    except (TypeError, ValueError):
        return None


def _cfg_int(section: Mapping[str, Any], key: str, default: int) -> int:
    """Read an integer config value; anything unparseable falls back to
    ``default`` (booleans are not numbers here)."""
    value = section.get(key, default)
    if isinstance(value, bool):
        return default
    try:
        return int(float(value))
    except (TypeError, ValueError, OverflowError):
        return default


async def _drain_stream(client: Any, prompt: str) -> str:
    chunks: list[str] = []
    async for delta in client.stream_chat(prompt):
        if delta:
            chunks.append(delta)
    return "".join(chunks)


def _collect_persona_reply(client: Any, prompt: str) -> str:
    """Collect the full evolution output from a duck-typed streaming client;
    ``asyncio.run`` when no loop is running, else a dedicated worker thread
    (same pattern as :mod:`llm_reply`)."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(_drain_stream(client, prompt))
    outcome: dict[str, Any] = {}

    def _runner() -> None:
        try:
            outcome["value"] = asyncio.run(_drain_stream(client, prompt))
        except BaseException as exc:  # noqa: BLE001 - re-raised on the caller thread
            outcome["error"] = exc

    thread = threading.Thread(target=_runner, daemon=True)
    thread.start()
    thread.join()
    if "error" in outcome:
        raise outcome["error"]
    return outcome["value"]


# 0033 (③)：前置分流的一票否决词表——文本命中任一词就不许走便宜直答
#（动作请求被当寒暄 → 机器人只回话不做动作，比 MISS 危险）
PREROUTE_ACTION_CUES: tuple[str, ...] = (
    "挥手", "挥挥", "招招", "招手", "前进", "往前", "后退", "往后",
    "左转", "右转", "转圈", "停下", "抬手", "抬头", "点头", "摇头",
    "伸手", "举起", "外展",
)


# 0051：显式"记住…"的线索词。命中即视为用户明确要求记住信息，走确定性写入兜底。
REMEMBER_CUES: tuple[str, ...] = (
    "记住", "记一下", "帮我记", "记着", "记牢", "别忘了", "记下来", "记好", "记录一下",
)


def looks_like_remember_request(text: Any) -> bool:
    """用户是否**明确要求记住**某事（纯字符串判断，不调模型）。"""
    value = "" if text is None else str(text)
    return any(cue in value for cue in REMEMBER_CUES)


# 0053：闲聊/笑话的**确定性**线索。0045 只把"不要记闲聊"写进 prompt，实测模型不稳
# 守（出现了 weather/sunny 与把笑话原文存进记忆）。这里做代码级兜底。
CHITCHAT_CUES: tuple[str, ...] = (
    "讲个笑话", "笑话", "天气", "在吗", "在不在", "你好", "您好", "嗨", "哈喽",
    "晚安", "早安", "早上好", "晚上好", "谢谢", "再见", "拜拜", "无聊", "唱歌", "唱首歌",
)
# 出现这些就说明这句话**夹带了值得记住的信息**，不能当闲聊丢掉。
# （否则「你好呀，我最近在学吉他」会被误判成闲聊，把事实一起删掉。）
FACT_MARKERS: tuple[str, ...] = (
    # 以"我"开头的自述几乎都是值得记住的信息，尽量放宽（宁可漏判也不误删）
    "我叫", "我的", "我喜欢", "我爱", "我住", "我在", "我养", "我每天", "我周末",
    "我最近", "我平时", "我有", "我想", "我打算", "我要", "我怕", "我讨厌",
    "我今年", "我明年", "我明天", "我记得", "我不", "我从来", "我一般", "我通常",
    "记住", "帮我记", "名字", "生日", "过敏", "不喜欢", "讨厌",
)


def looks_like_chitchat(text: Any) -> bool:
    """这句话是否**纯闲聊/笑话**（不含值得记住的信息）。

    判据：命中闲聊线索 **且** 不含任何事实标记。宁可漏判（不删）也不误删——
    误删会把用户真正在意的信息丢掉。"""
    value = "" if text is None else str(text)
    if not any(cue in value for cue in CHITCHAT_CUES):
        return False
    return not any(marker in value for marker in FACT_MARKERS)


# 0054：显式事实的**派生关键词**规则表。
# 背景：0051 的兜底记忆把原句直接当关键词（如「记一下，我家住在幸福小区5栋」），
# 而用户之后问的是「我住哪」——两者**没有共享 2 字组**，于是检索不到。
# 实测 0052 的隐式扫描会生成带提问式的关键词（"爱喝什么""爬山吗""会弹吗"），
# 命中率明显更好；这里把同样的思路做成**确定性规则**，不依赖模型。
_FACT_KEYWORD_RULES: tuple[tuple[tuple[str, ...], tuple[str, ...]], ...] = (
    # 注意：触发词不能用单字"住"——「记住咯」里的"住"会把住址关键词派发到无关记忆上，
    # 导致"我住哪"误命中"最爱喝冰美式"那条。用更具体的说法。
    (("住在", "我家住", "小区", "号楼", "栋", "地址", "住址"),
     ("住哪", "住在哪", "住哪儿", "家在哪", "住址")),
    (("叫", "名字", "名叫"), ("叫什么", "名字", "叫什么名字")),
    (("生日",), ("生日", "哪天生", "什么时候生日")),
    (("喜欢", "爱好", "最爱"), ("喜欢什么", "爱好", "喜欢啥")),
    (("喝",), ("喝什么", "爱喝什么")),
    (("吃", "忌口", "过敏"), ("吃什么", "过敏", "忌口")),
    (("学", "练"), ("学什么", "在学什么")),
    (("上班", "工作", "职业"), ("做什么工作", "工作")),
    (("起床", "睡觉", "几点"), ("几点", "什么时候")),
)


def derive_fact_keywords(text: Any) -> str:
    """由事实原句派生**提问式关键词**（0054）。

    返回 "原句,派生词1,派生词2…"；没有命中任何规则时只返回原句。
    纯字符串规则，不调模型；宁可多派生几个也不要让后续问法检索不到。"""
    raw = "" if text is None else str(text).strip()
    extra: list[str] = []
    for triggers, derived in _FACT_KEYWORD_RULES:
        if any(trigger in raw for trigger in triggers):
            extra.extend(word for word in derived if word not in raw)
    seen: list[str] = []
    for word in [raw, *extra]:
        if word and word not in seen:
            seen.append(word)
    return ",".join(seen)


class ProcessingPipeline:
    """总装：路由 -> 回复/agent -> 下发包 + hit_log（设计 §4.5/§6/§7/§8）。"""

    def __init__(
        self,
        store: MemoryStore,
        *,
        laya: Any = None,
        reply: Any = None,
        agent: Any = None,
        persona_llm: Any = None,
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
        # 0043：人格进化用的普通 LLM（thinking 关闭）；None 时按 llm 配置自建
        self._persona_llm = persona_llm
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

    def _ensure_persona_llm(self) -> Any:
        """0043：人格进化用的普通 LLM（thinking 关闭——进化在 idle 里跑，不求首字延迟，
        但也绝不需要思考）；配置走 llm 段，与回复共用 base_url/api_key/model。"""
        if self._persona_llm is None:
            llm_cfg = self._config.get("llm") or {}
            self._persona_llm = CloudLLM(
                base_url=str(llm_cfg.get("base_url") or ""),
                api_key=str(llm_cfg.get("api_key") or ""),
                model=str(llm_cfg.get("model") or ""),
                temperature=0.5,
                max_tokens=None,
                system_prompt="你是桌面机器人的人格维护者，只输出改进后的人格文本本身。",
                thinking="disabled",
                timeout=float(llm_cfg.get("timeout") or 60.0),
            )
        return self._persona_llm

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
        # 0042a：更早对话的滚动摘要（空串 = 无摘要），本轮流一次读出，reply 分支共用
        context_summary = self._ensure_context_summary()
        # 0043：人格文本同样本轮流一次读出（异常→空串），全部 reply 调用共用
        persona_text = self._ensure_persona()

        # 0037：确定性匹配优先（第 1 层）；0039：未命中走三层召回的第 2/3 层
        #（Laya 初筛召回 → LLM 精排）。force_agent、开关关闭、need_agent 记忆时跳过。
        # 0051：**"记住…"是"告诉你一件新事"，不是"查询旧记忆"**，所以跳过召回层。
        # 实测坑：语义精排会把「记住我家狗狗叫豆豆」与「记住我的名字叫王小明」判成
        # 同一意图（都是"要求记住某事"），于是走了 HIT 分支 → 事实丢失、还答非所问。
        announce = looks_like_remember_request(text)
        exact_match: dict[str, Any] | None = None
        if (
            not force_agent
            and not announce
            and self._config["memory"].get("exact_match_enabled", True)
        ):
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
            and not announce  # 0051：宣告新事实时不走语义召回，交给 MISS → 记忆写入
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
                text, memory=memory, history=history_arg, context_summary=context_summary,
                persona=persona_text,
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
                    text, memory=None, history=history, context_summary=context_summary,
                    persona=persona_text,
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
                    text, memory=memory, history=history_arg, context_summary=context_summary,
                    persona=persona_text,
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
                    text, memory=None, history=history_arg, context_summary=context_summary,
                    persona=persona_text,
                )
            elif self._config["pipeline"].get("reply_first", False):
                # 0040 回复优先：先同步秒回（唯一阻塞调用，目标 ≤3s），agent 转后台
                # 补动作/表情/记忆，完成后进 _pending_actions 由 UI 拉取补发。
                history_arg = history if history is not None else self._recent_history(user_turn_id)
                history_for_agent = history_arg
                reply_text, fallback_used = self._ensure_reply().generate_with_fallback(
                    text, memory=None, history=history_arg, context_summary=context_summary,
                    persona=persona_text,
                )
                route_reason = "miss_reply_first"
                used_agent = False
                action_pending = True
            else:
                used_agent = True
                agent_result = self._ensure_agent().handle_miss(text, history=history)
                reply_text, action, expression, memory_id, route_path = _take_agent_result(agent_result)

        # 0051：显式"记住…"请求的**确定性兜底**（对所有分支生效：MISS/HIT/降级都要）。
        # 实测靠后台 agent 只有约 80% 成功率，且会出现"agent 跑完却没建记忆"的
        # 策略失败；而"用户让记住就得记住"是硬需求，不能交给概率与速度。
        # 放在这里而不是 reply_first 分支内——否则命中已有记忆的那一轮会绕过它。
        if announce and memory_id is None:
            try:
                memorized_id = self._memorize_explicit_fact(text)
                if memorized_id is not None:
                    memory_id = memorized_id
                    outcome = "fact_memorized"
            except Exception:  # noqa: BLE001 - 兜底失败绝不影响回复
                log.exception("explicit-fact fallback memorization failed")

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
                # 0050：失败重试一次。实测 300 轮里 6/107（5.6%）的 agent 任务失败
                # （LLM 超时等），失败意味着**用户只听到回复、动作没来、记忆也没写**，
                # 而且是静默的——重试的性价比很高。重试仍失败只记日志，不影响主链路。
                log.exception("background reply-first agent task failed, retrying once")
                try:
                    time.sleep(1.0)
                    result = agent.handle_miss(text, **kwargs)
                    self._enqueue_pending_action(text, spoken_reply, result)
                    log.info("background agent succeeded on retry")
                except Exception:  # noqa: BLE001
                    log.exception("background agent failed after retry (giving up)")

        thread = threading.Thread(target=task, name="reply-first-agent", daemon=True)
        self._bg_threads = [t for t in self._bg_threads if t.is_alive()]
        self._bg_threads.append(thread)
        thread.start()
        return thread

    def _enqueue_pending_action(self, original_text: str, spoken_reply: str,
                                agent_result: Any) -> None:
        """把后台 agent 的产出转成阶段 2 待处理项入队（上限 32，超了丢最旧）。"""
        reply_text, action, expression, memory_id, route_path = _take_agent_result(agent_result)
        # 0053：闲聊/笑话**不写文字记忆**（用户明确要求"讲笑话只保留动作记忆"）。
        # 只删**不带动作**的纯文字记忆；带动作的照留（那是"动作记忆"）。
        if memory_id is not None and looks_like_chitchat(original_text):
            try:
                memory = self._store.get_memory(memory_id)
                if memory and not memory.get("action"):
                    self._store.delete_memory(memory_id)
                    log.info("dropped chitchat text memory id=%s for %r",
                             memory_id, str(original_text)[:20])
                    memory_id = None
            except Exception:  # noqa: BLE001 - 过滤失败不影响补发
                log.exception("chitchat memory filter failed")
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

    def _ensure_context_summary(self) -> str:
        """0042a：读更早对话的滚动摘要给 reply 当背景；空/异常一律返回 ""
        （绝不抛，摘要只是锦上添花，不许影响主链路）。"""
        try:
            data = self._store.get_context_summary()
        except Exception:  # noqa: BLE001
            log.exception("failed to read context summary")
            return ""
        summary = data.get("summary") if isinstance(data, dict) else None
        return summary if isinstance(summary, str) else ""

    def _ensure_persona(self) -> str:
        """0043：读人格文本给 reply 注入；异常一律返回 ""（绝不抛）。"""
        try:
            data = self._store.get_persona()
        except Exception:  # noqa: BLE001
            log.exception("failed to read persona")
            return ""
        text = data.get("text") if isinstance(data, dict) else None
        return text if isinstance(text, str) else ""

    # --- idle organizing ----------------------------------------------------------

    def maybe_run_idle(self, now: Any = None) -> dict | None:
        """§6 空闲整理：到点（agent.idle_interval_sec，最短 60、默认 600，0021 统一夹取）才调 organize。
        0043：organize 之后顺带尝试人格 idle 进化；0042b：再顺带尝试上下文压缩；
        0052：最后顺带尝试隐式事实提取（读上次扫描以来的全部对话，找回"没说要记
        但值得记"的信息）。四者并列、互不阻塞，任一步失败不影响其它步与返回值；
        返回值在 organize 结果上追加 ``context_compressed``（本次是否写入了新摘要）、
        ``summary_revision_turns``（本次纳入摘要的轮次数，未压缩为 0）与
        ``implicit_facts_created``（本次隐式提取新建的记忆条数，未提取/失败为 0）。"""
        if now is None:
            now = self._clock()
        now_iso = _to_iso(now)
        interval = normalize_idle_interval(self._config["agent"].get("idle_interval_sec"))
        if not should_run_idle(self._last_idle_ts, now_iso, interval):
            return None
        # 0050：顺手回收僵死任务（卡在 running 的 agent_job）——它会让 UI/脚本
        # 永久认为"还有任务在跑"，从而一直等待。放最前面，失败也不影响后续步骤。
        try:
            reaped = self._store.reap_stale_agent_jobs(
                int((self._config.get("agent") or {}).get("stale_job_sec", 600))
            )
            if reaped:
                log.info("reaped %d stale agent job(s)", reaped)
        except Exception:  # noqa: BLE001
            log.exception("stale agent job reaping failed")
        result = self._ensure_agent().organize("idle")
        self._last_idle_ts = now_iso
        # 0043 人格进化：独立 try/except——进化失败绝不影响 organize 的结果与返回值
        try:
            self._maybe_evolve_persona(now_iso)
        except Exception:  # noqa: BLE001 - 进化是锦上添花，任何失败都保持原样
            log.exception("persona evolution failed (persona kept unchanged)")
        # 0042b 上下文压缩：同样独立 try/except——压缩失败不影响 organize/人格进化
        try:
            summary_flags = self._maybe_compress_context()
        except Exception:  # noqa: BLE001 - 压缩是锦上添花，任何失败都保持原样
            log.exception("context compression failed (summary kept unchanged)")
            summary_flags = {"context_compressed": False, "summary_revision_turns": 0}
        # 0052 隐式事实提取：独立 try/except——失败不影响 organize/人格进化/压缩
        implicit_created = 0
        try:
            implicit_created = self._maybe_scan_implicit_facts()
        except Exception:  # noqa: BLE001 - 隐式提取是锦上添花，任何失败都保持原样
            log.exception("implicit fact scan failed")
        if isinstance(result, dict):
            merged = dict(result)
            merged.update(summary_flags)
            merged["implicit_facts_created"] = implicit_created
            return merged
        return result

    def _maybe_compress_context(self) -> dict:
        """0042b：idle 上下文压缩——把「摘要还没覆盖到、又不在最近窗口」的旧对话
        增量合并进滚动摘要。返回 ``{"context_compressed": bool,
        "summary_revision_turns": int}``（后者 = 本次纳入摘要的轮次数，0 = 未压缩）。

        任一闸门不过/任一步失败 → 不写库、原摘要与 covered_until 原样保留：

        1. ``memory.context_summary_enabled``（默认 true）为 false → 跳过；
        2. ``turns_before(covered_until, keep_recent)`` 不足
           ``memory.context_compress_min_turns``（默认 10）条 → 跳过（不调 LLM）；
        3. 摘要 LLM 返回空/抛错 → 保持原摘要；
        4. 写库时 covered_until 推进到本次纳入的最大轮次 id（不推进会重复压缩同一批）。
        """
        memory_cfg = self._config.get("memory") or {}
        if not memory_cfg.get("context_summary_enabled", True):
            return {"context_compressed": False, "summary_revision_turns": 0}
        try:
            data = self._store.get_context_summary()
            covered_until = int(data.get("covered_until") or 0)
        except Exception:  # noqa: BLE001
            log.exception("failed to read context summary for compression")
            return {"context_compressed": False, "summary_revision_turns": 0}
        keep_recent = max(0, _cfg_int(memory_cfg, "context_recent_keep", 8))
        min_turns = max(0, _cfg_int(memory_cfg, "context_compress_min_turns", 10))
        max_chars = max(1, _cfg_int(memory_cfg, "context_summary_max_chars", 300))
        try:
            turns = self._store.turns_before(covered_until, keep_recent)
        except Exception:  # noqa: BLE001
            log.exception("failed to read uncovered turns for compression")
            return {"context_compressed": False, "summary_revision_turns": 0}
        if len(turns) < min_turns:
            return {"context_compressed": False, "summary_revision_turns": 0}
        # store 轮次（role/text）转成摘要器的 {"role", "content"} 形状（与 _recent_history 同款）
        payload = [
            {"role": turn.get("role"), "content": turn.get("text")}
            for turn in turns
            if isinstance(turn, Mapping) and turn.get("role") in ("user", "assistant")
        ]
        if not payload:
            return {"context_compressed": False, "summary_revision_turns": 0}
        old_summary = data.get("summary") if isinstance(data, dict) else ""
        try:
            new_summary = self._ensure_reply().summarize_context(
                old_summary if isinstance(old_summary, str) else "",
                payload,
                max_chars=max_chars,
            )
        except Exception as exc:  # noqa: BLE001 - 摘要失败 → 保持原样
            log.warning("context summarization failed, keeping old summary: %s", exc)
            return {"context_compressed": False, "summary_revision_turns": 0}
        new_summary = str(new_summary or "").strip()
        if not new_summary:
            log.info("context summary came back empty, keeping old summary (covered_until=%d)",
                     covered_until)
            return {"context_compressed": False, "summary_revision_turns": 0}
        covered_to = max(int(turn.get("id") or 0) for turn in turns)
        if covered_to <= covered_until:
            return {"context_compressed": False, "summary_revision_turns": 0}
        self._store.set_context_summary(new_summary, covered_to)
        log.info("context summary compressed: %d turns folded in (covered_until %d -> %d)",
                 len(payload), covered_until, covered_to)
        return {"context_compressed": True, "summary_revision_turns": len(payload)}

    def _maybe_scan_implicit_facts(self) -> int:
        """0052：idle 隐式事实提取——把「上次扫描之后到现在」的**全部**对话交给
        agent（``extract_implicit_facts``），找出用户没明确要求记住、但值得长期
        记住的信息（喜好/习惯/饮食禁忌/个人信息/约定），由 agent 用 remember
        写进记忆。返回本次新建的记忆条数。

        水位线 ``fact_scan.scanned_until`` 的推进规则（漏扫比重扫严重，宁可不推）：

        1. ``agent.implicit_fact_scan``（默认 true）为 false → 跳过；
        2. ``turns_before(scanned_until, 0)``（keep_recent=0 = 要全部）不足
           ``agent.implicit_fact_min_turns``（默认 6）条 → 跳过且**不调模型**；
        3. agent 返回 error / 抛异常 / 没有该方法 → 水位线**不动**（下个 idle
           周期重扫同一批，不会漏）；
        4. 成功（即使 created=0，模型判定没什么可记）→ 水位线推进到被扫描的
           最后一条对话 id，同一批不重扫。

        绝不抛：调用处（maybe_run_idle）另有独立 try/except 兜底。"""
        agent_cfg = self._config.get("agent") or {}
        if not agent_cfg.get("implicit_fact_scan", True):
            return 0
        min_turns = max(0, _cfg_int(agent_cfg, "implicit_fact_min_turns", 6))
        try:
            scanned_until = int(self._store.get_fact_scan().get("scanned_until") or 0)
        except Exception:  # noqa: BLE001
            log.exception("failed to read fact scan watermark")
            return 0
        try:
            turns = self._store.turns_before(scanned_until, 0)  # keep_recent=0：要全部
        except Exception:  # noqa: BLE001
            log.exception("failed to read turns for implicit fact scan")
            return 0
        if len(turns) < min_turns:
            return 0
        # store 轮次（role/text）转成 agent 的 {"role", "content"} 形状（与压缩同款）
        payload = [
            {"role": turn.get("role"), "content": turn.get("text")}
            for turn in turns
            if isinstance(turn, Mapping) and turn.get("role") in ("user", "assistant")
        ]
        if not payload:
            return 0
        try:
            outcome = self._ensure_agent().extract_implicit_facts(payload)
        except Exception as exc:  # noqa: BLE001 - 假件没有该方法/内部异常 → 下次重试
            log.warning("implicit fact scan agent failed: %s: %s", type(exc).__name__, exc)
            return 0
        if not isinstance(outcome, dict) or outcome.get("error"):
            return 0  # 失败不推进水位线：下次 idle 重试同一批，不会漏
        created = outcome.get("created")
        created = created if isinstance(created, int) and not isinstance(created, bool) and created > 0 else 0
        covered_to = max(int(turn.get("id") or 0) for turn in turns)
        if covered_to <= scanned_until:
            return 0
        self._store.set_fact_scan(covered_to)
        log.info("implicit fact scan: %d new fact(s), watermark %d -> %d",
                 created, scanned_until, covered_to)
        return created

    def _maybe_evolve_persona(self, now_iso: str) -> dict | None:
        """0043：idle 人格进化。任一闸门不过/任一步失败 → 返回 None 且**保持原文**：

        1. 距最近一条对话 < ``persona.idle_seconds``（默认 1800s = 30 分钟）→ 跳过；
        2. 今天（本地时区 00:00 起）的修订次数 ≥ ``persona.max_revisions_per_day``
           （默认 3）→ 跳过；
        3. 用普通 LLM（thinking 关闭）按「现有人格 + 记忆摘要 + 硬约束」改进一次；
        4. 输出为空、与原文相同或超过 ``persona.max_chars``（默认 400）→ 丢弃不写库。

        绝不抛：organize 与主链路不受任何影响。"""
        cfg = self._config.get("persona") or {}
        idle_seconds = max(0, _cfg_int(cfg, "idle_seconds", PERSONA_IDLE_SECONDS))  # 已不再作闸门（保留读取，兼容旧配置）
        max_per_day = max(0, _cfg_int(cfg, "max_revisions_per_day", PERSONA_MAX_REVISIONS_PER_DAY))
        max_chars = max(0, _cfg_int(cfg, "max_chars", PERSONA_MAX_CHARS))
        now_dt = _parse_iso_dt(now_iso) or datetime.now()

        # 闸门 1（0055，用户要求）：**自上次修订以来累计满 evolve_every_turns 轮对话**
        # 才进化。原实现是"距最近一条对话满 idle_seconds（30 分钟）"，现改为按轮次触发。
        every_turns = max(1, _cfg_int(cfg, "evolve_every_turns", PERSONA_EVOLVE_EVERY_TURNS))
        try:
            turns_since = self._store.turns_since_last_persona_revision()
        except Exception:  # noqa: BLE001 - 统计失败就跳过本次进化
            turns_since = 0
        if turns_since < every_turns:
            return None

        # 闸门 2：每日修订上限（persona_revision 日志计数）
        midnight = datetime.combine(now_dt.date(), datetime.min.time()).isoformat(timespec="seconds")
        try:
            revisions_today = self._store.persona_revisions_since(midnight)
        except Exception:  # noqa: BLE001
            revisions_today = 0
        if revisions_today >= max_per_day:
            return None

        # 组 prompt：现有人格 + 记忆摘要 + 硬约束
        try:
            current = self._store.get_persona()
        except Exception:  # noqa: BLE001
            log.exception("failed to read persona for evolution")
            return None
        old_text = str(current.get("text") or "")
        if not old_text.strip():
            return None
        prompt = self._build_persona_evolve_prompt(old_text)

        try:
            new_text = _collect_persona_reply(self._ensure_persona_llm(), prompt)
        except Exception as exc:  # noqa: BLE001 - 超时/网络异常 → 保持原样
            log.warning("persona evolution LLM failed, keeping old persona: %s", exc)
            return None
        new_text = str(new_text or "").strip()
        # 长度上限：超长（或为空）→ 丢弃本次改进，保留原文本不写库
        if not new_text or len(new_text) > max_chars:
            log.info(
                "persona evolution discarded (empty=%s, len=%d, max_chars=%d)",
                not new_text, len(new_text), max_chars,
            )
            return None
        if new_text == old_text:
            return None  # 没变化就不浪费当日修订额度

        written = self._store.set_persona(new_text)
        log.info("persona evolved to revision %s", written.get("revision"))
        return written

    def _build_persona_evolve_prompt(self, old_text: str) -> str:
        """0043：进化 prompt = 现有人格 + 记忆摘要（title/keywords/reply_text 前 40 字，
        最多 30 条）+ 防漂移硬约束。纯拼串，不调模型。"""
        try:
            memories = self._store.list_memories(limit=30)
        except Exception:  # noqa: BLE001 - 摘要拿不到就空着，进化照做
            memories = []
        digest_lines: list[str] = []
        for position, item in enumerate(memories, start=1):
            if not isinstance(item, Mapping):
                continue
            parts = [f"{position}. 标题：{str(item.get('title') or '').strip() or '（无）'}"]
            keywords = str(item.get("keywords") or "").strip()
            if keywords:
                parts.append(f"关键词：{keywords}")
            reply = str(item.get("reply_text") or "").strip()[:40]
            if reply:
                parts.append(f"上次回复：{reply}")
            digest_lines.append(" | ".join(parts))
        digest = "\n".join(digest_lines) if digest_lines else "（还没有记忆）"
        return (
            "下面是桌面机器人的当前人格文本，以及最近用得最多的记忆摘要。"
            "请结合记忆对人格做一次小幅改进（比如融入用户已经表现出的兴趣、口头禅、"
            "或把说话风格磨得更自然），保持原意：\n\n"
            f"{old_text}\n\n"
            "记忆摘要（最多 30 条，越靠前越常用）：\n"
            f"{digest}\n\n"
            "硬约束（必须全部遵守）：\n"
            "1. 不得改动身份与外形能力：瓦力式履带桌面机器人；圆屏是脸、只显示眼睛没有嘴；"
            "两侧各一条手臂、可以外展和上抬；头部只能上抬、不能左右转；靠左右两条履带移动。\n"
            "2. 不得声称拥有人类身体、联网能力或看摄像头的能力。\n"
            "3. 不得编造用户没说过的事，只依据事实说话。\n"
            "4. 保持中文口语、短句为主（通常不超过 50 字），轻松可爱但不过度卖萌。\n"
            "5. 输出只给人格文本本身：不要解释、不要 Markdown、不要加引号。"
        )

    def _memorize_explicit_fact(self, text: str) -> int | None:
        """0051：把用户**明确要求记住**的事实同步写进记忆，返回新记忆 id。

        这是确定性兜底，不依赖后台 agent——实测 agent 对"记住…"类请求只有约
        80% 的成功率，而且会出现"agent 正常跑完却压根没建记忆"的策略失败。
        写最朴素的一条：title/keywords 都用原话、索引挂 user_info 下；
        后台 agent 之后仍可用它的查重/更新逻辑去完善（查重会命中这条）。
        已存在同样说法时返回 None（不重复写）。任何失败都返回 None，绝不抛。
        """
        try:
            raw = str(text or "").strip()
            if not raw:
                return None
            # 去重**只认完全相同的说法**，绝不能用模糊匹配：实测「记住我家狗狗叫豆豆」
            # 与「记住我的名字叫王小明」共享 bigram「住我」（不在停用词表里），会被
            # 模糊匹配判成"已经存过"，导致新事实被静默丢弃。
            try:
                existing = {
                    str(item.get("keywords") or "").strip()
                    for item in self._store.find_memories("user_info", include_descendants=True)
                }
            except Exception:  # noqa: BLE001
                existing = set()
            if raw in existing:
                return None
            path = self._store.ensure_path(["user_info"])
            title = raw[:24] or "用户信息"
            # 0054：关键词带上**派生提问式**，否则"我住哪"这类后续问法检索不到。
            return self._store.create_memory(
                path, title, reply_text=raw, keywords=derive_fact_keywords(raw),
            )
        except Exception:  # noqa: BLE001 - 兜底失败绝不影响回复下发
            log.exception("explicit fact memorization failed")
            return None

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
