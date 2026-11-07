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
import os
import re
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Mapping

import action_model
import action_policy
import candidate_ranking
from action_intent import parse_action_intent
from action_planner import adapt_recalled_action, build_action_plan
import expression_model
import expressive_actions
import protocol
import memory_context
import retrieval_fusion
import person_profile
from agent_brain import AgentBrain
from conversation_capabilities import SPEECH_OUTPUT_RULES
from laya_client import LayaClient, LayaError
from laya_client_config import laya_client_flag_kwargs
from llm_cloud import CloudLLM
from llm_reply import ReplyGenerator, judge_same_intent
from local_context import (format_local_time_answer, get_local_context,
                           local_time_query_kind)
from memory_store import MemoryStore
from web_search import (NativeSearchReply, is_explicit_search_request,
                        search_opted_out, should_block_offline_volatile, should_route_to_search_reply,
                        web_search_enabled)
try:
    from fact_recall import can_recall_user_facts, recall_user_facts
except ImportError:  # compatibility with builds before conversation-fact recall ships
    can_recall_user_facts = None
    recall_user_facts = None
try:
    from fact_index_runtime import FactIndexRuntime
except ImportError:  # compatibility with builds before the optional index ships
    FactIndexRuntime = None
try:
    from keyword_index_runtime import KeywordIndexRuntime
except ImportError:  # compatibility while the optional keyword index is absent
    KeywordIndexRuntime = None

log = logging.getLogger("xiaozhi.pipeline")

DEFAULT_LAYA_BASE_URL = "http://127.0.0.1:7861"
DEFAULT_LAYA_TIMEOUT = 10.0
# 0040：待处理动作队列上限（超过丢最旧，记日志）
MAX_PENDING_ACTIONS = 32


def _canonical_storage_path(value: Any) -> str | None:
    if value is None:
        return None
    try:
        raw = os.fspath(value)
    except TypeError:
        return None
    if not isinstance(raw, str) or not raw or raw == ":memory:" or raw.startswith("memory:"):
        return None
    return os.path.normcase(os.path.realpath(os.path.abspath(raw)))


def _same_storage_file(left: Any, right: Any) -> bool:
    left_path, right_path = _canonical_storage_path(left), _canonical_storage_path(right)
    if left_path is not None and right_path is not None and left_path == right_path:
        return True
    if left is None or right is None:
        return False
    try:
        return os.path.samefile(os.fspath(left), os.fspath(right))
    except (OSError, TypeError, ValueError):
        return False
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
    metrics: dict = field(default_factory=dict)
    entity_context: dict | None = None
    speech_mode: str = "speech"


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
    # 0052：idle 隐式事实提取——开关 + 最少候选轮数（不足则跳过，不调模型）
    agent.setdefault("implicit_fact_scan", True)
    agent.setdefault("implicit_fact_min_turns", 6)
    memory = dict(raw.get("memory") or {})
    # The fact sidecar is opt-in until explicitly enabled.  Parse the switch
    # strictly: JSON strings such as "false" must never enable a worker.
    memory["fact_index_enabled"] = memory.get("fact_index_enabled") is True
    memory.setdefault("fact_index_path", None)
    memory["fact_index_query_timeout_ms"] = max(1, min(500, _cfg_int(memory, "fact_index_query_timeout_ms", 100)))
    memory["fact_index_queue_size"] = max(1, min(64, _cfg_int(memory, "fact_index_queue_size", 8)))
    # Keywords are strictly opt-in. Every numeric setting is clamped to the
    # contract range so malformed or extreme config values stay bounded.
    memory["keyword_index_enabled"] = memory.get("keyword_index_enabled") is True
    memory.setdefault("keyword_index_path", None)
    memory["keyword_index_query_timeout_ms"] = max(1, min(250, _cfg_int(memory, "keyword_index_query_timeout_ms", 80)))
    memory["keyword_index_queue_size"] = max(1, min(64, _cfg_int(memory, "keyword_index_queue_size", 8)))
    memory["keyword_index_max_entities"] = max(1, min(3, _cfg_int(memory, "keyword_index_max_entities", 3)))
    memory["keyword_index_max_sources"] = max(1, min(6, _cfg_int(memory, "keyword_index_max_sources", 6)))
    memory["keyword_context_max_chars"] = max(1, min(2400, _cfg_int(memory, "keyword_context_max_chars", 2400)))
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
    # 0040 回复优先：MISS 时普通 LLM 先回复文字，agent 转后台补动作。
    # AppRuntime 路径通过带 turn_id 的 SSE 事件传递后台结果；/api/pending_actions
    # 仅保留给旧同步 API 调用方，不是新控制台的动作关联通道。
    # 代码里**默认 false**（保持既有同步行为，避免影响既有测试与旧部署）；
    # 本项目实际在 config.json 里显式开启："pipeline": {"reply_first": true}。
    pipeline_cfg = dict(raw.get("pipeline") or {})
    pipeline_cfg.setdefault("reply_first", False)
    pipeline_cfg.setdefault("chat_fast_path", True)
    # 仅供测试注入：>0 时 process() 派发后台任务后最多等这么多毫秒（0 = 完全不阻塞主链路）
    pipeline_cfg.setdefault("action_wait_ms", 0)
    # 0040 提速：reply_first 模式下，语义层的「LLM 精排」会给每次 MISS 增加约 1~2s，
    # 而实测它带来的命中增量是 0（keywords 写全后确定性层已覆盖）。既然用户要求
    # "语音回复尽量 3s 内"，就让快速路径跳过这次 LLM 调用（确定性匹配仍然保留）。
    # 需要语义层时把它设成 false。
    pipeline_cfg.setdefault("reply_first_skip_semantic_judge", True)
    pipeline_cfg.setdefault("action_templates_enabled", True)
    pipeline_cfg["expressive_actions_enabled"] = pipeline_cfg.get("expressive_actions_enabled") is True
    web_search_cfg = dict(raw.get("web_search") or {})
    web_search_cfg["enabled"] = web_search_cfg.get("enabled", False) is True
    web_search_cfg["count"] = max(1, min(5, _cfg_int(web_search_cfg, "count", 3)))
    try:
        web_search_timeout = float(web_search_cfg.get("timeout", 8.0))
    except (TypeError, ValueError, OverflowError):
        web_search_timeout = 8.0
    web_search_cfg["timeout"] = max(0.2, min(15.0, web_search_timeout))
    # 0043 人格 idle 进化：30 分钟没对话才进化、每天最多 3 次、输出超 400 字丢弃
    persona = dict(raw.get("persona") or {})
    persona.setdefault("evolve_every_turns", PERSONA_EVOLVE_EVERY_TURNS)  # 0055：按轮次触发
    persona.setdefault("idle_seconds", PERSONA_IDLE_SECONDS)  # 兼容旧配置，已不作闸门
    persona.setdefault("max_revisions_per_day", PERSONA_MAX_REVISIONS_PER_DAY)
    persona.setdefault("max_chars", PERSONA_MAX_CHARS)
    profile = dict(raw.get("person_profile") or {})
    profile["enabled"] = profile.get("enabled", True) is True
    profile["every_retrievals"] = max(1, min(1000, _cfg_int(profile, "every_retrievals", 10)))
    profile["max_chars"] = max(1, min(300, _cfg_int(profile, "max_chars", 300)))
    profile["max_updates_per_idle"] = max(1, min(2, _cfg_int(profile, "max_updates_per_idle", 2)))
    return {
        "laya": laya,
        "agent": agent,
        "tts": dict(raw.get("tts") or {}),
        "memory": memory,
        "llm": dict(raw.get("llm") or {}),
        "pipeline": pipeline_cfg,
        "web_search": web_search_cfg,
        "persona": persona,
        "person_profile": profile,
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


_AGENT_CONTEXT_COUNT_KEYS = (
    "history_input_messages", "history_input_chars",
    "history_included_messages", "history_included_chars",
    "history_omitted_messages", "history_omitted_chars",
)


def _safe_agent_context_metrics(result: Any) -> dict[str, int | bool] | None:
    """Return only bounded-shape, content-free history counters from agent metadata."""
    if not isinstance(result, Mapping):
        return None
    metadata = result.get("context_metrics")
    if not isinstance(metadata, Mapping):
        return None
    safe: dict[str, int | bool] = {}
    for key in _AGENT_CONTEXT_COUNT_KEYS:
        value = metadata.get(key)
        if type(value) is not int or value < 0:
            return None
        safe[key] = value
    omitted = metadata.get("history_omitted")
    if type(omitted) is not bool:
        return None
    safe["history_omitted"] = omitted
    if type(metadata.get("entity_context_omitted")) is bool:
        safe["entity_context_omitted"] = metadata["entity_context_omitted"]
    return safe


def _maintenance_interrupted(cancel_event: threading.Event | None,
                             deadline: float | None) -> bool:
    return bool((cancel_event is not None and cancel_event.is_set()) or
                (deadline is not None and time.monotonic() >= deadline))


async def _drain_stream(client: Any, prompt: str) -> str:
    chunks: list[str] = []
    async for delta in client.stream_chat(prompt):
        if delta:
            chunks.append(delta)
    return "".join(chunks)


async def _drain_profile_stream(client: Any, prompt: str, max_tokens: int = 128, *,
                                stop_event: threading.Event | None = None,
                                cancel_event: threading.Event | None = None) -> str:
    chunks: list[str] = []
    try:
        stream = client.stream_chat(prompt, max_tokens=max_tokens)
    except TypeError:  # compatibility with older/simple injected clients
        stream = client.stream_chat(prompt)
    async for delta in stream:
        if ((stop_event is not None and stop_event.is_set()) or
                (cancel_event is not None and cancel_event.is_set())):
            raise InterruptedError("profile selection stopped")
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


def _collect_profile_reply(client: Any, prompt: str, *,
                           cancel_event: threading.Event | None = None,
                           deadline: float | None = None,
                           timeout: float = 20.0) -> str:
    """Wait a bounded time for a daemon selector worker; late output is discarded.

    A blocking stdlib HTTP read may keep its daemon thread alive until the socket
    read returns. The caller still returns at the wall deadline, and the local
    stop event prevents any subsequently received data from being accepted.
    """
    if _maintenance_interrupted(cancel_event, deadline):
        raise InterruptedError("profile selection interrupted")
    if deadline is not None:
        timeout = min(timeout, max(0.001, deadline - time.monotonic()))
    outcome: dict[str, Any] = {}
    finished = threading.Event()
    stop_event = threading.Event()

    def _runner() -> None:
        try:
            outcome["value"] = asyncio.run(_drain_profile_stream(
                client, prompt, max_tokens=128,
                stop_event=stop_event, cancel_event=cancel_event))
        except BaseException as exc:  # noqa: BLE001 - re-raised on the caller thread
            outcome["error"] = exc
        finally:
            finished.set()

    thread = threading.Thread(target=_runner, daemon=True)
    thread.start()
    expires = time.monotonic() + timeout
    while not finished.is_set():
        if cancel_event is not None and cancel_event.is_set():
            stop_event.set()
            raise InterruptedError("profile selection cancelled")
        remaining = expires - time.monotonic()
        if remaining <= 0 or (deadline is not None and time.monotonic() >= deadline):
            stop_event.set()
            raise TimeoutError("profile selection timeout")
        finished.wait(min(0.05, remaining))
    if cancel_event is not None and cancel_event.is_set():
        stop_event.set()
        raise InterruptedError("profile selection cancelled")
    if deadline is not None and time.monotonic() >= deadline:
        stop_event.set()
        raise TimeoutError("profile selection deadline exceeded")
    if "error" in outcome:
        raise outcome["error"]
    return outcome["value"]


# 0033 (③)：前置分流的一票否决词表——文本命中任一词就不许走便宜直答
#（动作请求被当寒暄 → 机器人只回话不做动作，比 MISS 危险）
PREROUTE_ACTION_CUES: tuple[str, ...] = (
    "挥手", "挥挥", "招招", "招手", "前进", "往前", "向前", "后退", "往后", "向后",
    "左转", "右转", "左拐", "右拐", "向左", "向右", "转圈", "停下", "抬手", "抬头",
    "点头", "摇头", "伸手", "举起", "外展", "动作", "执行",
    # Conservative English fallbacks for mixed chat/action requests.
    "wave", "raise", "lift", "turn left", "turn right", "move forward", "go forward",
    "go back", "walk", "nod", "shake head",
)


# 0051：显式"记住…"的线索词。命中即视为用户明确要求记住信息，走确定性写入兜底。
REMEMBER_CUES: tuple[str, ...] = (
    "记住", "记一下", "帮我记", "记着", "记牢", "别忘了", "记下来", "记好", "记录一下",
)


def looks_like_remember_request(text: Any) -> bool:
    """用户是否**明确要求记住**某事（纯字符串判断，不调模型）。"""
    value = "" if text is None else str(text)
    compact = re.sub(r"\s+", "", value)

    # Recall/confirmation questions mention remembering but ask about a prior
    # save. Keep these on the normal recall path (a trailing question mark by
    # itself is not enough to reject a command: "记住我喜欢蓝莓，好吗？").
    if re.search(r"(?:记住|记着|记下|记牢)(?:了)?(?:什么|啥|哪些|哪件|什么内容)", compact):
        return False
    if re.search(r"(?:你|妳|您)?(?:记住|记着|记下|记牢)(?:了)?(?:吗|没|没有|了吗|了没有)[？?。！!]*$", compact):
        return False
    if re.search(r"(?:不要|别|不用|无需|不必)(?:再)?(?:给我|帮我)?(?:记住|记一下|记着|记牢|记下来|记好|记录一下)", compact):
        return False

    # A quoted mention is not itself an instruction. An explicit cue outside
    # the quotation still qualifies, e.g. 记住“我喜欢蓝莓”。
    outside_quotes = re.sub(r"[“‘\"「『].*?[”’\"」』]", "", compact)
    return any(cue in outside_quotes for cue in REMEMBER_CUES)


def _asks_about_recent_dialogue(text: Any) -> bool:
    """Recognize narrow questions that ask us to recall a recent utterance."""
    value = re.sub(r"\s+", "", "" if text is None else str(text))
    return bool(
        re.search(r"(?:刚才|刚刚|之前|上一句|前一句).{0,12}(?:你让我记|让我记|说了什么|说的什么|是什么|内容|哪句|什么|啥)", value)
        or re.search(r"(?:你让我记|让我记)(?:住)?(?:的|了)?(?:什么|啥|哪件|哪些)", value)
    )


def _asks_what_user_asked_to_remember(text: Any) -> bool:
    value = re.sub(r"\s+", "", "" if text is None else str(text))
    return bool(re.search(
        r"(?:我)?(?:刚才|之前|刚刚)(?:有)?(?:没有)?(?:让你|请你|叫你)?(?:帮我)?记(?:住|一下)(?:了)?(?:些什么|什么|啥|哪些)",
        value,
    ))


def _explicit_remember_source(text: Any) -> bool:
    """Whether a user turn is a direct, affirmative remember-plus-fact request."""
    value = str(text or "").strip()
    if not value or any(mark in value for mark in "?？"):
        return False
    compact = re.sub(r"\s+", "", value)
    # The cue must be an actual leading instruction, not quoted or reported speech.
    command = re.match(
        r"^(?:(?:请|麻烦|拜托|你)?(?:帮我)?(?:记住|记一下|记着|记牢|记下来|记好|记录一下)|"
        r"别忘了)", compact,
    )
    if not command:
        return False
    statement = compact[command.end():]
    if not statement or re.search(r"(?:不要|别|不用|无需|不必|吗|什么|啥|是不是)", statement):
        return False
    # Require a simple factual assertion in the command payload. This keeps
    # vague requests such as "记住这个" out of source evidence.
    return bool(re.search(
        r"(?:我(?:的|叫|是|喜欢|爱|住|在|有|养|姓|平时|每天|周末|最近|怕|讨厌)|"
        r"(?:昵称|名字|生日|过敏|地址|职业|工作|密码|目标|计划|习惯|宠物|狗狗|猫咪).{0,12}(?:是|叫|为|在|喜欢|叫做|不喜欢|讨厌))",
        statement,
    ))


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
    # Treat a leading request to hear/tell a joke as chitchat intent, not as a
    # durable "我想" fact marker. Keep the rest of the utterance intact so a
    # later self-report or action still defeats this shortcut.
    marker_text = re.sub(
        r"^\s*我想(?=(?:听(?:你)?(?:讲)?|讲|来)?(?:一个|个)?笑话)", "", value
    )
    return not any(marker in marker_text for marker in FACT_MARKERS)


def _has_action_intent(text: Any) -> bool:
    checker = getattr(action_policy, "has_action_intent", None)
    if callable(checker):
        try:
            return bool(checker(str(text or "")))
        except Exception:  # classifier failure should keep the action-capable path
            return True
    value = str(text or "").lower()
    return any(cue.lower() in value for cue in PREROUTE_ACTION_CUES)


_ACTION_DISPLAY_LABELS = {
    "head_up": "抬头", "head_down": "低头", "nod": "点头",
    "shake_head": "摇头", "wave": "挥手", "forward": "前进",
    "backward": "后退", "turn_left": "左转", "turn_right": "右转",
    "look_left": "看向左边", "look_right": "看向右边",
    "forward_then_stop": "前进后停下", "intent_sequence": "顺序动作",
    "intent_parallel": "同时动作",
}
_ACTION_TEXT_ALIASES = (
    ("前进", ("前进", "往前走", "向前走")),
    ("后退", ("后退", "往后走", "向后走", "往回走", "向回走")),
    ("左转", ("左转", "左拐", "向左边拐", "往左边拐")),
    ("右转", ("右转", "右拐", "向右边拐", "往右边拐")),
    ("抬头", ("抬头", "抬起头")), ("低头", ("低头", "低下头")),
    ("点头", ("点头", "点点头")), ("摇头", ("摇头", "摇摇头")),
    ("挥手", ("挥手", "招手")),
    ("看向左边", ("看向左边", "朝左边看", "望向左边")),
    ("看向右边", ("看向右边", "朝右边看", "望向右边")),
    ("抬左臂", ("抬左臂", "举左手", "举左臂")),
    ("抬右臂", ("抬右臂", "举右手", "举右臂")),
    ("抬双臂", ("抬双臂", "举双手", "举双臂")),
)


def _explicit_action_labels(text: str) -> list[str]:
    value = str(text or "")
    labels = [label for label, aliases in _ACTION_TEXT_ALIASES
              if any(alias in value for alias in aliases)]
    return list(dict.fromkeys(labels))


def _action_display_label(action: Any, intent_text: str = "") -> str:
    if not isinstance(action, Mapping):
        return "动作"
    if intent_text:
        intent = parse_action_intent(intent_text)
        labels = []
        for clause in intent.clauses:
            label = (_ACTION_DISPLAY_LABELS.get(clause.kind)
                     if clause.kind in _ACTION_DISPLAY_LABELS else None)
            if clause.kind == "move":
                label = "前进" if clause.direction == "forward" else "后退"
            elif clause.kind == "turn":
                label = "左转" if clause.direction == "left" else "右转"
            elif clause.kind == "look":
                label = "看向左边" if clause.direction == "left" else "看向右边"
            elif clause.kind == "raise_arm":
                label = {"left_arm": "抬左臂", "right_arm": "抬右臂",
                         "both_arms": "抬双臂"}.get(clause.body_part)
            if label:
                labels.append(label)
        if labels:
            pairs = []
            seen = set()
            for clause, label in zip(intent.clauses, labels):
                if label in seen:
                    continue
                if pairs:
                    pairs.append("同时" if clause.relation == "simultaneous" else "然后")
                pairs.append(label)
                seen.add(label)
            return "".join(pairs) if len(seen) > 1 else labels[0]
        explicit_labels = _explicit_action_labels(intent_text)
        if explicit_labels:
            return "然后".join(explicit_labels) if len(explicit_labels) > 1 else explicit_labels[0]

    # Infer only semantics supported by the validated motion channels; action
    # names and labels are descriptive metadata and may be wrong.
    joints: dict[str, list[float]] = {}
    tracks: dict[str, list[float]] = {}
    for frame in action.get("keyframes") or []:
        if not isinstance(frame, Mapping):
            continue
        for joint, value in (frame.get("joints") or {}).items():
            if isinstance(value, (int, float)):
                joints.setdefault(str(joint), []).append(float(value))
        for track, value in (frame.get("tracks") or {}).items():
            if isinstance(value, (int, float)):
                tracks.setdefault(str(track), []).append(float(value))
    labels = []
    if "turn" in tracks:
        if any(v > 0 for v in tracks["turn"]):
            labels.append("左转")
        if any(v < 0 for v in tracks["turn"]):
            labels.append("右转")
    if "linear" in tracks:
        if any(v > 0 for v in tracks["linear"]):
            labels.append("前进")
        if any(v < 0 for v in tracks["linear"]):
            labels.append("后退")
    if "head_lift" in joints:
        if any(v > action_model.JOINT_NEUTRAL for v in joints["head_lift"]):
            labels.append("抬头")
        if any(v < action_model.JOINT_NEUTRAL for v in joints["head_lift"]):
            labels.append("低头")
    if "head_yaw" in joints:
        if any(v > action_model.JOINT_NEUTRAL for v in joints["head_yaw"]):
            labels.append("看向左边")
        if any(v < action_model.JOINT_NEUTRAL for v in joints["head_yaw"]):
            labels.append("看向右边")
    arm_labels = []
    for joint, label in (("left_arm_lift", "抬左臂"), ("right_arm_lift", "抬右臂"),
                         ("left_arm_abduct", "张左臂"), ("right_arm_abduct", "张右臂")):
        values = joints.get(joint, [])
        if any(v != action_model.JOINT_NEUTRAL for v in values):
            arm_labels.append(label)
    labels.extend(arm_labels)
    labels = list(dict.fromkeys(labels))
    if len(labels) == 1:
        return labels[0]
    if labels:
        return "组合动作"
    return "动作方案"


def _action_feedback(status: str, *, action: Any = None, reason: str | None = None,
                     intent_text: str = "") -> dict[str, str]:
    status = status if status in ("ready", "refused", "failed", "cancelled") else "failed"
    if status == "ready":
        text = f"收到，{_action_display_label(action, intent_text)}动作已准备好。"
    elif status == "refused":
        text = "这次动作请求未通过校验。"
        if reason:
            text += f"{str(reason).strip()[:120]}"
    elif status == "cancelled":
        text = "动作安排已取消。"
    else:
        text = "动作方案生成失败，请稍后重试。"
    return {"status": status, "text": text}


def _action_memory_metadata(action: Any, intent_text: str = "") -> tuple[str, str]:
    """Build narrow, motion-specific metadata without storing mixed chat text."""
    if not isinstance(action, Mapping):
        return "动作记忆", ""
    intent = parse_action_intent(intent_text) if intent_text else None
    phrase_by_kind = {
        ("move", "forward"): ("前进", "向前走", "往前走"),
        ("move", "backward"): ("后退", "向后走", "往后走", "往回走"),
        ("turn", "left"): ("左转", "左拐", "向左边拐", "往左边拐"),
        ("turn", "right"): ("右转", "右拐", "向右边拐", "往右边拐"),
        ("head_up", None): ("抬头", "抬起头"),
        ("head_down", None): ("低头", "低下头"),
        ("nod", None): ("点头",),
        ("shake_head", None): ("摇头",),
        ("wave", None): ("挥手", "招手"),
        ("look", "left"): ("看向左边", "朝左边看"),
        ("look", "right"): ("看向右边", "朝右边看"),
        ("raise_arm", "left_arm"): ("抬左臂", "举左手"),
        ("raise_arm", "right_arm"): ("抬右臂", "举右手"),
        ("raise_arm", "both_arms"): ("抬双臂", "举双手"),
    }
    aliases: list[str] = []
    action_labels: list[str] = []
    modifiers: list[str] = []
    if intent is not None:
        for clause in intent.clauses:
            variants = (phrase_by_kind.get((clause.kind, clause.direction))
                        or phrase_by_kind.get((clause.kind, clause.body_part))
                        or phrase_by_kind.get((clause.kind, None), ()))
            if variants:
                action_labels.append(variants[0])
                aliases.extend(variants)
            if clause.speed == "slow":
                modifiers.extend(("慢速", "慢慢"))
            elif clause.speed == "fast":
                modifiers.extend(("快速", "快点"))
            if clause.duration_ms:
                modifiers.append(f"{clause.duration_ms}毫秒")
    if not action_labels and intent_text:
        for label, variants in _ACTION_TEXT_ALIASES:
            if any(variant in intent_text for variant in variants):
                action_labels.append(label)
                aliases.extend(variants)
    label = "然后".join(dict.fromkeys(action_labels))
    if not label:
        label = _action_display_label(action)
    actual_duration = action.get("duration_ms")
    if isinstance(actual_duration, int) and not isinstance(actual_duration, bool) and actual_duration > 0:
        modifiers.append(f"{actual_duration}毫秒")
    if action.get("loop") is True:
        modifiers.append("循环动作")
    elif action.get("loop") is False:
        modifiers.append("单次动作")
    title = label
    if modifiers:
        title += "（" + "、".join(dict.fromkeys(modifiers)) + "）"
    keywords = ",".join(dict.fromkeys((label, *aliases, *modifiers)))
    return title[:40], keywords[:500]


def _action_plan_reply(*, status: str, clarification: str | None = None,
                       action: dict | None = None, expression: dict | None = None,
                       pending: bool = False, cancelled: bool = False,
                       reason: str | None = None, intent_text: str = "") -> str:
    """Turn internal planner state into brief user-facing Chinese."""
    if cancelled:
        return "这个动作请求已取消。"
    if action is not None:
        return _action_feedback("ready", action=action, intent_text=intent_text)["text"]
    if expression is not None:
        return "我用表情回应你。"
    if pending:
        return "我收到动作请求，正在安排。"
    if clarification:
        return clarification
    if status == "unsupported":
        return "目前不支持这个动作。"
    if status == "ambiguous":
        return "你希望我具体做什么动作？"
    if reason and any(token in reason for token in ("参数", "时长", "角度", "距离", "重复次数")):
        return "这个动作的参数暂时无法安全安排，请补充明确的时长或动作范围。"
    return "我没能生成安全的动作方案，请补充具体动作或执行顺序。"


def _intent_has_unresolved_clause(text: Any) -> bool:
    """Whether the finite parser explicitly rejected part/parameters of input.

    A generic Agent-planning request (for example a single spin command) may
    still use an authorized Agent candidate. An identified unknown clause,
    unsupported grouping, or unsupported numeric parameter blocks prefix-only
    candidates in both sync and background paths.
    """
    raw_text = str(text or "")
    intent = parse_action_intent(raw_text)
    reason = intent.rejection_reason or ""
    if intent.status != "planning" or not reason or reason == "explicit action needs Agent planning":
        return False
    # The parser also reports an incomplete parse when an unrelated fact phrase
    # shares the turn. Preserve the independently covered action in that case;
    # only block reasons that indicate an explicit compound/group or bad numeric
    # action parameter.
    parameter_rejection = any(token in reason for token in ("时长", "角度", "距离", "重复次数", "参数暂不支持"))
    compound_markers = ("然后", "接着", "之后", "再", "同时", "一边", "并且", "和")
    unresolved_compound = any(token in raw_text for token in compound_markers)
    return parameter_rejection or unresolved_compound


def _is_expression_only_intent(intent: Any) -> bool:
    clauses = tuple(getattr(intent, "clauses", ()) or ())
    return bool(
        getattr(intent, "expression", None)
        and not getattr(intent, "stop", False)
        and all(getattr(clause, "kind", None) == "expression_happy" for clause in clauses)
    )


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
        web_search_reply: Any = None,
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
        self._web_search_reply = web_search_reply
        # 0043：人格进化用的普通 LLM（thinking 关闭）；None 时按 llm 配置自建
        self._persona_llm = persona_llm
        self._profile_llm = None
        self._last_idle_ts: str | None = None
        self._processed = 0
        # 0040 兼容旧同步 API：后台 agent 待补发动作队列（线程安全；取走即清空）。
        # AppRuntime/新调试控制台使用 turn_id 关联的 SSE action.ready/action.complete。
        self._pending_actions: deque = deque()
        self._pending_lock = threading.Lock()
        self._bg_threads: list[threading.Thread] = []
        self.runtime = None
        # Begin the optional city lookup without delaying application startup.
        get_local_context(self._raw_config).snapshot()
        self._fact_index = None
        self._keyword_index = None
        if self._config["memory"].get("fact_index_enabled") and FactIndexRuntime is not None:
            memory_cfg = self._config["memory"]
            path = memory_cfg.get("fact_index_path")
            if not path:
                source_path = str(getattr(store, "db_path", ":memory:"))
                if source_path == ":memory:":
                    path = ":memory:"
                else:
                    identity = getattr(store, "conversation_source_identity", None)
                    canonical = identity() if callable(identity) else source_path
                    path = str(canonical) + ".facts.db"
            self._fact_index = FactIndexRuntime(
                store, str(path),
                query_timeout_ms=memory_cfg["fact_index_query_timeout_ms"],
                queue_size=memory_cfg["fact_index_queue_size"],
            )
        if self._config["memory"].get("keyword_index_enabled"):
            memory_cfg = self._config["memory"]
            path = memory_cfg.get("keyword_index_path")
            if not path:
                source_path = str(getattr(store, "db_path", ":memory:"))
                if source_path == ":memory:":
                    path = ":memory:"
                else:
                    identity = getattr(store, "conversation_source_identity", None)
                    canonical = identity() if callable(identity) else source_path
                    path = str(canonical) + ".keywords.db"
            source_path = getattr(store, "db_path", None)
            source_identity = getattr(store, "conversation_source_identity", None)
            try:
                source_identity = source_identity() if callable(source_identity) else source_path
            except Exception:
                source_identity = source_path
            protected_paths: list[Any] = [source_path, source_identity,
                                          memory_cfg.get("fact_index_path")]
            configured_fact_path = memory_cfg.get("fact_index_path")
            if not configured_fact_path and _canonical_storage_path(source_path) is not None:
                canonical_source = _canonical_storage_path(source_identity) or _canonical_storage_path(source_path)
                if canonical_source:
                    protected_paths.append(canonical_source + ".facts.db")
            actual_fact_path = getattr(self._fact_index, "path", None)
            if actual_fact_path is not None:
                protected_paths.append(actual_fact_path)
            colliding_path = next((candidate for candidate in protected_paths
                                   if _same_storage_file(path, candidate)), None)
            if colliding_path is not None:
                # Do this before runtime construction: constructors probe/create
                # SQLite schemas and must never touch the source/fact DB file.
                log.warning("keyword index path overlaps a protected database; worker not started")
            elif KeywordIndexRuntime is not None:
                try:
                    keyword_kwargs = {
                        "query_timeout_ms": memory_cfg["keyword_index_query_timeout_ms"],
                        "queue_size": memory_cfg["keyword_index_queue_size"],
                        "max_entities": memory_cfg["keyword_index_max_entities"],
                        "max_sources": memory_cfg["keyword_index_max_sources"],
                    }
                    try:
                        runtime_params = inspect.signature(KeywordIndexRuntime).parameters
                        if "profile_enabled" in runtime_params:
                            keyword_kwargs["profile_enabled"] = bool(
                                self._config.get("person_profile", {}).get("enabled") is True)
                        if "profile_every_retrievals" in runtime_params:
                            keyword_kwargs["profile_every_retrievals"] = self._config.get(
                                "person_profile", {}).get("every_retrievals", 10)
                    except (TypeError, ValueError):
                        pass
                    self._keyword_index = KeywordIndexRuntime(
                        store, str(path), **keyword_kwargs,
                    )
                except Exception as exc:  # optional recall must not block startup
                    log.warning("keyword index unavailable: %s", type(exc).__name__)
                    self._keyword_index = None

    def close_fact_index(self, timeout: float = 5.0) -> None:
        """Close retrieval workers after callers have drained pipeline work."""
        keyword_index = self._keyword_index
        if keyword_index is not None:
            keyword_index.close(timeout)
            self._keyword_index = None
        index = self._fact_index
        if index is not None:
            index.close(timeout)
            self._fact_index = None

    def close(self, timeout: float = 5.0) -> None:
        self.close_fact_index(timeout)

    # --- lazy real dependencies (only built when a branch needs them) -------

    def process_stop_result(self, text: str) -> ProcessResult:
        """Record a local stop command without routing or contacting an LLM."""
        started = time.perf_counter()
        value = "" if text is None else str(text)
        self._append_turn("user", value or "（空输入）")
        self._append_turn("assistant", "已停止", outcome="stop_request")
        ended = time.perf_counter()
        return ProcessResult(input_text=value, hit=False, route_path=None, memory_id=None,
            reply_text="已停止", action=None, route_reason="stop_request",
            package=self.package_for_device(text="已停止", ts=self._clock()),
            latency_ms=round((ended - started) * 1000),
            metrics={"total_ms": round((time.perf_counter() - started) * 1000, 2),
                     "keyword_index": {"state": "skipped", "entity_hit": False,
                                       "query_ms": 0.0, "resolved_count": 0,
                                       "ambiguous_count": 0, "candidate_count": 0,
                                       "included_sources": 0, "context_chars": 0,
                                       "omitted_sources": 0, "omission_reason": None,
                                       "source_watermark": None, "index_watermark": None,
                                       "degraded_reason": None}})

    def clear_pending_actions(self) -> None:
        with self._pending_lock:
            self._pending_actions.clear()

    def _ensure_laya(self) -> Any:
        if self._laya is None:
            laya_cfg = self._config["laya"]
            self._laya = LayaClient(
                base_url=str(laya_cfg.get("base_url") or DEFAULT_LAYA_BASE_URL),
                timeout=float(laya_cfg.get("timeout") or DEFAULT_LAYA_TIMEOUT),
                **laya_client_flag_kwargs(laya_cfg),
            )
        return self._laya

    def _ensure_reply(self) -> Any:
        if self._reply is None:
            self._reply = ReplyGenerator(config=self._raw_config)
        return self._reply

    def _ensure_web_search_reply(self) -> Any:
        if self._web_search_reply is None:
            self._web_search_reply = NativeSearchReply(self._raw_config)
        return self._web_search_reply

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

    def _ensure_profile_llm(self) -> Any:
        """A separate, constrained source selector; it never writes profile prose."""
        if self._profile_llm is None:
            llm_cfg = self._config.get("llm") or {}
            try:
                configured_timeout = float(llm_cfg.get("timeout") or 20.0)
            except (TypeError, ValueError):
                configured_timeout = 20.0
            self._profile_llm = CloudLLM(
                base_url=str(llm_cfg.get("base_url") or ""),
                api_key=str(llm_cfg.get("api_key") or ""),
                model=str(llm_cfg.get("model") or ""),
                temperature=0.0,
                max_tokens=128,
                system_prompt=person_profile.SYSTEM_PROMPT,
                thinking="disabled",
                timeout=max(1.0, min(20.0, configured_timeout)),
            )
        return self._profile_llm

    # --- main entry -----------------------------------------------------------

    def process(self, text: str, *, history: list[dict] | None = None, force_agent: bool = False,
                turn_id: str | None = None, emit: Callable | None = None,
                cancel_event: threading.Event | None = None) -> ProcessResult:
        """Never raises: every failure degrades into a ProcessResult."""
        started = self._clock()
        perf_started = time.perf_counter()
        stage_marks: dict[str, float] = {}
        first_delta_at: float | None = None
        reply_started_at: float | None = None
        reply_elapsed_ms: float | None = None
        reply_metrics: dict[str, Any] = {}
        web_search_metrics: dict[str, Any] | None = None
        agent_context_metrics: dict[str, int | bool] | None = None
        recent_history_for_turn: list[dict] | None = None
        model_memory_context: dict[str, Any] | None = None
        historical_relation_answer: str | None = None
        fused_retrieval_metrics: dict[str, Any] = {}
        visible_retrieval_context: dict[str, Any] | None = None
        visible_context_diagnostics: dict[str, Any] | None = None
        speech_mode = "speech"
        subject_mismatch_suppressed = False
        inline_remember_source = memory_context.inline_remember_payload(text)
        supplemental_primary_memory: dict[str, Any] | None = None
        def delta(value: str) -> None:
            nonlocal first_delta_at
            if first_delta_at is None:
                first_delta_at = time.perf_counter()
            if emit:
                emit("reply.delta", {"text": value})
        def reply_call(*args, **kwargs):
            nonlocal reply_started_at, reply_elapsed_ms, reply_metrics, visible_retrieval_context, visible_context_diagnostics
            if supplemental_primary_memory is not None and inline_remember_source is None:
                primary = kwargs.get("memory")
                if primary is None:
                    kwargs["memory"] = supplemental_primary_memory
                elif isinstance(primary, Mapping):
                    combined = dict(primary)
                    sources = list(primary.get("sources")) if isinstance(primary.get("sources"), list) else []
                    known_sources = {
                        (source.get("turn_id", source.get("source_turn_id")), str(source.get("text") or ""))
                        for source in sources if isinstance(source, Mapping)
                    }
                    for source in supplemental_primary_memory.get("sources", []):
                        if not isinstance(source, Mapping):
                            continue
                        key = (source.get("turn_id", source.get("source_turn_id")),
                               str(source.get("text") or ""))
                        if key not in known_sources:
                            sources.append(dict(source))
                            known_sources.add(key)
                    combined["sources"] = sources
                    kwargs["memory"] = combined
            reply_memory_context = retrieval_fusion.without_primary_evidence(model_memory_context)
            # None means use the bounded conversation history; an explicit []
            # remains an intentional request to send no history.
            if kwargs.get("history") is None:
                kwargs["history"] = recent_history_for_turn
            has_fused_evidence = bool(
                isinstance(model_memory_context, Mapping)
                and isinstance(model_memory_context.get("fused_evidence"), list)
                and model_memory_context.get("fused_evidence"))
            if subject_mismatch_suppressed and not has_fused_evidence:
                # Keep history for index/entity resolution above; only remove it
                # from generation when a stale person-memory candidate was
                # vetoed and no verified retrieval evidence remains.
                kwargs["history"] = []
                kwargs["context_summary"] = ""
                cached_memory = kwargs.get("memory")
                original_sources = (cached_memory.get("sources")
                                    if isinstance(cached_memory, Mapping) else None)
                has_original_source = any(
                    isinstance(source, Mapping)
                    and (source.get("turn_id") is not None or source.get("source_turn_id") is not None)
                    and bool(str(source.get("text") or "").strip())
                    for source in (original_sources if isinstance(original_sources, list) else [])
                )
                if cached_memory is not None and not has_original_source:
                    kwargs["memory"] = None
            reply_started_at = time.perf_counter()
            fn = self._ensure_reply().generate_with_fallback
            try:
                sig = inspect.signature(fn)
                params = sig.parameters
                variadic = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
                if (inline_remember_source is None and keyword_prompt_context is not None
                        and ("entity_context" in params or variadic)):
                    selected_context = None if action_request else (reply_memory_context or keyword_prompt_context)
                    if selected_context is not None:
                        selected_context, _bounded_diag = memory_context.bounded_entity_snapshot(
                            selected_context, keyword_cfg["keyword_context_max_chars"],
                            primary_sources=(kwargs.get("memory", {}).get("sources")
                                             if isinstance(kwargs.get("memory"), Mapping) else None))
                        kwargs["entity_context"] = selected_context
                        visible_retrieval_context = selected_context
                        visible_context_diagnostics = _bounded_diag
                if "speech_mode" in params or variadic:
                    kwargs["speech_mode"] = speech_mode
                # Only pass this newer optional argument when it is explicit
                # in the callable signature. A variadic wrapper may forward
                # unknown kwargs to an older reply fake/client and break its
                # established contract.
                if "local_context" in params:
                    search_state = "已启用" if web_search_enabled(self._raw_config) else "未启用"
                    kwargs["local_context"] = (
                        local_context_text +
                        f"\n【网页搜索能力】功能{search_state}；本轮没有执行网页搜索。" \
                        "不要声称刚刚查证了实时信息；稳定知识可照常回答，遇到需要最新数据时说明未核实。"
                    )
                if (not action_request and
                    ("on_delta" in params or variadic)):
                    kwargs["on_delta"] = delta
            except (TypeError, ValueError):
                pass
            try:
                return fn(*args, **kwargs)
            finally:
                reply_elapsed_ms = (time.perf_counter() - reply_started_at) * 1000
                reply_metrics = dict(getattr(self._reply, "last_metrics", {}) or {})
        agent_timeout = max(1, min(120, _cfg_int(self._config["agent"], "task_timeout_sec", 120)))
        agent_deadline = time.monotonic() + agent_timeout
        def call_agent(user_text: str, *, agent_history: list[dict] | None = None):
            nonlocal agent_context_metrics, visible_retrieval_context, visible_context_diagnostics
            fn = self._ensure_agent().handle_miss
            kwargs: dict[str, Any] = {"history": agent_history}
            try:
                params = inspect.signature(fn).parameters
                variadic = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
                selected_context = (None if action_request else
                                    (model_memory_context or keyword_prompt_context))
                if selected_context is not None and ("context" in params or variadic):
                    selected_context, _bounded_diag = memory_context.bounded_entity_snapshot(
                        selected_context, keyword_cfg["keyword_context_max_chars"])
                    entity_text, _ = memory_context.build_entity_context(selected_context,
                        keyword_cfg["keyword_context_max_chars"])
                    visible_retrieval_context = selected_context
                    visible_context_diagnostics = _bounded_diag
                    kwargs["context"] = {"entity_context": selected_context,
                                         "entity_context_text": entity_text,
                                         "speech_mode": speech_mode,
                                         "local_context_text": local_context_text +
                                         "\n【网页搜索能力】本轮没有执行网页搜索，不要声称刚查证实时信息；最新数据应说明未核实。"}
                elif "context" in params or variadic:
                    kwargs["context"] = {"speech_mode": speech_mode,
                                         "local_context_text": local_context_text +
                                         "\n【网页搜索能力】本轮没有执行网页搜索，不要声称刚查证实时信息；最新数据应说明未核实。"}
                if "cancel_event" in params or variadic:
                    kwargs["cancel_event"] = cancel_event
                if "deadline" in params or variadic:
                    kwargs["deadline"] = agent_deadline
            except (TypeError, ValueError):
                pass
            runtime = getattr(self, "runtime", None)
            if runtime is not None:
                accepted, result = runtime.call_background(fn, user_text, timeout=agent_timeout + 5, **kwargs)
                if not accepted:
                    if cancel_event is not None and cancel_event.is_set():
                        raise InterruptedError("turn cancelled")
                    return {"reply_text": "我现在有点忙，等一下再试试。", "action": None}
            else:
                result = fn(user_text, **kwargs)
            safe_metrics = _safe_agent_context_metrics(result)
            if safe_metrics is not None:
                agent_context_metrics = safe_metrics
            return result

        def prepare_reply_first_agent() -> None:
            """Return a truthful reply now and leave eligible work to Agent."""
            nonlocal history_for_agent, reply_text, fallback_used, action_pending, used_agent, action_plan_source
            history_for_agent = history if history is not None else self._recent_history(user_turn_id)
            if action_request:
                reply_text = _action_plan_reply(status="planning", pending=True)
                fallback_used = False
            else:
                reply_text, fallback_used = reply_call(
                    text, memory=None, history=history_for_agent,
                    context_summary=context_summary, persona=persona_text,
                )
            action_pending = True
            used_agent = False
            action_plan_source = "agent"
        text = "" if text is None else str(text)
        local_context_provider = get_local_context(self._raw_config)
        local_context_snapshot = local_context_provider.snapshot()
        local_context_text = local_context_provider.render(local_context_snapshot)
        local_clock_kind = local_time_query_kind(text)
        try:
            from conversation_capabilities import (
                answer_device_speech_capability_question,
                answer_hardware_capability_question,
            )
            hardware_capability_answer = answer_hardware_capability_question(text)
            if hardware_capability_answer is None:
                hardware_capability_answer = answer_device_speech_capability_question(text)
        except ImportError:
            hardware_capability_answer = None
        force_agent = bool(force_agent)
        expressive_mode = bool(self._config["pipeline"].get("expressive_actions_enabled", False))
        action_intent = parse_action_intent(text, expressive_actions_enabled=expressive_mode)
        action_plan = build_action_plan(action_intent, expressive_actions_enabled=expressive_mode,
                                        allow_partial=expressive_mode)
        action_plan_source = action_plan.source
        templates_enabled = bool(self._config["pipeline"].get("action_templates_enabled", True))
        # Ambiguous and unsupported explicit commands must stay behind the
        # checked action-reply path even when templates are disabled.  Template
        # enablement only controls Agent planning for otherwise valid intents.
        action_request = (not action_intent.stop and (
            action_intent.status in ("ambiguous", "unsupported") or
            (templates_enabled and action_intent.status == "planning")
        ))
        guarded_uncalibrated_intent = (not action_intent.stop and
                                       action_intent.status in ("ambiguous", "unsupported"))
        announce = looks_like_remember_request(text)
        pure_action_plan = bool(
            templates_enabled and action_plan.status == "ready"
            and (action_plan.action is not None or action_plan.expression)
            and not force_agent
            and (announce or not any(marker in text for marker in FACT_MARKERS))
        )
        local_clock_turn = bool(
            local_clock_kind is not None and not announce
            and not action_request and not pure_action_plan
        )
        search_turn = (
            should_route_to_search_reply(
                text, enabled=web_search_enabled(self._raw_config),
                force_agent=force_agent,
            )
            and not action_request and not pure_action_plan
        )
        explicit_search_disabled = (
            is_explicit_search_request(text)
            and not web_search_enabled(self._raw_config)
            and not force_agent
            and isinstance(self._raw_config.get("web_search"), Mapping)
            and "enabled" in self._raw_config.get("web_search", {})
            and not action_request and not pure_action_plan and not announce
        )
        search_setting_explicit = (
            isinstance(self._raw_config.get("web_search"), Mapping)
            and "enabled" in self._raw_config.get("web_search", {})
        )
        offline_volatile = (
            should_block_offline_volatile(text, enabled=web_search_enabled(self._raw_config))
            and not force_agent
            and (search_setting_explicit or search_opted_out(text))
            and not action_request and not pure_action_plan and not announce
        )
        user_turn_id = self._append_turn("user", text or "（空输入）")
        if history is None:
            recent_history_for_turn = ([] if local_clock_turn else
                                       self._recent_history(user_turn_id))
        recent_history_priority = bool(
            history is None and not force_agent and not announce and not action_request
            and _asks_about_recent_dialogue(text)
            and any(item.get("role") == "user" for item in (recent_history_for_turn or []))
        )
        try:
            from conversation_capabilities import detect_singing_request
            if (hardware_capability_answer is None and
                    detect_singing_request(text, history=recent_history_for_turn)):
                speech_mode = "singing"
        except (ImportError, TypeError):
            pass
        keyword_cfg = self._config["memory"]
        profile_cfg = self._config.get("person_profile") or {}
        profile_enabled = bool(keyword_cfg.get("keyword_index_enabled") and
                               profile_cfg.get("enabled") is True and self._keyword_index is not None)
        keyword_context: dict[str, Any] | None = None
        keyword_prompt_context: dict[str, Any] | None = None
        keyword_index_metrics: dict[str, Any] = {
            "state": "disabled" if not keyword_cfg.get("keyword_index_enabled") else "error",
            "entity_hit": False, "query_ms": 0.0, "resolved_count": 0,
            "ambiguous_count": 0, "candidate_count": 0, "included_sources": 0,
            "included_relationships": 0, "omitted_relationships": 0,
            "context_chars": 0, "omitted_sources": 0, "source_watermark": None,
            "index_watermark": None, "degraded_reason": None, "omission_reason": None,
        }
        skip_keyword_recall = bool(
            local_clock_turn or hardware_capability_answer is not None or action_intent.stop or pure_action_plan or
            (action_request and action_intent.status in ("ambiguous", "unsupported"))
        )
        if skip_keyword_recall:
            keyword_index_metrics["state"] = "skipped"
        elif self._keyword_index is not None:
            lookup_started = time.perf_counter()
            try:
                recall_fn = self._keyword_index.recall
                recall_kwargs = {
                    "exclude_turn_id": user_turn_id,
                    "history": history if history is not None else recent_history_for_turn,
                    "cancel_event": cancel_event,
                }
                keyword_context, keyword_diagnostics = recall_fn(text, **recall_kwargs)
                if not profile_enabled and isinstance(keyword_context, Mapping):
                    keyword_context = dict(keyword_context)
                    keyword_context["entities"] = [
                        {key: value for key, value in item.items() if key != "profile"}
                        if isinstance(item, Mapping) else item
                        for item in keyword_context.get("entities", [])
                    ]
                core_omitted_sources = 0
                core_omission_reason = None
                if isinstance(keyword_diagnostics, Mapping):
                    keyword_index_metrics.update({
                        key: keyword_diagnostics.get(key, keyword_index_metrics.get(key))
                        for key in keyword_index_metrics
                    })
                    core_omitted_sources = keyword_index_metrics.get("omitted_sources", 0)
                    core_omission_reason = keyword_index_metrics.get("omission_reason")
                    if type(core_omitted_sources) is not int or core_omitted_sources < 0:
                        core_omitted_sources = 0
                    if core_omitted_sources and core_omission_reason not in ("source_limit", "context_budget"):
                        core_omission_reason = "source_limit"
                    valid_states = {"disabled", "skipped", "starting", "ready", "miss", "ambiguous",
                                    "busy", "timeout", "cancelled", "error", "closed", "stale"}
                    if keyword_index_metrics["state"] not in valid_states:
                        keyword_index_metrics["state"] = "error"
                    for key in ("resolved_count", "ambiguous_count", "candidate_count",
                                "included_sources", "included_relationships", "omitted_relationships",
                                "context_chars", "omitted_sources"):
                        value = keyword_index_metrics.get(key)
                        keyword_index_metrics[key] = value if type(value) is int and value >= 0 else 0
                    for key in ("index_watermark", "source_watermark"):
                        value = keyword_index_metrics.get(key)
                        keyword_index_metrics[key] = value if type(value) is int and value >= 0 else None
                    reason = keyword_index_metrics.get("degraded_reason")
                    safe_reasons = {"cancelled", "busy", "timeout", "error", "closed", "stale",
                                    "source_mismatch", "queue_full", "corrupt", "sync_incomplete"}
                    keyword_index_metrics["degraded_reason"] = (
                        reason if isinstance(reason, str) and reason in safe_reasons else
                        ("degraded" if reason else None))
                    if keyword_index_metrics.get("omission_reason") not in (None, "context_budget", "source_limit"):
                        keyword_index_metrics["omission_reason"] = "context_budget"
                if cancel_event is not None and cancel_event.is_set():
                    keyword_context = None
                    keyword_index_metrics.update({"state": "cancelled", "entity_hit": False,
                                                  "degraded_reason": "cancelled"})
                elif keyword_context is not None:
                    keyword_prompt_context, rendered_metrics = memory_context.bounded_entity_snapshot(
                        keyword_context, keyword_cfg["keyword_context_max_chars"])
                    render_omitted_sources = rendered_metrics.get("omitted_sources", 0)
                    render_omitted_sources = (render_omitted_sources if type(render_omitted_sources) is int
                                              and render_omitted_sources >= 0 else 0)
                    keyword_index_metrics.update(rendered_metrics)
                    keyword_index_metrics["omitted_sources"] = core_omitted_sources + render_omitted_sources
                    keyword_index_metrics["omission_reason"] = (
                        "context_budget" if (render_omitted_sources or rendered_metrics.get("omitted_relationships"))
                        else core_omission_reason)
                    entities = keyword_context.get("entities") if isinstance(keyword_context, Mapping) else []
                    entities = entities if isinstance(entities, list) else []
                    prompt_entities = (keyword_prompt_context.get("entities")
                                       if isinstance(keyword_prompt_context, Mapping) else [])
                    prompt_entities = prompt_entities if isinstance(prompt_entities, list) else []
                    keyword_index_metrics["entity_hit"] = any(
                        isinstance(item, Mapping) and item.get("status") == "resolved" and
                        bool(item.get("sources")) for item in prompt_entities)
                    keyword_index_metrics["resolved_count"] = sum(
                        1 for item in entities if isinstance(item, Mapping) and item.get("status") == "resolved")
                    keyword_index_metrics["ambiguous_count"] = sum(
                        1 for item in entities if isinstance(item, Mapping) and item.get("status") == "ambiguous")
            except Exception as exc:  # index failures degrade to the old pipeline
                keyword_context = None
                keyword_index_metrics.update({"state": "error", "entity_hit": False,
                                              "degraded_reason": type(exc).__name__})
                log.warning("keyword index recall failed: %s", type(exc).__name__)
            finally:
                keyword_index_metrics["query_ms"] = round((time.perf_counter() - lookup_started) * 1000, 2)
        elif keyword_cfg.get("keyword_index_enabled"):
            keyword_index_metrics["degraded_reason"] = "runtime_unavailable"
        if keyword_context is not None and keyword_prompt_context is None:
            keyword_index_metrics["entity_hit"] = False
        # Public search must not bypass an already-resolved or ambiguous user
        # entity. Keep the ordinary memory route so private facts and source
        # evidence stay local; even an explicit search request cannot force a
        # known person's profile into the Search API query.
        keyword_entities = (keyword_context.get("entities", [])
                           if isinstance(keyword_context, Mapping) else [])
        has_private_entity_context = bool(
            keyword_index_metrics.get("entity_hit")
            or keyword_index_metrics.get("resolved_count")
            or keyword_index_metrics.get("ambiguous_count")
            or any(isinstance(entity, Mapping)
                   and entity.get("status") in ("resolved", "ambiguous")
                   and bool(entity.get("sources")) for entity in keyword_entities)
        )
        if has_private_entity_context:
            search_turn = False
            explicit_search_disabled = False
            offline_volatile = False
        identity_clarification = memory_context.ambiguous_person_clarification(text, keyword_context)
        relationship_retracted = memory_context.retracted_person_relationship(text, keyword_context)
        remembered_request_memory: dict[str, Any] | None = None
        if history is None and _asks_what_user_asked_to_remember(text):
            try:
                source_turns = self._store.recent_user_turns(
                    limit=100, exclude_turn_id=user_turn_id,
                )
                source_turn = next(
                    (turn for turn in reversed(source_turns)
                     if _explicit_remember_source(turn.get("text"))),
                    None,
                )
                if source_turn is not None:
                    remembered_request_memory = {
                        "id": None,
                        "title": "近期明确记忆请求",
                        "sources": [{
                            "topic": "explicit_remember_request",
                            "text": str(source_turn.get("text") or ""),
                        }],
                    }
            except Exception:
                remembered_request_memory = None
        fact_memory: dict[str, Any] | None = None
        fact_index_status: dict[str, Any] = {"state": "disabled", "ready": False, "fallback": True}
        fact_index_ms = 0.0
        fact_query_status: str | None = None
        fact_evidence_state = "unknown"
        retracted_topics: list[str] = []
        fact_retracted = False
        is_fact_query = True
        if not local_clock_turn and callable(can_recall_user_facts):
            try:
                is_fact_query = bool(can_recall_user_facts(text))
            except Exception:
                is_fact_query = False
        if (not local_clock_turn and hardware_capability_answer is None and not force_agent and not announce and not pure_action_plan and not recent_history_priority
                and is_fact_query and callable(recall_user_facts)):
            if cancel_event is None or not cancel_event.is_set():
                index = self._fact_index
                if index is not None:
                    lookup_started = time.perf_counter()
                    try:
                        fact_memory, metadata = index.recall(
                            text, exclude_turn_id=user_turn_id, cancel_event=cancel_event)
                        fact_index_status = dict(metadata) if isinstance(metadata, Mapping) else {"state": "unknown"}
                        fact_query_status = fact_index_status.get("status")
                        if fact_query_status == "ready":
                            fact_evidence_state = str(fact_index_status.get("evidence_state", "unknown"))
                            retracted_topics = list(fact_index_status.get("retracted_topics") or [])
                        if cancel_event is not None and cancel_event.is_set():
                            # A cancelled worker result must not enter the reply path.
                            fact_memory = None
                            fact_index_status["status"] = "cancelled"
                            fact_index_status["state"] = "cancelled"
                            fact_query_status = "cancelled"
                            fact_index_status["fallback"] = True
                        else:
                            fact_retracted = fact_evidence_state == "retracted"
                    except Exception as exc:  # index failures degrade to bounded legacy recall
                        fact_index_status = {"state": "error", "ready": False, "fallback": True,
                                             "error": type(exc).__name__}
                        fact_query_status = "error"
                        log.warning("fact index recall failed: %s", type(exc).__name__)
                    fact_index_ms = round((time.perf_counter() - lookup_started) * 1000, 2)
                if fact_memory is None and not fact_retracted and (cancel_event is None or not cancel_event.is_set()):
                    try:
                        diagnostics: dict[str, Any] = {}
                        fact_memory = recall_user_facts(
                            text, self._store, exclude_turn_id=user_turn_id, diagnostics=diagnostics)
                        fact_evidence_state = str(diagnostics.get("evidence_state", "unknown"))
                        retracted_topics = list(diagnostics.get("retracted_topics") or [])
                        if cancel_event is not None and cancel_event.is_set():
                            fact_memory = None
                        else:
                            fact_retracted = fact_evidence_state == "retracted"
                        if self._fact_index is not None:
                            fact_index_status["fallback"] = True
                    except Exception as exc:  # noqa: BLE001 - normal retrieval remains available
                        log.warning("conversation fact recall failed: %s: %s", type(exc).__name__, exc)
                if self._fact_index is not None:
                    # Keep this query's outcome separate from the worker's
                    # current lifecycle status. A query may time out while the
                    # worker is otherwise ready.
                    try:
                        query = dict(fact_index_status)
                        worker = self._fact_index.status()
                        worker_status = worker.get("status", "unknown")
                        fact_index_status.update({key: value for key, value in worker.items()
                                                  if key not in ("status", "state", "watermark",
                                                                 "source_watermark")})
                        fact_index_status["worker_status"] = worker_status
                        fact_index_status["status"] = fact_query_status or query.get("status", worker_status)
                        fact_index_status["state"] = query.get("state", fact_query_status or worker_status)
                        for key in ("watermark", "source_watermark"):
                            if key not in fact_index_status and key in worker:
                                fact_index_status[key] = worker[key]
                        fact_index_status["worker_ready"] = worker_status == "ready"
                        fact_index_status["ready"] = fact_index_status["state"] == "ready"
                        if fact_query_status is not None:
                            fact_index_status["status"] = fact_query_status
                        fact_index_status["fallback"] = bool(fact_index_status.get("fallback") or fact_memory is None)
                    except Exception:
                        pass
            else:
                fact_index_status = {"status": "cancelled", "state": "cancelled",
                                     "ready": False, "fallback": True}
                fact_query_status = "cancelled"
        if self._fact_index is not None and not is_fact_query:
            fact_index_status = {"status": "skipped", "state": "skipped",
                                 "fallback": False, "elapsed_ms": 0}
            try:
                worker = self._fact_index.status()
                fact_index_status["worker_status"] = worker.get("status", "unknown")
                fact_index_status["worker_ready"] = fact_index_status["worker_status"] == "ready"
                fact_index_status["ready"] = False
                for key in ("watermark", "source_watermark", "queue_size", "closed"):
                    if key in worker:
                        fact_index_status[key] = worker[key]
            except Exception:
                pass
        elif self._fact_index is not None and fact_index_status.get("state") == "disabled":
            # force_agent/announce/cancellation preserve their old no-recall
            # behavior while still reporting the worker's bounded status.
            try:
                worker = self._fact_index.status()
                fact_index_status["worker_status"] = worker.get("status", "unknown")
                fact_index_status["worker_ready"] = fact_index_status["worker_status"] == "ready"
                fact_index_status["status"] = fact_index_status["state"] = "skipped"
                fact_index_status["ready"] = False
                for key in ("watermark", "source_watermark", "queue_size", "closed"):
                    if key in worker:
                        fact_index_status[key] = worker[key]
                fact_index_status["fallback"] = True
            except Exception:
                pass
        fact_index_status["evidence_state"] = fact_evidence_state
        fact_index_status["retracted_topics"] = retracted_topics

        person_target_query = memory_context.explicitly_targets_person(text, keyword_context)
        effective_fact_retracted = fact_retracted and not person_target_query
        primary_memory_suppressed = False
        if not local_clock_turn and inline_remember_source is None and keyword_context is not None:
            try:
                recent_user_sources = self._store.recent_user_turns(
                    limit=100, exclude_turn_id=user_turn_id)
                supplemental_primary_memory = memory_context.mixed_group_source_memory(
                    text, recent_user_sources, keyword_context)
                if (supplemental_primary_memory is not None and
                        not memory_context.primary_memory_compatible(
                            text, supplemental_primary_memory, keyword_context)):
                    supplemental_primary_memory = None
            except Exception:
                supplemental_primary_memory = None
        if fact_memory is not None and not memory_context.primary_memory_compatible(
                text, fact_memory, keyword_context):
            fact_memory = None
            primary_memory_suppressed = True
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
        explicit_fact_saved = False
        history_for_agent: list[dict] | None = None
        # 0042a：更早对话的滚动摘要（空串 = 无摘要），本轮流一次读出，reply 分支共用
        context_summary = "" if local_clock_turn else self._ensure_context_summary()
        # 0043：人格文本同样本轮流一次读出（异常→空串），全部 reply 调用共用
        persona_text = "" if local_clock_turn else self._ensure_persona()

        # 0037：确定性匹配优先（第 1 层）；0039：未命中走三层召回的第 2/3 层
        #（Laya 初筛召回 → LLM 精排）。force_agent、开关关闭、need_agent 记忆时跳过。
        # 0051：**"记住…"是"告诉你一件新事"，不是"查询旧记忆"**，所以跳过召回层。
        # 实测坑：语义精排会把「记住我家狗狗叫豆豆」与「记住我的名字叫王小明」判成
        # 同一意图（都是"要求记住某事"），于是走了 HIT 分支 → 事实丢失、还答非所问。
        exact_match: dict[str, Any] | None = None
        if (
            not local_clock_turn
            and hardware_capability_answer is None
            and identity_clarification is None and not relationship_retracted
            and fact_memory is None
            and not effective_fact_retracted
            and not force_agent
            and not announce
            and not recent_history_priority
            and self._config["memory"].get("exact_match_enabled", True)
        ):
            exact_match = self._store.match_memory_exact(text)
        keyword_index_ready_miss = False
        if (keyword_cfg.get("keyword_index_enabled")
                and keyword_index_metrics.get("state") == "miss"
                and self._keyword_index is not None):
            try:
                status = self._keyword_index.status()
                healthy_states = {"ready", "miss", "ambiguous"}
                keyword_index_ready_miss = bool(
                    isinstance(status, Mapping)
                    and status.get("state") in healthy_states
                    and not status.get("closed")
                    and not status.get("degraded_reason")
                    and not keyword_index_metrics.get("degraded_reason")
                )
            except Exception:
                keyword_index_ready_miss = False
        if (exact_match is not None and memory_context.primary_candidate_subject_mismatch(
                text, exact_match.get("memory"), keyword_index_ready_miss=keyword_index_ready_miss)):
            exact_match = None
            subject_mismatch_suppressed = True
            primary_memory_suppressed = True
        exact_person_compatible = bool(
            exact_match is None or memory_context.primary_memory_compatible(
                text, exact_match["memory"], keyword_context))
        if exact_match is not None and not exact_person_compatible:
            primary_memory_suppressed = True
        exact_hit = (
            exact_match is not None
            and not (exact_match["memory"] or {}).get("need_agent")
            and candidate_ranking.memory_subject_compatible(text, exact_match["memory"])
            and exact_person_compatible
        )

        recall_memory: dict[str, Any] | None = None
        recall_reason = ""
        if fact_memory is not None:
            recall_memory = fact_memory
            recall_reason = "基于用户已保存资料"
        elif exact_hit:
            recall_memory = exact_match["memory"]
            recall_reason = "确定性匹配：{}={}".format(exact_match["source"], exact_match["matched"])
        elif (
            not local_clock_turn
            and hardware_capability_answer is None
            and identity_clarification is None and not relationship_retracted
            and not effective_fact_retracted
            and not force_agent
            and not announce  # 0051：宣告新事实时不走语义召回，交给 MISS → 记忆写入
            and not recent_history_priority
            and self._config["memory"].get("semantic_recall_enabled", True)
            and not self._skip_semantic_for_speed()
        ):
            recall_memory, recall_reason = self._semantic_recall(text)
            if (recall_memory is not None and keyword_index_ready_miss
                    and memory_context.primary_candidate_subject_mismatch(
                        text, recall_memory, keyword_index_ready_miss=True)):
                recall_memory = None
                recall_reason = ""
                subject_mismatch_suppressed = True
                primary_memory_suppressed = True

        recall_action_miss = False
        if recall_memory is not None and (
                not candidate_ranking.memory_subject_compatible(text, recall_memory) or
                not memory_context.primary_memory_compatible(text, recall_memory, keyword_context)):
            primary_memory_suppressed = True
            recall_memory = None
            recall_reason = ""
        covers_intent = getattr(action_policy, "action_covers_intent", None)
        if recall_memory is not None and callable(covers_intent):
            expression_only = bool(action_intent.expression and not action_intent.stop)
            recalled_plan = (adapt_recalled_action(
                action_intent, recall_memory.get("action"),
                expressive_actions_enabled=expressive_mode)
                             if action_request and not expression_only else None)
            if (not expression_only and not covers_intent(
                    text, recall_memory.get("action"),
                    expressive_actions_enabled=expressive_mode)) or (
                    recalled_plan is not None and recalled_plan.status != "ready"):
                # The recalled item cannot satisfy an affirmative compound/directional
                # request. Do not use its old answer as the user's reply; delegate the
                # full request to Agent as a MISS instead.
                recall_memory = None
                recall_action_miss = True
            elif action_request:
                action_plan_source = "recall"

        route = None
        if (not local_clock_turn and not search_turn and not explicit_search_disabled
                and hardware_capability_answer is None and identity_clarification is None and not relationship_retracted and not guarded_uncalibrated_intent
                and recall_memory is None and not effective_fact_retracted
                and not recent_history_priority
                and not recall_action_miss and not pure_action_plan
                and inline_remember_source is None):
            try:
                route = self._ensure_laya().route_text(text, self._store, config=self._config["laya"])
            except LayaError as exc:
                log.warning("laya unavailable, degrading: %s", exc)
        retrieval_ms = round((time.perf_counter() - perf_started) * 1000, 2)

        route_action_miss = False
        route_candidate_memory = route.memory if route is not None and isinstance(route.memory, dict) else {}
        route_primary_compatible = memory_context.primary_memory_compatible(
            text, route_candidate_memory, keyword_context)
        route_subject_anchor_mismatch = bool(
            route is not None and route.hit and keyword_index_ready_miss
            and memory_context.primary_candidate_subject_mismatch(
                text, route_candidate_memory, keyword_index_ready_miss=True))
        if route_subject_anchor_mismatch:
            subject_mismatch_suppressed = True
            primary_memory_suppressed = True
        route_subject_miss = bool(
            recall_memory is None and route is not None and route.hit
            and (route_subject_anchor_mismatch
                 or not candidate_ranking.memory_subject_compatible(text, route_candidate_memory)
                 or not route_primary_compatible)
        )
        try:
            if local_clock_turn:
                model_memory_context = None
                fused_retrieval_metrics = {"state": "skipped", "reason": "local_clock_question"}
            else:
                primary_evidence = recall_memory
                if (primary_evidence is None and route is not None and route.hit and
                        not route_subject_miss and isinstance(route.memory, Mapping)):
                    primary_evidence = route.memory
                if supplemental_primary_memory is not None:
                    combined_primary = dict(primary_evidence) if isinstance(primary_evidence, Mapping) else {}
                    primary_sources = (list(combined_primary.get("sources"))
                                       if isinstance(combined_primary.get("sources"), list) else [])
                    primary_sources.extend(supplemental_primary_memory.get("sources", []))
                    combined_primary["sources"] = primary_sources
                    primary_evidence = combined_primary
                model_memory_context, fused_retrieval_metrics = retrieval_fusion.build_context(
                    text, keyword_prompt_context, fact_memory, primary_evidence)
                if action_request:
                    model_memory_context = None
        except Exception as exc:  # optional fusion must degrade to existing retrieval
            model_memory_context = keyword_prompt_context
            fused_retrieval_metrics = {"state": "error", "error": type(exc).__name__}
        if (isinstance(model_memory_context, Mapping) and not action_request and not force_agent
                and not identity_clarification and not relationship_retracted
                and not guarded_uncalibrated_intent and not pure_action_plan
                and not action_intent.stop
                and (cancel_event is None or not cancel_event.is_set())):
            bounded_relation_context, _relation_budget = memory_context.bounded_entity_snapshot(
                model_memory_context, keyword_cfg["keyword_context_max_chars"])
            if bounded_relation_context is not None:
                historical_relation_answer = memory_context.historical_relationship_direct_answer(
                    text, bounded_relation_context)
        if recall_memory is None and route is not None and route.hit and not route_primary_compatible:
            primary_memory_suppressed = True
        if (recall_memory is None and route is not None and route.hit and
                not route_subject_miss and not (route.need_agent or force_agent) and callable(covers_intent)):
            candidate_memory = route.memory if isinstance(route.memory, dict) else {}
            routed_plan = (adapt_recalled_action(
                action_intent, candidate_memory.get("action"),
                expressive_actions_enabled=expressive_mode)
                           if action_request else None)
            if (not covers_intent(text, candidate_memory.get("action"),
                                  expressive_actions_enabled=expressive_mode) or
                    (routed_plan is not None and routed_plan.status != "ready")):
                route_action_miss = True

        if local_clock_turn:
            outcome = "miss"
            route_reason = "local_clock_answer"
            hit = False
            memory = None
            memory_id = None
            route_path = None
            action = None
            expression = None
            action_pending = False
            need_agent = False
            used_agent = False
            visible_retrieval_context = None
            visible_context_diagnostics = None
            reply_text = format_local_time_answer(local_context_snapshot, local_clock_kind)
        elif effective_fact_retracted:
            outcome = "miss"
            if cancel_event is not None and cancel_event.is_set():
                route_reason = "cancelled"
                reply_text = "已取消。"
            else:
                route_reason = "fact_evidence_retracted"
                reply_text = "这项信息后来被更正或否定了，我现在无法确认。"
        elif inline_remember_source is not None:
            # A colon-delimited payload is current user evidence, not a request
            # to replay or paraphrase an unrelated previous assistant answer.
            outcome = "miss"
            route_reason = "inline_remember_payload"
            reply_text, fallback_used = reply_call(
                text, memory=None, history=[], context_summary="",
                persona=persona_text,
            )
        elif hardware_capability_answer is not None:
            outcome = "miss"
            route_reason = "hardware_capability_question"
            reply_text = hardware_capability_answer
            speech_mode = "speech"
            hit = False
            memory = None
            memory_id = None
            route_path = None
            action = None
            expression = None
            action_pending = False
            need_agent = False
            used_agent = False
            visible_retrieval_context = None
            visible_context_diagnostics = None
        elif identity_clarification is not None:
            # Duplicate names are an identity question, never a candidate-ranking
            # prompt. Do not expose either candidate's facts or allow an action.
            outcome = "miss"
            route_reason = "person_identity_ambiguous"
            reply_text = identity_clarification
            hit = False
            memory = None
            memory_id = None
            route_path = None
            action = None
            expression = None
            action_pending = False
            need_agent = False
            used_agent = False
            visible_retrieval_context = None
            visible_context_diagnostics = None
        elif relationship_retracted:
            # A retracted edge is authoritative over old primary memories and
            # conversation history; do not ask a model to reinterpret stale quotes.
            outcome = "miss"
            route_reason = "person_relationship_retracted"
            reply_text = "这段关系后来被更正了，我不再用旧信息当答案；目前没有可确认的新关系。"
            hit = False
            memory = None
            memory_id = None
            route_path = None
            action = None
            expression = None
            action_pending = False
            need_agent = False
            used_agent = False
            visible_retrieval_context = None
            visible_context_diagnostics = None
        elif historical_relation_answer is not None:
            outcome = "miss"
            route_reason = "historical_relationship_evidence"
            reply_text = historical_relation_answer
            hit = False
            memory = None
            memory_id = None
            route_path = None
            action = None
            expression = None
            action_pending = False
            need_agent = False
            used_agent = False
            visible_retrieval_context = model_memory_context
            _, visible_context_diagnostics = memory_context.bounded_entity_snapshot(
                model_memory_context, keyword_cfg["keyword_context_max_chars"])
        elif search_turn:
            # A public question bypasses any old memory hit/reply text. Search is
            # part of the foreground reply and can only be selected once by the
            # configured DeepSeek model on this branch.
            outcome = "miss"
            route_reason = "web_search_reply"
            hit = False
            memory = None
            memory_id = None
            route_path = None
            action = None
            expression = None
            action_pending = False
            used_agent = False
            visible_retrieval_context = None
            visible_context_diagnostics = None
            history_arg = history if history is not None else recent_history_for_turn
            reply_started_at = time.perf_counter()
            try:
                timeout = float(self._config["web_search"]["timeout"])
                reply_text, web_search_metrics = self._ensure_web_search_reply().generate(
                    text, history=history_arg, local_context=local_context_text,
                    cancel_event=cancel_event,
                    deadline=time.monotonic() + max(1.0, min(30.0, timeout * 3.0)),
                )
            except Exception as exc:  # external failure never falls through to stale memory
                log.warning("native web reply failed (%s)", type(exc).__name__)
                reply_text = "我这次没能完成联网核实，暂时无法确认。"
                web_search_metrics = {"used": True, "searched": False,
                                      "search_status": "reply_failed", "sources": []}
            finally:
                reply_elapsed_ms = (time.perf_counter() - reply_started_at) * 1000
            status = str((web_search_metrics or {}).get("search_status") or "reply_failed")
            fallback_used = status not in ("success", "not_needed")
            reply_metrics = {"attempts": 1, "fallback": fallback_used}
        elif explicit_search_disabled:
            outcome = "miss"
            route_reason = "web_search_disabled"
            hit = False
            memory = None
            memory_id = None
            route_path = None
            action = None
            expression = None
            action_pending = False
            used_agent = False
            visible_retrieval_context = None
            visible_context_diagnostics = None
            reply_text = "联网搜索目前已关闭，所以我没有搜索，也无法核实这个公共信息。"
            fallback_used = True
            web_search_metrics = {"used": False, "searched": False,
                                  "search_status": "disabled", "sources": []}
        elif offline_volatile:
            outcome = "miss"
            route_reason = "web_search_unavailable"
            hit = False
            memory = None
            memory_id = None
            route_path = None
            action = None
            expression = None
            action_pending = False
            used_agent = False
            visible_retrieval_context = None
            visible_context_diagnostics = None
            if search_opted_out(text):
                reply_text = "按你的要求我没有联网；这类当前信息我无法核实。"
                web_status = "user_opted_out"
            else:
                reply_text = "联网搜索目前未启用，我没有搜索，无法核实这类当前信息。"
                web_status = "disabled"
            fallback_used = True
            web_search_metrics = {"used": False, "searched": False,
                                  "search_status": web_status, "sources": []}
        elif recent_history_priority:
            outcome = "miss"
            route_reason = "recent_history_recall"
            reply_text, fallback_used = reply_call(
                text, memory=remembered_request_memory, history=recent_history_for_turn,
                context_summary=context_summary, persona=persona_text,
            )
        elif action_intent.status == "ambiguous":
            outcome = "miss"
            route_reason = "action_intent_ambiguous"
            reply_text = _action_plan_reply(status="ambiguous", clarification=action_intent.clarification)
        elif action_intent.status == "unsupported":
            outcome = "miss"
            route_reason = "action_intent_unsupported"
            reply_text = _action_plan_reply(status="unsupported")
        elif recall_memory is not None:
            memory = recall_memory
            memory_id = memory.get("id")
            route_path = memory.get("index_path")
            hit = True
            outcome = "hit"
            used_agent = False
            route_reason = recall_reason
            if action_intent.expression and action_plan.action is None:
                action = None
                expression = expression_model.resolve_expression(action_intent.expression)
            else:
                action = memory.get("action")
                expression = memory.get("expression")
            if action_request:
                # A recalled action is a validated template source, not a prompt
                # for an unrelated free-form answer or stale stored wording.
                reply_text = ("我用表情回应你。" if action_plan.expression and action is None
                              else "好的，我把这个动作准备好了。")
            else:
                history_arg = history if history is not None else self._recent_history(user_turn_id)
                reply_text, fallback_used = reply_call(
                    text, memory=memory, history=history_arg, context_summary=context_summary,
                    persona=persona_text,
                )
            if memory_id is not None:
                try:
                    if cancel_event is None or not cancel_event.is_set():
                        self._store.touch_memory(memory_id)
                except Exception:
                    log.exception("failed to touch memory %s", memory_id)
        elif pure_action_plan:
            outcome = "miss"
            route_reason = "action_template_ready"
            action = action_plan.action
            expression = (expression_model.resolve_expression(action_plan.expression)
                          if action_plan.expression else None)
            reply_text = _action_plan_reply(
                status="ready", action=action_plan.action, intent_text=text,
                expression=expression if action_plan.expression and action_plan.action is None else None,
            )
            need_agent = False
            used_agent = False
        elif recall_action_miss or route_action_miss:
            outcome = "miss"
            need_agent = True
            if self._config["pipeline"].get("reply_first", False) and not force_agent:
                prepare_reply_first_agent()
                route_reason = "action_coverage_miss_reply_first"
            else:
                used_agent = True
                route_reason = "action_coverage_miss_agent"
                agent_result = call_agent(text, agent_history=history)
                reply_text, action, expression, memory_id, route_path = _take_agent_result(agent_result)
                action_plan_source = "agent" if action_request else action_plan_source
        elif route is None:
            # 路由不可用（LayaError 或未注入客户端）：按策略降级，绝不抛。
            outcome = "laya_unavailable"
            route_reason = "laya_unavailable"
            policy = str(self._config["laya"].get("unavailable_policy") or "agent")
            if guarded_uncalibrated_intent:
                route_reason = "action_intent_preflight_guard"
            elif policy == "reply":
                if action_request and self._config["pipeline"].get("reply_first", False) and not force_agent:
                    prepare_reply_first_agent()
                else:
                    reply_text, fallback_used = reply_call(
                        text, memory=None, history=history, context_summary=context_summary,
                        persona=persona_text,
                    )
            else:
                if action_request and self._config["pipeline"].get("reply_first", False) and not force_agent:
                    prepare_reply_first_agent()
                else:
                    used_agent = True
                    agent_result = call_agent(text, agent_history=history)
                    reply_text, action, expression, memory_id, route_path = _take_agent_result(agent_result)
                    action_plan_source = "agent" if action_request else action_plan_source
        elif route.hit and not route_subject_miss:
            trace = list(route.trace or [])
            route_reason = route.reason or ""
            route_path = route.path
            hit = True
            memory = route.memory if isinstance(route.memory, dict) else None
            memory_id = memory.get("id") if memory else None
            need_agent = bool(force_agent or route.need_agent or (memory or {}).get("need_agent"))
            if need_agent:
                outcome = "agent_created"
                if action_request and self._config["pipeline"].get("reply_first", False) and not force_agent:
                    prepare_reply_first_agent()
                else:
                    used_agent = True
                    agent_result = call_agent(text, agent_history=history)
                    agent_reply, agent_action, agent_expression, agent_memory_id, agent_index_path = _take_agent_result(agent_result)
                    reply_text = agent_reply or reply_text
                    action = agent_action if agent_action is not None else (memory or {}).get("action")
                    expression = agent_expression if agent_expression is not None else (memory or {}).get("expression")
                    memory_id = agent_memory_id if agent_memory_id is not None else memory_id
                    route_path = agent_index_path or route_path
                    action_plan_source = "agent" if action_request else action_plan_source
            else:
                outcome = "hit"
                history_arg = history if history is not None else self._recent_history(user_turn_id)
                reply_text, fallback_used = reply_call(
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
                and not action_request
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
                reply_text, fallback_used = reply_call(
                    text, memory=None, history=history_arg, context_summary=context_summary,
                    persona=persona_text,
                )
            elif (
                self._config["pipeline"].get("reply_first", False)
                and not action_request
                and self._config["pipeline"].get("chat_fast_path", True)
                and looks_like_chitchat(text)
                and not any(word in str(text or "") for word in PREROUTE_ACTION_CUES)
                and not _has_action_intent(text)
                and not looks_like_remember_request(text)
                and not force_agent
                and not route.need_agent
            ):
                # Deterministic pure-chitchat MISS avoids dispatching an Agent task
                # that cannot yield an action. Any action cue remains on the normal path.
                history_arg = history if history is not None else self._recent_history(user_turn_id)
                reply_text, fallback_used = reply_call(
                    text, memory=None, history=history_arg, context_summary=context_summary,
                    persona=persona_text,
                )
                route_reason = "chat_reply_only"
                used_agent = False
            elif self._config["pipeline"].get("reply_first", False):
                # 0040 回复优先：先同步秒回（唯一阻塞调用，目标 ≤3s），agent 转后台
                # 补动作/表情/记忆，完成后进 _pending_actions 由 UI 拉取补发。
                prepare_reply_first_agent()
                route_reason = "miss_reply_first"
            else:
                used_agent = True
                agent_result = call_agent(text, agent_history=history)
                reply_text, action, expression, memory_id, route_path = _take_agent_result(agent_result)
                action_plan_source = "agent" if action_request else action_plan_source

        # Explicit action turns are buffered and spoken from the checked plan,
        # never from free-form model promises. Agent execution above is retained
        # for mixed turns so unrelated fact writes still happen.
        if (action_request and identity_clarification is None and not fact_retracted and not pure_action_plan
                and action_intent.status not in ("ambiguous", "unsupported")):
            if action_plan.status == "ready" and action_plan.action is not None and not force_agent:
                action = action_plan.action
                expression = action_plan.expression or expression
                reply_text = "好的，我把这个动作准备好了。"
            else:
                # A mixed fact/action turn may need Agent to preserve its fact
                # write. Keep its independently authorized action only when it
                # covers the explicit request; otherwise state the actual miss.
                covers = getattr(action_policy, "action_covers_intent", None)
                agent_action_ok = bool(
                    (expressive_mode or not _intent_has_unresolved_clause(text)) and action is not None
                    and callable(covers) and covers(
                        text, action, expressive_actions_enabled=expressive_mode)
                )
                if agent_action_ok:
                    reply_text = _action_plan_reply(
                        status="ready", action=action, intent_text=text,
                    )
                elif action_pending:
                    reply_text = _action_plan_reply(status="planning", pending=True)
                else:
                    action = None
                    reply_text = _action_plan_reply(
                        status="failed", reason=action_intent.rejection_reason or action_plan.reason,
                    )

        # 0051：显式"记住…"请求的**确定性兜底**（对所有分支生效：MISS/HIT/降级都要）。
        # 实测靠后台 agent 只有约 80% 成功率，且会出现"agent 跑完却没建记忆"的
        # 策略失败；而"用户让记住就得记住"是硬需求，不能交给概率与速度。
        # 放在这里而不是 reply_first 分支内——否则命中已有记忆的那一轮会绕过它。
        if announce and memory_id is None and not (cancel_event and cancel_event.is_set()):
            try:
                memorized_id = self._memorize_explicit_fact(text)
                if memorized_id is not None:
                    memory_id = memorized_id
                    outcome = "fact_memorized"
                    explicit_fact_saved = True
            except Exception:  # noqa: BLE001 - 兜底失败绝不影响回复
                log.exception("explicit-fact fallback memorization failed")

        explicit_fact_reply_only = bool(
            explicit_fact_saved and memory_id is not None and action_pending
            and not force_agent and action is None and expression is None
            and not _has_action_intent(text)
            and not any(word in str(text or "") for word in PREROUTE_ACTION_CUES)
        )
        if explicit_fact_reply_only:
            action_pending = False
            route_reason = "explicit_fact_saved_reply_only"

        # Ambiguous/unsupported requests skip Agent planning; mixed explicit
        # fact writes are retained by the deterministic writer above.
        if action_request and action_intent.status in ("ambiguous", "unsupported"):
            action = None
            expression = None

        auto_expressive_action = False
        if (expressive_mode and action is None and not action_request and not action_pending
                and not (cancel_event is not None and cancel_event.is_set())
                and identity_clarification is None and not relationship_retracted
                and not fact_retracted):
            selected = expressive_actions.select_social_action(text, reply_text)
            if selected is not None:
                action = selected
                auto_expressive_action = True
                action_plan_source = "expressive"

        # All action sources (recall, synchronous agent, degradation) pass this
        # single authorization gate before any action memory can be written.
        action, action_reason = action_policy.authorize_action(
            text, action, cancelled=bool(cancel_event and cancel_event.is_set()),
            expressive_actions_enabled=expressive_mode,
        )
        hard_parameter_error = bool(
            action_intent.rejection_reason and any(
                token in action_intent.rejection_reason
                for token in ("时长", "角度", "距离", "重复次数", "参数暂不支持")))
        if (action is not None and action_request and _intent_has_unresolved_clause(text)
                and (not expressive_mode or hard_parameter_error)):
            action = None
            action_reason = "未解析动作子句或参数，拒绝部分动作候选"
        if (action is not None and action_request and not expressive_mode
                and not action_policy.action_covers_intent(text, action)):
            action = None
            action_reason = "动作候选未覆盖完整请求"
        if (action_request and identity_clarification is None and not relationship_retracted
                and not fact_retracted and not expressive_mode
                and _is_expression_only_intent(action_intent)):
            action = None
            expression = expression_model.resolve_expression(action_intent.expression)
            action_reason = None
            reply_text = "我用表情回应你。"
        if action is None:
            if action_reason and not action_reason.startswith("没有可执行"):
                route_reason = (route_reason + ";" if route_reason else "") + action_reason

        cancelled_now = bool(cancel_event is not None and cancel_event.is_set())
        if cancelled_now:
            action = None
            expression = None
        if (action_request and identity_clarification is None and not relationship_retracted
                and not fact_retracted):
            reply_text = _action_plan_reply(
                status=action_intent.status, clarification=action_intent.clarification,
                action=action, expression=expression, pending=action_pending,
                cancelled=cancelled_now,
                reason=action_intent.rejection_reason or action_plan.reason or action_reason,
                intent_text=text,
            )

        # Explicit command replies are withheld from model streaming until the
        # final authorization gate above has selected the actual plan state.
        if action_request and not fact_retracted and emit and reply_text:
            emit("reply.delta", {"text": reply_text})
        # A local client callback can cancel the turn synchronously while the
        # prepared status delta is being delivered. Cancellation wins before
        # action memory writes, readiness events, packages, and result fields.
        cancelled_now = bool(cancel_event is not None and cancel_event.is_set())
        if cancelled_now:
            action = None
            expression = None
            action_pending = False
            reply_text = _action_plan_reply(status="cancelled", cancelled=True)

        ended = self._clock()
        latency_ms = int((ended - started) * 1000)
        # 0027 (④)：带动作的回答都进记忆——agent 造了动作没建记忆（或 HIT 无记忆）时
        # 由 pipeline 补建；HIT 带不同动作则更新原记忆，不新建；失败不许抛。
        if cancel_event is not None and cancel_event.is_set():
            cancelled_now = True
            action = None
            expression = None
            action_pending = False
            reply_text = _action_plan_reply(status="cancelled", cancelled=True)
        if action is not None and not auto_expressive_action:
            try:
                memory_id, outcome = self._memorize_action(
                    reply_text=reply_text, action=action, expression=expression,
                    memory_id=memory_id, route_path=route_path, outcome=outcome,
                    intent_text=text,
                )
            except Exception as exc:  # noqa: BLE001 - 补建失败不影响回复下发
                log.warning("action memorize failed: %s", exc)
                route_reason = (route_reason + "；" if route_reason else "") + "action_memorize_failed"
        if action is not None and emit:
            emit("action.ready", {"action": action, "expression": expression, "memory_id": memory_id})
        if action_request and not fact_retracted and emit:
            status = "cancelled" if cancelled_now else (
                "planning" if action_pending and action is None else
                "ready" if action is not None or expression is not None else
                "ambiguous" if action_intent.status == "ambiguous" else
                "refused" if action_intent.status == "unsupported" else "failed"
            )
            emit("action.plan", {
                "status": status,
                "reason": ("cancelled" if cancelled_now else
                           action_plan.reason or action_intent.rejection_reason or action_intent.clarification or action_reason),
                "intent": action_intent.status,
                "action_plan": {
                    "status": status,
                    "source": action_plan_source,
                    "schema_version": action_plan.schema_version,
                    "reason": action_plan.reason,
                    "action": action,
                    "expression": expression,
                },
            })
        if effective_fact_retracted:
            # Keep a revoked user fact out of all memory/action publication paths.
            hit = False
            memory = None
            memory_id = None
            route_path = None
            action = None
            expression = None
            action_pending = False
            need_agent = False
            used_agent = False
            outcome = "miss"
            if cancel_event is not None and cancel_event.is_set():
                route_reason = "cancelled"
                reply_text = "已取消。"
            else:
                route_reason = "fact_evidence_retracted"
                reply_text = "这项信息后来被更正或否定了，我现在无法确认。"
        # Singing is transport metadata only for a successful lyric response.
        # Never send fallback, cancellation, refusal, or action-plan text to a
        # voice backend in singing mode.
        if speech_mode == "singing" and (
                fallback_used or cancelled_now or action_request or effective_fact_retracted
                or identity_clarification is not None or relationship_retracted):
            speech_mode = "speech"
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

        count_snapshot = memory_context.retrieval_count_snapshot(visible_retrieval_context)
        if visible_retrieval_context is not None:
            visible_sources = sum(len(entity.get("sources", [])) for entity in count_snapshot["entities"])
            visible_relationships = sum(
                1 for row in visible_retrieval_context.get("fused_evidence", [])
                if isinstance(row, Mapping) and (row.get("source_type") == "person_relation"
                    or "relationship" in row.get("channels", []))
                and row.get("status", "current") == "current")
            all_relationships = sum(
                1 for row in (model_memory_context or {}).get("fused_evidence", [])
                if isinstance(row, Mapping) and (row.get("source_type") == "person_relation"
                    or "relationship" in row.get("channels", []))
                and row.get("status", "current") == "current")
            keyword_index_metrics["included_sources"] = visible_sources
            keyword_index_metrics["included_relationships"] = visible_relationships
            keyword_index_metrics["omitted_relationships"] = max(0, all_relationships - visible_relationships)
            if visible_context_diagnostics:
                keyword_index_metrics["context_chars"] = visible_context_diagnostics.get("context_chars", 0)
                keyword_index_metrics["omitted_profiles"] = visible_context_diagnostics.get("omitted_profiles", 0)
                final_omitted = visible_context_diagnostics.get("omitted_sources", 0)
                if type(final_omitted) is int and final_omitted > 0:
                    keyword_index_metrics["omitted_sources"] += final_omitted
            if (keyword_index_metrics["omitted_relationships"] or
                    (visible_context_diagnostics or {}).get("omitted_sources", 0)):
                keyword_index_metrics["omission_reason"] = "context_budget"
        # Count only sources that survived the bounded model-facing snapshot,
        # and only once at normal foreground completion. Agent/internal lookups
        # never call this path; runtime also deduplicates by entity + turn ID.
        if (profile_enabled and inline_remember_source is None and self._keyword_index is not None
                and visible_retrieval_context is not None and user_turn_id is not None
                and not effective_fact_retracted
                and not (cancel_event is not None and cancel_event.is_set())):
            entities = count_snapshot.get("entities", [])
            has_model_visible_evidence = any(
                isinstance(entity, Mapping) and entity.get("status") == "resolved" and
                any(isinstance(source, Mapping) and source.get("status", "current") == "current"
                    and bool(source.get("text"))
                    for source in (entity.get("sources") if isinstance(entity.get("sources"), list) else []))
                for entity in entities if isinstance(entities, list)
            ) if isinstance(entities, list) else False
            recorder = getattr(self._keyword_index, "record_retrieval", None)
            if has_model_visible_evidence and callable(recorder):
                try:
                    recorder(count_snapshot, user_turn_id, cancel_event=cancel_event)
                except Exception as exc:  # optional profile accounting must not affect the reply
                    log.warning("person profile retrieval count unavailable: %s", type(exc).__name__)

        # 0040：同步链路（包/对话/日志）收尾完毕后再派发后台 agent，带已播报的
        # 回复供一致性对齐；action_wait_ms>0 仅用于测试注入的确定性等待。
        if action_pending:
            if emit:
                emit("action.pending", {})
            background = self._spawn_background_agent(
                text, reply_text,
                history_for_agent if history_for_agent is not None else history,
                turn_id=turn_id, cancel_event=cancel_event, emit=emit,
                entity_context=(None if action_request else (model_memory_context or keyword_prompt_context)),
            )
            try:
                wait_ms = float(self._config["pipeline"].get("action_wait_ms") or 0)
            except (TypeError, ValueError):
                wait_ms = 0.0
            if isinstance(background, threading.Thread) and wait_ms > 0:
                background.join(wait_ms / 1000.0)
            elif background is None and emit:
                emit("action.complete", {})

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
            entity_context=keyword_context,
            speech_mode=speech_mode,
            metrics={
                "total_ms": round((time.perf_counter() - perf_started) * 1000, 2),
                "retrieval_ms": retrieval_ms,
                **({"local_clock": {"source": local_context_snapshot.get("time_source", "system_clock"),
                                     "datetime": local_context_snapshot.get("datetime"),
                                     "timezone": local_context_snapshot.get("timezone")}}
                   if local_clock_turn else {}),
                "keyword_index": {**keyword_index_metrics,
                                  "primary_memory_suppressed": primary_memory_suppressed},
                "retrieval_fusion": fused_retrieval_metrics,
                **({"fact_index": {**fact_index_status, "elapsed_ms": fact_index_ms,
                                   "ready": bool(fact_index_status.get("ready", fact_index_status.get("state") == "ready")),
                                   "fallback": bool(fact_index_status.get("fallback", fact_memory is None))}}
                   if self._fact_index is not None else {"fact_index": {"state": "disabled", "ready": False,
                                                                         "fallback": True, "elapsed_ms": 0}}),
                **({"first_token_ms": round((first_delta_at - perf_started) * 1000, 2)} if first_delta_at is not None else {}),
                **({"reply_ms": round(reply_elapsed_ms, 2)} if reply_elapsed_ms is not None else {}),
                **({"reply_attempts": reply_metrics["attempts"]} if "attempts" in reply_metrics else {}),
                **({"reply_degraded": reply_metrics["fallback"]} if "fallback" in reply_metrics else {}),
                **({"web_search": web_search_metrics} if web_search_metrics is not None else {}),
                **({"agent_context": agent_context_metrics} if agent_context_metrics is not None else {}),
                **({"chat_fast_path": True} if route_reason == "chat_reply_only" else {}),
                **({"action_coverage_miss": True} if recall_action_miss or route_action_miss else {}),
                **({"explicit_fact_saved_reply_only": True} if explicit_fact_reply_only else {}),
                **({"action_intent": action_intent.status,
                    "action_plan": {"status": ("cancelled" if cancelled_now else
                                                 "ready" if action is not None or expression is not None else
                                                 "planning" if action_pending else "refused" if action_intent.status == "unsupported" else
                                                 "ambiguous" if action_intent.status == "ambiguous" else "failed"),
                                    "source": action_plan_source,
                                    "schema_version": action_plan.schema_version,
                                    "reason": action_plan.reason}} if action_request else {}),
            },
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
                runtime = getattr(self, "runtime", None)
                items = [item for item in self._pending_actions
                         if runtime is None or not item.get("turn_id") or
                         runtime.turn_status(item["turn_id"]) not in ("cancelled", "error")]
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
                                history: list[dict] | None, *, turn_id: str | None = None,
                                cancel_event: threading.Event | None = None,
                                emit: Callable | None = None,
                                entity_context: Mapping[str, Any] | None = None) -> threading.Thread | None:
        """后台线程调 agent.handle_miss 补动作；结果进 _pending_actions。
        任务异常一律吞掉（记日志），绝不影响主链路。返回线程引用（供测试注入等待）。"""
        try:
            agent = self._ensure_agent()
        except Exception:  # noqa: BLE001
            log.exception("background agent unavailable")
            failure = {"status": "failed", "error": "agent_unavailable"}
            if parse_action_intent(text).status in ("planning", "ambiguous", "unsupported"):
                failure["action_feedback"] = _action_feedback("failed")
            if emit: emit("action.complete", failure)
            return None
        context = {"spoken_reply": spoken_reply, "reply_first": True}
        if entity_context is not None:
            bounded_entity_context, _ = memory_context.bounded_entity_snapshot(
                entity_context, self._config["memory"]["keyword_context_max_chars"])
            if bounded_entity_context is not None:
                context["entity_context"] = bounded_entity_context
                context["entity_context_text"], _ = memory_context.build_entity_context(
                    bounded_entity_context, self._config["memory"]["keyword_context_max_chars"])
        # 真实 AgentBrain.handle_miss 没有 context 形参；支持则传 context。
        # Never make a previously spoken free-form reply an instruction to
        # force a matching action. The original user intent and action checks
        # remain authoritative.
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
        deadline = time.monotonic() + max(1, min(120, _cfg_int(self._config["agent"], "task_timeout_sec", 120)))
        try:
            params = inspect.signature(agent.handle_miss).parameters
            accepts_kwargs = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
            if "cancel_event" in params or accepts_kwargs:
                kwargs["cancel_event"] = cancel_event
            if "deadline" in params or accepts_kwargs:
                kwargs["deadline"] = deadline
        except (TypeError, ValueError):
            pass
        action_feedback_expected = parse_action_intent(text).status in (
            "planning", "ambiguous", "unsupported"
        )

        def task() -> None:
            agent_started = time.perf_counter()
            task_status = "done"
            task_error = None
            agent_steps = None
            background_context_metrics: dict[str, int | bool] | None = None
            action_diagnostic: dict[str, Any] = {}
            from llm_cloud import track_turn_usage
            try:
                if cancel_event is not None and cancel_event.is_set():
                    task_status = "cancelled"
                    return
                with track_turn_usage() as agent_usage:
                    try:
                        result = agent.handle_miss(text, **kwargs)
                    except (InterruptedError, TimeoutError) as exc:
                        task_status = "cancelled" if cancel_event and cancel_event.is_set() else "failed"
                        task_error = type(exc).__name__
                        return
                    except Exception as exc:  # noqa: BLE001
                        if cancel_event is not None and cancel_event.is_set():
                            task_status, task_error = "cancelled", "cancelled"
                            return
                        if time.monotonic() >= deadline:
                            task_status, task_error = "failed", "TimeoutError"
                            return
                        log.exception("background reply-first agent task failed, retrying once")
                        try:
                            time.sleep(min(1.0, max(0.0, deadline - time.monotonic())))
                            if cancel_event is not None and cancel_event.is_set():
                                task_status, task_error = "cancelled", "cancelled"
                                return
                            result = agent.handle_miss(text, **kwargs)
                        except (InterruptedError, TimeoutError) as retry_exc:
                            task_status = "cancelled" if cancel_event and cancel_event.is_set() else "failed"
                            task_error = type(retry_exc).__name__
                            return
                        except Exception as retry_exc:  # noqa: BLE001
                            task_status = "failed"
                            task_error = type(retry_exc).__name__
                            log.exception("background reply-first agent failed after retry")
                            return
                    if isinstance(result, Mapping) and result.get("steps") is not None:
                        agent_steps = result.get("steps")
                    background_context_metrics = _safe_agent_context_metrics(result)
                    action_diagnostic = self._enqueue_pending_action(
                        text, spoken_reply, result, turn_id=turn_id,
                        cancel_event=cancel_event, emit=emit,
                    ) or {}
                    task_status = str(action_diagnostic.get("status") or "done")
                    task_error = action_diagnostic.get("error")
            except Exception as exc:  # noqa: BLE001 - 后台任务异常必须吞掉
                task_status = "failed"
                task_error = type(exc).__name__
                log.exception("background reply-first postprocessing failed")
            finally:
                if cancel_event is not None and cancel_event.is_set():
                    task_status = "cancelled"
                    task_error = "cancelled"
                metrics = {"agent_ms": round((time.perf_counter() - agent_started) * 1000, 2),
                           "status": task_status}
                if background_context_metrics is not None:
                    metrics["agent_context"] = background_context_metrics
                if task_error:
                    metrics["error"] = task_error
                if agent_steps is not None:
                    metrics["steps"] = agent_steps
                for key in ("action_status", "action_rejection_reason", "required_action_missing",
                            "action_rejections", "steps_exhausted", "explicit_action_decline"):
                    if key in action_diagnostic:
                        metrics[key] = action_diagnostic[key]
                action_feedback = action_diagnostic.get("action_feedback")
                if action_feedback and not action_diagnostic.get("_action_feedback_event_emitted"):
                    metrics["action_feedback"] = action_feedback
                elif action_feedback_expected and not action_feedback:
                    feedback_status = "cancelled" if task_status == "cancelled" else (
                        "failed" if task_status in ("failed", "partial") else "refused"
                    )
                    metrics["action_feedback"] = _action_feedback(feedback_status)
                if ("agent_usage" in locals() and
                        ("provider_attempts" in agent_usage or agent_usage.get("calls"))):
                    metrics["tokens"] = dict(agent_usage)
                if emit:
                    emit("action.complete", metrics)

        runtime = getattr(self, "runtime", None)
        if runtime is not None:
            accepted = runtime.submit_background(task)
            if not accepted and emit:
                failure = {"status": "failed", "error": "background_queue_full"}
                if action_feedback_expected:
                    failure["action_feedback"] = _action_feedback("failed")
                emit("action.complete", failure)
            return accepted
        thread = threading.Thread(target=task, name="reply-first-agent", daemon=True)
        self._bg_threads = [t for t in self._bg_threads if t.is_alive()]
        self._bg_threads.append(thread)
        thread.start()
        return thread

    def _enqueue_pending_action(self, original_text: str, spoken_reply: str,
                                agent_result: Any, *, turn_id: str | None = None,
                                cancel_event: threading.Event | None = None,
                                emit: Callable | None = None) -> dict[str, Any] | None:
        """Authorize and queue a stage-2 result, retaining explicit refusal diagnostics."""
        reply_text, action, expression, memory_id, route_path = _take_agent_result(agent_result)
        expressive_mode = bool(
            self._config.get("pipeline", {}).get("expressive_actions_enabled", False))
        intent = parse_action_intent(str(original_text or ""),
                                     expressive_actions_enabled=expressive_mode)
        expression_only = _is_expression_only_intent(intent)
        source = agent_result if isinstance(agent_result, Mapping) else {}
        reported_action_status = source.get("action_status")
        required_action = bool(
            source.get("required_action_missing") or reported_action_status == "not_executed"
            or _has_action_intent(original_text)
        )
        def cancelled_diagnostic() -> dict[str, Any]:
            result = {"status": "cancelled", "action_status": "not_executed",
                      "required_action_missing": required_action,
                      "action_rejections": rejection_count}
            if required_action:
                result["action_feedback"] = _action_feedback("cancelled")
            return result
        if reported_action_status == "ready" and action is None:
            required_action = True
        if expression_only:
            required_action = False
            action = None
            expression = expression_model.resolve_expression(intent.expression)
        rejection_count = source.get("action_rejections", 0)
        try:
            rejection_count = max(0, int(rejection_count))
        except (TypeError, ValueError, OverflowError):
            rejection_count = 0
        rejection_reason = str(source.get("action_rejection_reason") or "").strip()
        legacy_rejection = source.get("action_rejected")
        if not rejection_reason and isinstance(legacy_rejection, str):
            rejection_reason = legacy_rejection.strip()
        if legacy_rejection and not rejection_count:
            rejection_count = 1
        if reported_action_status == "ready" and action is None and not rejection_reason:
            rejection_reason = "Agent报告动作已就绪，但结果中没有动作"
        steps_exhausted = bool(source.get("steps_exhausted"))
        invalid_request = source.get("invalid_request")
        agent_error = source.get("error")
        fatal_error = bool(agent_error or invalid_request)
        error_text = ("invalid_request" if invalid_request else
                      (str(agent_error).strip()[:240] if agent_error else ""))
        raw_action = action
        action, reason = action_policy.authorize_action(
            original_text, action, cancelled=bool(cancel_event and cancel_event.is_set()),
            expressive_actions_enabled=bool(
                self._config.get("pipeline", {}).get("expressive_actions_enabled", False))
        )
        hard_parameter_error = bool(
            intent.rejection_reason and any(token in intent.rejection_reason for token in
                                             ("时长", "角度", "距离", "重复次数", "参数暂不支持")))
        if (action is not None and _intent_has_unresolved_clause(original_text)
                and (not expressive_mode or hard_parameter_error)):
            action = None
            reason = "未解析动作子句或参数，拒绝部分动作候选"
        if cancel_event is not None and cancel_event.is_set():
            return cancelled_diagnostic()
        if raw_action is not None and action is None and reason:
            rejection_count += 1
            rejection_reason = rejection_reason or reason
            required_action = required_action or _has_action_intent(original_text)
        if fatal_error:
            action = None
            if required_action:
                rejection_reason = rejection_reason or error_text
        if action is None:
            # Rejected actions must never be memorized; retain an unrelated text memory.
            if memory_id is None:
                pass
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
        if cancel_event is not None and cancel_event.is_set():
            return cancelled_diagnostic()
        action_status = "ready" if action is not None else (
            "not_executed" if required_action or rejection_reason else None
        )
        if action is None and required_action and not rejection_reason:
            rejection_reason = "Agent未能生成通过验证的请求动作"
        if fatal_error:
            task_status = "failed"
            error_text = error_text or "agent_invalid_request"
        elif steps_exhausted and action is None:
            task_status = "failed"
            error_text = "steps_exhausted"
        elif required_action and action is None:
            task_status = "refused"
        elif steps_exhausted:
            task_status = "partial"
        else:
            task_status = "done"
        diagnostic = {
            "status": task_status,
            "action_status": action_status,
            "action_rejection_reason": rejection_reason or None,
            "required_action_missing": bool(required_action and action is None),
            "explicit_action_decline": bool(source.get("explicit_action_decline")),
            "action_rejections": rejection_count,
            "steps_exhausted": steps_exhausted,
            "error": error_text or None,
        }
        feedback_status = ("ready" if action is not None else
                           "cancelled" if cancel_event is not None and cancel_event.is_set() else
                           "refused" if task_status == "refused" else
                           "failed" if task_status in ("failed", "partial") else None)
        if feedback_status is not None and (action is not None or required_action):
            diagnostic["action_feedback"] = _action_feedback(
                feedback_status, action=action,
                reason=(rejection_reason or error_text or reason),
                intent_text=original_text,
            )
        has_payload = action is not None or expression is not None or memory_id is not None
        has_diagnostic = bool(required_action or rejection_reason or rejection_count or fatal_error or steps_exhausted)
        if fatal_error:
            has_payload = False
        if not has_payload and not has_diagnostic:
            return diagnostic
        if action is not None:
            # 0027 一致性：agent 造了动作却没建记忆 → 后台补建；失败不影响入队
            try:
                memory_id, _ = self._memorize_action(
                    reply_text=spoken_reply or reply_text, action=action,
                    expression=expression, memory_id=memory_id,
                    route_path=route_path, outcome="miss", intent_text=original_text,
                )
            except Exception as exc:  # noqa: BLE001
                log.warning("background action memorize failed: %s", exc)
        package = self.package_for_device(
            text=spoken_reply, action=action, expression=expression,
            memory_id=memory_id, stage=protocol.STAGE_ACTION, action_pending=False,
        )
        if has_payload:
            item = {
                "text": original_text,
                "reply_text": spoken_reply,
                "action": package["action"],
                "expression": package["expression"],
                "memory_id": package["memory_id"],
                "stage": protocol.STAGE_ACTION,
                "ts": _to_iso(self._clock()),
                "turn_id": turn_id,
            }
            with self._pending_lock:
                while len(self._pending_actions) >= MAX_PENDING_ACTIONS:
                    dropped = self._pending_actions.popleft()
                    log.warning("pending action queue full, dropping oldest: %s",
                                dropped.get("text"))
                self._pending_actions.append(item)
        if emit:
            ready_event = {"action": package["action"], "expression": package["expression"],
                           "memory_id": package["memory_id"],
                           "status": ("ready" if action is not None else task_status),
                           "action_status": action_status,
                           "reason": rejection_reason or (reason if action is None else ""),
                           "action_rejection_reason": rejection_reason or None,
                           "required_action_missing": bool(required_action and action is None),
                           "action_rejections": rejection_count,
                           "steps_exhausted": steps_exhausted}
            if diagnostic.get("action_feedback"):
                ready_event["action_feedback"] = diagnostic["action_feedback"]
                diagnostic["_action_feedback_event_emitted"] = True
            emit("action.ready", ready_event)
            if _has_action_intent(original_text):
                emit("action.plan", {
                    "status": "ready" if action is not None else (
                        "cancelled" if cancel_event is not None and cancel_event.is_set() else
                        "refused" if task_status == "refused" else
                        "failed" if task_status in ("failed", "partial") else "planning"
                    ),
                    "reason": rejection_reason or reason,
                    "intent": "planning",
                    "action_plan": {"status": action_status or "planning", "source": "agent",
                                    "action": package["action"], "expression": package["expression"]},
                })
        return diagnostic

    # --- conversation / history --------------------------------------------------

    def _append_turn(self, role: str, text: str, memory_id: int | None = None,
                     outcome: str | None = None) -> int | None:
        """写 conversation 表（0012b）；失败只记日志，绝不阻断处理。"""
        try:
            turn_id = self._store.append_turn(role, text, memory_id=memory_id, outcome=outcome)
            if role == "user" and self._fact_index is not None:
                try:
                    self._fact_index.notify_change()
                except Exception:
                    log.exception("failed to notify fact index")
            if role == "user" and self._keyword_index is not None:
                try:
                    self._keyword_index.notify_change()
                except Exception:
                    log.exception("failed to notify keyword index")
            return turn_id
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

    def maybe_run_idle(self, now: Any = None, *, cancel_event: threading.Event | None = None,
                       deadline: float | None = None,
                       exchange_snapshot: int | None = None) -> dict | None:
        """运行已由 IdleCoordinator 按成功对话轮数和空闲门控授权的整理事务。
        0043：organize 之后顺带尝试人格 idle 进化；0042b：再顺带尝试上下文压缩；
        0052：最后顺带尝试隐式事实提取（同步扫描水位线后的最多 40 条 user/assistant
        对话，找回"没说要记但值得记"的信息；失败或 partial 不推进水位线，后续 idle 续扫）。
        人物简介在 organizer 前按自身检索阈值尝试，独立于机器人自身人格修订；
        各步骤互不阻塞，任一步失败不影响其它步与返回值；
        返回值在 organize 结果上追加 ``context_compressed``（本次是否写入了新摘要）、
        ``summary_revision_turns``（本次纳入摘要的轮次数，未压缩为 0）与
        ``implicit_facts_created``（本次隐式提取新建的记忆条数，未提取/失败为 0）和
        ``person_profiles_updated``（本次更新的人物简介数）。"""
        # There is no seconds-based scheduler fallback. Calls without a
        # coordinator snapshot cannot authorize automatic organization.
        if exchange_snapshot is None:
            return None
        if now is None:
            now = self._clock()
        now_iso = _to_iso(now)
        if _maintenance_interrupted(cancel_event, deadline):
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
        # Person profiles have their own retrieval threshold, separate from the
        # robot-persona revision gate and organizer outcome.
        profile_updates = 0
        try:
            if not _maintenance_interrupted(cancel_event, deadline):
                profile_updates = self._maybe_update_person_profiles(
                    cancel_event=cancel_event, deadline=deadline)
        except Exception:  # noqa: BLE001 - profile upkeep must not affect idle organization
            log.exception("person profile maintenance failed")
        organizer = self._ensure_agent().organize
        organizer_kwargs: dict[str, Any] = {}
        try:
            organizer_params = inspect.signature(organizer).parameters
            organizer_variadic = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in organizer_params.values())
            if "cancel_event" in organizer_params or organizer_variadic:
                organizer_kwargs["cancel_event"] = cancel_event
            if "deadline" in organizer_params or organizer_variadic:
                organizer_kwargs["deadline"] = deadline
        except (TypeError, ValueError):
            pass
        result = organizer("idle", **organizer_kwargs)
        # Event-driven exchange runs are acknowledged by IdleCoordinator only
        # after an explicit complete result and a final lifecycle-gate check.
        if exchange_snapshot is None:
            self._last_idle_ts = now_iso
        if _maintenance_interrupted(cancel_event, deadline):
            return result
        # 0043 人格进化：独立 try/except——进化失败绝不影响 organize 的结果与返回值
        try:
            if _maintenance_interrupted(cancel_event, deadline):
                return result
            self._maybe_evolve_persona(now_iso, cancel_event=cancel_event, deadline=deadline)
        except Exception:  # noqa: BLE001 - 进化是锦上添花，任何失败都保持原样
            log.exception("persona evolution failed (persona kept unchanged)")
        # 0042b 上下文压缩：同样独立 try/except——压缩失败不影响 organize/人格进化
        try:
            if _maintenance_interrupted(cancel_event, deadline):
                return result
            summary_flags = self._maybe_compress_context(cancel_event=cancel_event, deadline=deadline)
        except Exception:  # noqa: BLE001 - 压缩是锦上添花，任何失败都保持原样
            log.exception("context compression failed (summary kept unchanged)")
            summary_flags = {"context_compressed": False, "summary_revision_turns": 0}
        # 0052 隐式事实提取：独立 try/except——失败不影响 organize/人格进化/压缩
        implicit_created = 0
        try:
            if _maintenance_interrupted(cancel_event, deadline):
                return result
            implicit_created = self._maybe_scan_implicit_facts(cancel_event=cancel_event, deadline=deadline)
        except Exception:  # noqa: BLE001 - 隐式提取是锦上添花，任何失败都保持原样
            log.exception("implicit fact scan failed")
        if isinstance(result, dict):
            merged = dict(result)
            merged.update(summary_flags)
            merged["implicit_facts_created"] = implicit_created
            merged["person_profiles_updated"] = profile_updates
            return merged
        return result

    def _maybe_update_person_profiles(self, *, cancel_event: threading.Event | None = None,
                                      deadline: float | None = None) -> int:
        """Select verified profile evidence during idle; storage builds text from source rows."""
        index = self._keyword_index
        cfg = self._config.get("person_profile") or {}
        if (index is None or not self._config["memory"].get("keyword_index_enabled")
                or cfg.get("enabled") is not True):
            return 0
        candidate_fn = getattr(index, "profile_candidates", None)
        save_fn = getattr(index, "save_profile", None)
        if not callable(candidate_fn) or not callable(save_fn):
            return 0
        if _maintenance_interrupted(cancel_event, deadline):
            return 0
        every = max(1, min(1000, _cfg_int(cfg, "every_retrievals", 10)))
        max_updates = max(1, min(2, _cfg_int(cfg, "max_updates_per_idle", 2)))
        max_chars = max(1, min(300, _cfg_int(cfg, "max_chars", 300)))
        if not hasattr(self, "_important_profile_attempts"):
            self._important_profile_attempts = {}
        try:
            candidates = candidate_fn(every_retrievals=every, max_entities=max_updates,
                                      max_sources=12, max_evidence_chars=6000,
                                      cancel_event=cancel_event)
        except Exception as exc:
            log.warning("person profile candidates unavailable: %s", type(exc).__name__)
            return 0
        if not isinstance(candidates, list):
            return 0
        updates = 0
        for candidate in candidates[:max_updates]:
            if _maintenance_interrupted(cancel_event, deadline):
                break
            if not isinstance(candidate, Mapping):
                continue
            important = candidate.get("important_evidence_change")
            important = important if isinstance(important, Mapping) else {}
            observed_version = important.get("evidence_version") if important.get("pending") else None
            if important.get("pending"):
                # A failed or cancelled idle pass must not repeatedly spend model
                # calls on the same unchanged evidence version.
                entity_key = str(candidate.get("entity_id") or "")
                attempt_key = (observed_version, str(candidate.get("basis_hash") or ""))
                attempts = self._important_profile_attempts
                now_mono = time.monotonic()
                previous = attempts.get(entity_key)
                if previous is not None and previous[:2] == attempt_key:
                    continue  # unchanged evidence version/material was already attempted
                if previous is not None and now_mono - previous[2] < 300:
                    continue
                attempts[entity_key] = (attempt_key[0], attempt_key[1], now_mono)
                if len(attempts) > 64:
                    cutoff = now_mono - 1800
                    self._important_profile_attempts = {
                        key: value for key, value in attempts.items() if value[2] >= cutoff
                    }
            selection_candidate = person_profile.candidate_within_budget(candidate, max_chars)
            if selection_candidate is None:
                continue
            try:
                prompt = person_profile.build_selection_prompt(selection_candidate, max_chars=max_chars)
                if not prompt:
                    continue
                response = _collect_profile_reply(
                    self._ensure_profile_llm(), prompt,
                    cancel_event=cancel_event, deadline=deadline,
                )
                evidence_ids = person_profile.parse_evidence_ids(response, selection_candidate)
            except Exception as exc:
                log.warning("person profile selector failed: %s", type(exc).__name__)
                break
            if not evidence_ids or _maintenance_interrupted(cancel_event, deadline):
                continue
            try:
                save_kwargs = {"max_chars": max_chars, "cancel_event": cancel_event}
                try:
                    save_params = inspect.signature(save_fn).parameters
                    supports_observed_version = ("observed_evidence_version" in save_params or any(
                        p.kind == inspect.Parameter.VAR_KEYWORD for p in save_params.values()))
                except (TypeError, ValueError):
                    supports_observed_version = False
                if observed_version is not None and supports_observed_version:
                    save_kwargs["observed_evidence_version"] = observed_version
                saved = save_fn(candidate, evidence_ids, **save_kwargs)
            except Exception as exc:
                log.warning("person profile save rejected: %s", type(exc).__name__)
                continue
            if saved is True:
                updates += 1
        return updates

    def _maybe_compress_context(self, *, cancel_event: threading.Event | None = None,
                                deadline: float | None = None) -> dict:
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
        if _maintenance_interrupted(cancel_event, deadline):
            return {"context_compressed": False, "summary_revision_turns": 0}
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
        if _maintenance_interrupted(cancel_event, deadline):
            return {"context_compressed": False, "summary_revision_turns": 0}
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
        if _maintenance_interrupted(cancel_event, deadline):
            log.info("context summary completed after cancellation/deadline; discard result")
            return {"context_compressed": False, "summary_revision_turns": 0}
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

    def _maybe_scan_implicit_facts(self, *, cancel_event: threading.Event | None = None,
                                   deadline: float | None = None) -> int:
        """0052：idle 隐式事实提取——把「上次扫描之后到现在」最旧的一批对话交给
        agent（``extract_implicit_facts``），找出用户没明确要求记住、但值得长期
        记住的信息（喜好/习惯/饮食禁忌/个人信息/约定），由 agent 用 remember
        写进记忆。返回本次新建的记忆条数。

        水位线 ``fact_scan.scanned_until`` 的推进规则（漏扫比重扫严重，宁可不推）：

        1. ``agent.implicit_fact_scan``（默认 true）为 false → 跳过；
        2. 每次最多发送 40 条 user/assistant 对话；扫描成功只推进到该批末尾。
           少于 ``agent.implicit_fact_min_turns``（默认 6）条 → 跳过且**不调模型**；
        3. agent 返回 error/partial/steps_exhausted / 被取消 / 抛异常 / 没有该方法
           → 水位线**不动**（下个 idle
           周期重扫同一批，不会漏）；
        4. 完整成功（即使 created=0，模型判定没什么可记）→ 水位线只推进到被扫描的
           最后一条对话 id，剩余旧对话下次继续。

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
            turns_before = self._store.turns_before
            try:
                params = inspect.signature(turns_before).parameters
            except (TypeError, ValueError):
                params = {}
            if "limit" in params:
                turns = turns_before(scanned_until, 0, limit=40)
            else:  # compat for older injected stores; payload stays bounded
                turns = turns_before(scanned_until, 0)[:40]
        except Exception:  # noqa: BLE001
            log.exception("failed to read turns for implicit fact scan")
            return 0
        # store 轮次（role/text）转成 agent 的 {"role", "content"} 形状（与压缩同款）
        sent_turns = [
            turn
            for turn in turns
            if isinstance(turn, Mapping) and turn.get("role") in ("user", "assistant")
        ]
        if len(sent_turns) < min_turns:
            return 0
        payload = [
            {"role": turn.get("role"), "content": turn.get("text")}
            for turn in sent_turns
        ]
        if not payload:
            return 0
        try:
            if cancel_event is not None and cancel_event.is_set():
                return 0
            if deadline is not None and time.monotonic() >= deadline:
                return 0
            scanner = self._ensure_agent().extract_implicit_facts
            kwargs: dict[str, Any] = {}
            try:
                params = inspect.signature(scanner).parameters
                variadic = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
                if "cancel_event" in params or variadic: kwargs["cancel_event"] = cancel_event
                if "deadline" in params or variadic: kwargs["deadline"] = deadline
            except (TypeError, ValueError):
                pass
            outcome = scanner(payload, **kwargs)
        except Exception as exc:  # noqa: BLE001 - 假件没有该方法/内部异常 → 下次重试
            log.warning("implicit fact scan agent failed: %s: %s", type(exc).__name__, exc)
            return 0
        if not isinstance(outcome, dict) or outcome.get("error"):
            return 0  # 失败不推进水位线：下次 idle 重试同一批，不会漏
        if (outcome.get("steps_exhausted") or outcome.get("partial") or
                outcome.get("complete") is False or outcome.get("status") in ("partial", "cancelled") or
                outcome.get("cancelled") or (cancel_event is not None and cancel_event.is_set()) or
                (deadline is not None and time.monotonic() >= deadline)):
            log.info("implicit fact scan was partial/cancelled; watermark remains at %d", scanned_until)
            return 0
        created = outcome.get("created")
        created = created if isinstance(created, int) and not isinstance(created, bool) and created > 0 else 0
        covered_to = max(int(turn.get("id") or 0) for turn in sent_turns)
        if covered_to <= scanned_until:
            return 0
        self._store.set_fact_scan(covered_to)
        log.info("implicit fact scan: %d new fact(s), watermark %d -> %d",
                 created, scanned_until, covered_to)
        return created

    def _maybe_evolve_persona(self, now_iso: str, *,
                              cancel_event: threading.Event | None = None,
                              deadline: float | None = None) -> dict | None:
        """0043：idle 人格进化。任一闸门不过/任一步失败 → 返回 None 且**保持原文**：

        1. 自上次修订以来的对话轮数未达到 ``persona.evolve_every_turns``（默认 200）→ 跳过；
        2. 今天（本地时区 00:00 起）的修订次数 ≥ ``persona.max_revisions_per_day``
           （默认 3）→ 跳过；
        3. 用普通 LLM（thinking 关闭）按「现有人格 + 记忆摘要 + 硬约束」改进一次；
        4. 输出为空、与原文相同或超过 ``persona.max_chars``（默认 400）→ 丢弃不写库。

        绝不抛：organize 与主链路不受任何影响。"""
        if _maintenance_interrupted(cancel_event, deadline):
            return None
        cfg = self._config.get("persona") or {}
        # Keep the old idle_seconds config value inert for backward compatibility.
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

        if _maintenance_interrupted(cancel_event, deadline):
            return None
        try:
            new_text = _collect_persona_reply(self._ensure_persona_llm(), prompt)
        except Exception as exc:  # noqa: BLE001 - 超时/网络异常 → 保持原样
            log.warning("persona evolution LLM failed, keeping old persona: %s", exc)
            return None
        new_text = str(new_text or "").strip()
        if _maintenance_interrupted(cancel_event, deadline):
            log.info("persona evolution completed after cancellation/deadline; discard result")
            return None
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
            "请结合记忆对人格做一次小幅改进（比如融入用户已经表现出的兴趣、口头禅，"
            "或让表达更自然），保持原意：\n\n"
            f"{old_text}\n\n"
            "记忆摘要（最多 30 条，越靠前越常用）：\n"
            f"{digest}\n\n"
            "硬约束（必须全部遵守）：\n"
            "1. 身份与外形保持为瓦力式履带桌面机器人，圆屏脸只显示眼睛；外形描述不限制扬声器自然说话，"
            "也可按用户要求唱一小段原创歌词。"
            "两侧各一条手臂；动作关节与履带能力以动作模型的权威定义为准："
            f"{action_model.JOINT_RULES_TEXT}\n"
            "2. 可以自然闲聊、表达常识与审美看法、适度幽默；不声称亲口尝过或亲身经历过，"
            "不声称联网或看摄像头实时画面，也不编造用户事实。\n"
            "3. 设备动作只按本轮用户明确请求与执行确认规则处理，记忆和人格不构成动作授权。\n"
            "4. 保持中文口语，轻松可爱但不过度卖萌；" + SPEECH_OUTPUT_RULES + "\n"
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
                         outcome: str, intent_text: str = "") -> tuple[int | None, str]:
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
            title, keywords = _action_memory_metadata(action, intent_text)
            new_id = self._store.create_memory(
                index_path,
                title,
                reply_text=reply_text or "",
                keywords=keywords,
                action=action,
                expression=expression,
            )
            return new_id, "action_memorized"
        memory = self._store.get_memory(memory_id)
        if memory is None or memory.get("action") == action:
            return memory_id, outcome
        patch: dict[str, Any] = {"action": action}
        index_path = str(memory.get("index_path") or "").strip("/")
        if index_path == "action" or index_path.startswith("action/"):
            title, keywords = _action_memory_metadata(action, intent_text)
            patch.update({"title": title, "keywords": keywords})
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
