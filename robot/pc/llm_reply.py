"""Plain-LLM voice replies from a single memory block (ROBOT-PROCESSING-STAGE §7).

On a memory HIT the pipeline hands the ONE matched memory to this module; a
prompt is built (memory block + user text), the existing :class:`llm_cloud.
CloudLLM` streams the answer, and the reply is cleaned for TTS.  HARD
CONSTRAINT: ``thinking`` is FORCED to ``"disabled"`` here — enabling it pushes
first-token latency from ~0.66s to ~6s; only the agent (0008) thinks.

Reuse note: ``CloudLLM.stream_chat(user_text)`` takes a single user string and
prepends its own ``system_prompt`` (set at construction), so
:meth:`ReplyGenerator.generate` folds memory block + history into the user
payload; :func:`build_messages` stays the pure OpenAI-style helper for callers
that own the messages list themselves.

Stdlib only (asyncio/json/logging/threading/typing) plus the in-repo
:mod:`llm_cloud`, mirroring :mod:`protocol` and :mod:`memory_store`.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
import time
from typing import Any, Mapping, Sequence

from llm_cloud import CloudLLM, LlmError

log = logging.getLogger("xiaozhi.llm_reply")

DEFAULT_BASE_URL = "https://ark.cn-beijing.volces.com/api/v3"
DEFAULT_MODEL = "doubao-seed-2-1-lite-260915"
DEFAULT_TEMPERATURE = 0.7
DEFAULT_TIMEOUT = 60.0
DEFAULT_SYSTEM_PROMPT = "你是桌面机器人小a 的语音大脑，亲切自然。回答简短口语化，通常 50 字以内。"
MEMORY_RULES = (
    "回答只依据用户消息中给出的【记忆块】，不要编造记忆里没有的信息；没有相关记忆时自然承认并简短回应。"
    # 用户明确要求：记忆是"上次怎么答的"的**提示**，不是拿来照搬的模板；动作可以直接复用。
    "【记忆块】里的「上次回复」只是参考——它说明这件事上次是怎么答的，"
    "**每次都要用自己的话重新自然地回答，不要原样照抄**（即使用户问法完全相同，也换一种说法，别像复读机）。"
    "「动作」会被直接复用播放，所以回复要和这个动作一致，但不必描述动作细节。"
)
NO_MEMORY_NOTE = "（没有相关记忆）"
# 0042a：更早对话的滚动摘要（context_summary）注入 prompt 时用的前缀。
SUMMARY_PREFIX = "以下是更早对话的摘要，作为背景参考（不要复述它）："
# 0043：人格文本——非空时作为 messages 的第一条 system 消息（在摘要与 history 之前）；
# 折叠成单串的 stream_chat 路径里则作为首行注入。

DEFAULT_FALLBACK = "抱歉，这一下我没答上来，等我学一学再回答你。"

# 0047：部分提供方（例：火山 Ark 的 glm-5.3-flash）**不接受** thinking.type="disabled"，
# 会直接返回 400 InvalidParameter。用 llm.thinking 覆盖：显式设成 null/"" → **不发送该参数**。
# 默认仍是 "disabled"（在 DeepSeek 上这是"首字 0.66s vs 6s"的关键，别轻易改默认）。
_ACTIVE_THINKING: Any = "disabled"


def set_active_thinking(value: Any) -> None:
    """按 llm.thinking 生效；None/"" 表示**不发送** thinking 参数（兼容 Ark/GLM）。"""
    global _ACTIVE_THINKING
    _ACTIVE_THINKING = None if value in (None, "") else value

_REPLY_PREFIXES = ("回复：", "回复:", "答复：", "答复:")
_QUOTE_PAIRS = (('"', '"'), ("'", "'"), ("“", "”"), ("‘", "’"))


# --- pure helpers (no IO, no LLM) ----------------------------------------

def _clean_str(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _memory_keywords(value: Any) -> str:
    if isinstance(value, (list, tuple)):
        parts = [_clean_str(item) for item in value]
        return ", ".join(part for part in parts if part)
    return _clean_str(value)


def _action_line(action: Any) -> str:
    """``动作：wave（挥手打招呼）`` from an ActionSpec dict; "" when absent."""
    if isinstance(action, dict):
        name = _clean_str(action.get("name"))
        label = _clean_str(action.get("label"))
        if name and label:
            return f"动作：{name}（{label}）"
        if name or label:
            return f"动作：{name or label}"
        return ""
    if isinstance(action, str) and action.strip():
        return f"动作：{action.strip()}"
    return ""


def build_memory_context(memory: Mapping[str, Any]) -> str:
    """Format ONE memory dict into the compact context block for the prompt.

    Missing / None / empty fields are skipped; never raises on odd values.
    """
    if not isinstance(memory, Mapping):
        return "【记忆块】"
    title = _clean_str(memory.get("title"))
    lines = [f"【记忆块】标题：{title}" if title else "【记忆块】"]
    keywords = _memory_keywords(memory.get("keywords"))
    if keywords:
        lines.append(f"关键词：{keywords}")
    reply_text = _clean_str(memory.get("reply_text"))
    if reply_text:
        lines.append(f"上次回复：{reply_text}")
        # 紧跟一条约束，避免模型把它当成要照抄的模板（标签本身保持不变，
        # 这样既有的 assertIn("上次回复：…") 断言不受影响）。
        lines.append("（上面这条只是参考，说明上次是怎么答的；请用自己的话重新自然回答，不要照抄）")
    notes = _clean_str(memory.get("notes"))
    if notes:
        lines.append(f"备注：{notes}")
    action_line = _action_line(memory.get("action"))
    if action_line:
        lines.append(action_line)
    return "\n".join(lines)


def _history_turns(history: Sequence[Mapping[str, str]] | None) -> list[tuple[str, str]]:
    turns: list[tuple[str, str]] = []
    for turn in history or []:
        if not isinstance(turn, Mapping):
            continue
        role = turn.get("role")
        content = turn.get("content")
        if role in ("user", "assistant") and isinstance(content, str) and content.strip():
            turns.append((role, content.strip()))
    return turns


def _user_payload(user_text: str, memory: Mapping[str, Any] | None) -> str:
    """The user-side prompt: memory block (or no-memory note) + this input."""
    text = "" if user_text is None else str(user_text)
    block = build_memory_context(memory) if memory is not None else NO_MEMORY_NOTE
    return f"{block}\n用户说：{text}"


def build_messages(
    user_text: str,
    memory: Mapping[str, Any] | None,
    *,
    history: Sequence[Mapping[str, str]] | None = None,
    context_summary: str = "",
    persona: str = "",
) -> list[dict]:
    """OpenAI-style messages: optional persona system message (0043，非空时
    **永远第一条**，排在摘要与 history 之前), system (memory rules), optional
    summary system message (0042a，仅 ``context_summary`` 非空时插入，位置在
    history 之前、不占 history 名额), optional history, then the user payload.
    ``memory=None`` (MISS fallback) keeps a valid message list and tells the
    model there is no matching memory."""
    messages: list[dict] = []
    persona_text = _clean_str(persona)
    if persona_text:
        messages.append({"role": "system", "content": persona_text})
    messages.append({"role": "system", "content": f"{DEFAULT_SYSTEM_PROMPT}{MEMORY_RULES}"})
    summary = _clean_str(context_summary)
    if summary:
        messages.append({"role": "system", "content": f"{SUMMARY_PREFIX}{summary}"})
    for role, content in _history_turns(history):
        messages.append({"role": role, "content": content})
    messages.append({"role": "user", "content": _user_payload(user_text, memory)})
    return messages


def _fold_history(history: Sequence[Mapping[str, str]] | None) -> list[str]:
    """History rendered as transcript lines for the single-string client path."""
    lines: list[str] = []
    for role, content in _history_turns(history):
        speaker = "用户" if role == "user" else "机器人"
        lines.append(f"{speaker}说：{content}")
    return lines


def clean_reply(text: str) -> str:
    """Strip whitespace, paired quotes, ``回复：``-style prefixes and excess
    newlines; an empty result stays "" (the caller decides the fallback)."""
    if not isinstance(text, str):
        return ""
    result = text.replace("\r\n", "\n").replace("\r", "\n")
    for _ in range(6):  # quotes and prefixes may nest; iterate until stable
        before = result
        result = result.strip()
        for left, right in _QUOTE_PAIRS:
            if len(result) >= 2 and result.startswith(left) and result.endswith(right):
                result = result[1:-1].strip()
                break
        for prefix in _REPLY_PREFIXES:
            if result.startswith(prefix):
                result = result[len(prefix):].strip()
                break
        while "\n\n" in result:
            result = result.replace("\n\n", "\n")
        if result == before:
            break
    return result.strip()


# --- config ----------------------------------------------------------------

def load_reply_config(config: Mapping[str, Any] | None = None, path: str = "config.json") -> dict:
    """Merge the ``llm`` section of config.json over module defaults.

    ``config`` (a full config mapping) takes precedence over reading ``path``.
    A missing section/file/key never raises; a missing ``api_key`` stays ""
    for the caller to judge.  NOTE: the ``thinking`` key is deliberately
    ignored here — :class:`ReplyGenerator` forces ``"disabled"``.
    """
    section: Any = {}
    if isinstance(config, Mapping):
        section = config.get("llm", {})
    else:
        try:
            with open(path, "r", encoding="utf-8") as fh:
                full = json.load(fh)
        except (OSError, json.JSONDecodeError):
            full = {}
        if isinstance(full, dict):
            section = full.get("llm", {})
    if not isinstance(section, dict):
        section = {}

    merged: dict[str, Any] = {
        "base_url": DEFAULT_BASE_URL,
        "api_key": "",
        "model": DEFAULT_MODEL,
        "temperature": DEFAULT_TEMPERATURE,
        "max_tokens": None,
        "system_prompt": DEFAULT_SYSTEM_PROMPT,
        "timeout": DEFAULT_TIMEOUT,
        # 0047：thinking 必须出现在这里才会被 config 覆盖；
        # 空字符串 "" 表示**不发送**该参数（兼容不接受 disabled 的提供方，如火山 Ark / glm）。
        "thinking": "disabled",
    }
    for key, default in merged.items():
        value = section.get(key)
        if value is None:
            continue
        merged[key] = value
    try:
        merged["temperature"] = float(merged["temperature"])
    except (TypeError, ValueError):
        merged["temperature"] = DEFAULT_TEMPERATURE
    try:
        merged["timeout"] = float(merged["timeout"])
    except (TypeError, ValueError):
        merged["timeout"] = DEFAULT_TIMEOUT
    if merged["max_tokens"] is not None:
        try:
            merged["max_tokens"] = int(merged["max_tokens"])
        except (TypeError, ValueError):
            merged["max_tokens"] = None
    return merged


# --- generator ---------------------------------------------------------------

class ReplyGenerator:
    """Memory-hit reply generator: prompt building + streaming + cleanup.

    ``client`` (test double) wins over ``client_factory``, which wins over the
    default :class:`CloudLLM` built from ``config``.  Whatever builds the
    client receives ``thinking="disabled"`` — that is the whole point of this
    module (design §7).
    """

    def __init__(
        self,
        client: Any = None,
        *,
        config: Mapping[str, Any] | None = None,
        client_factory: Any = None,
    ) -> None:
        self._client = client
        self._config = config
        self._client_factory = client_factory
        # 0047：把 llm.thinking 应用到全局（三处 thinking="disabled" 都读它）
        _cfg = load_reply_config(config)
        set_active_thinking(_cfg.get("thinking", "disabled"))
        # 0042b：上下文摘要专用客户端（与回复客户端解耦，见 _ensure_summarizer）
        self._summarizer: Any = None

    def _ensure_client(self) -> Any:
        if self._client is None:
            cfg = load_reply_config(self._config)
            factory = self._client_factory or CloudLLM
            persona = _clean_str(cfg["system_prompt"]) or DEFAULT_SYSTEM_PROMPT
            self._client = factory(
                base_url=cfg["base_url"],
                api_key=cfg["api_key"],
                model=cfg["model"],
                temperature=cfg["temperature"],
                max_tokens=cfg["max_tokens"],
                system_prompt=persona + MEMORY_RULES,
                thinking=_ACTIVE_THINKING,  # 硬约束：普通回复绝不开思考（首字延迟 0.66s vs 6s）
                timeout=cfg["timeout"],
            )
        return self._client

    async def generate(self, user_text: str, memory: Mapping[str, Any] | None = None, *,
                       history: Sequence[Mapping[str, str]] | None = None,
                       context_summary: str = "",
                       persona: str = "") -> str:
        """Stream one reply and return the cleaned text; ``LlmError`` from the
        client propagates untouched (the caller decides about fallbacks).
        ``context_summary``（0042a）非空时作为背景放在 history 之前，不占名额;
        ``persona``（0043）非空时是整个 payload 的**第一行**（客户端自己的
        system_prompt 之外最靠前的人设）。"""
        client = self._ensure_client()
        lines = _fold_history(history)
        summary = _clean_str(context_summary)
        if summary:
            lines.insert(0, f"{SUMMARY_PREFIX}{summary}")
        persona_text = _clean_str(persona)
        if persona_text:
            lines.insert(0, persona_text)  # 人格永远在最前（先插摘要再插人格）
        lines.append(_user_payload(user_text, memory))
        chunks: list[str] = []
        async for delta in client.stream_chat("\n".join(lines)):
            if delta:
                chunks.append(delta)
        return clean_reply("".join(chunks))

    def generate_sync(self, user_text: str, memory: Mapping[str, Any] | None = None, *,
                      history: Sequence[Mapping[str, str]] | None = None,
                      context_summary: str = "",
                      persona: str = "") -> str:
        """Synchronous wrapper: ``asyncio.run`` when no loop is running, else a
        dedicated worker thread with its own loop (never kills the caller's)."""
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(self.generate(user_text, memory=memory, history=history,
                                             context_summary=context_summary, persona=persona))
        outcome: dict[str, Any] = {}

        def _runner() -> None:
            try:
                outcome["value"] = asyncio.run(self.generate(user_text, memory=memory, history=history,
                                                             context_summary=context_summary,
                                                             persona=persona))
            except BaseException as exc:  # noqa: BLE001 - re-raised on the caller thread
                outcome["error"] = exc

        thread = threading.Thread(target=_runner, daemon=True)
        thread.start()
        thread.join()
        if "error" in outcome:
            raise outcome["error"]
        return outcome["value"]

    def generate_with_fallback(self, user_text: str, memory: Mapping[str, Any] | None = None, *,
                               history: Sequence[Mapping[str, str]] | None = None,
                               context_summary: str = "",
                               persona: str = "") -> tuple[str, bool]:
        """Never-fail variant: ``(text, False)`` on success, else
        ``(memory.reply_text or DEFAULT_FALLBACK, True)`` with a WARNING log —
        failures are never silent.  Non-LlmError exceptions still propagate
        (they are bugs, not LLM failures).

        0049：**空返回/请求失败会重试一次**。实测 300 轮里 8% 的回复是兜底话术，
        而 Ark/GLM 的空返回往往只是偶发（下一句就好），重试的性价比极高；
        重试仍失败才退到兜底。非 LlmError 的异常（程序 bug）**不重试**，直接抛。
        """
        for attempt in (1, 2):
            try:
                text = self.generate_sync(user_text, memory=memory, history=history,
                                          context_summary=context_summary, persona=persona)
            except LlmError as exc:
                log.warning("LLM reply failed (attempt %d/2): %s", attempt, exc)
                text = ""
            if text:
                if attempt == 2:
                    log.info("LLM reply succeeded on retry")  # 重试救回来的，便于统计
                return text, False
            if attempt == 1:
                # 0050：重试前**退避**。实测 v2 加了重试后兜底率反而从 8% 升到 13.2%，
                # 因为这些空返回多半来自端点限流/降级，**立即重发等于加倍施压**。
                # 退避 1 秒再做第二次，间隔可配（llm.retry_backoff_sec）。
                log.warning("LLM reply was empty, retrying once after backoff")
                # 0050：**放宽 max_tokens** 再重试。实测最常见的空返回原因是
                # finish_reason="length"——GLM 默认推理，193/200 的预算被推理吃掉，
                # 正文只剩几个 token 甚至为空。同样的预算重试必然同样失败，所以这里放大。
                try:
                    client_obj = self._ensure_client()
                    current = getattr(client_obj, "max_tokens", None)
                    if current:
                        client_obj.max_tokens = max(int(current) * 4, 1500)
                        log.warning("retry with larger max_tokens: %s -> %s",
                                    current, client_obj.max_tokens)
                except Exception:  # noqa: BLE001 - 放宽失败就按原预算重试
                    pass
                try:
                    time.sleep(max(0.0, float((self._config or {}).get("llm", {}).get(
                        "retry_backoff_sec", 1.0
                    ))))
                except Exception:  # noqa: BLE001 - 退避失败就直接重试
                    time.sleep(1.0)
        log.warning("LLM reply was empty after retry, falling back")
        return _fallback_text(memory), True
        return text, False

    # --- 0042b：idle 上下文压缩（滚动摘要的增量合并） -------------------------

    def _ensure_summarizer(self) -> Any:
        """摘要用的普通 LLM（thinking 关闭）。构造时注入了 client（测试替身）就
        直接复用；否则按 llm 配置自建一个**专用**客户端——不复用回复客户端，
        以免把「没有相关记忆时承认」的回复规则带进摘要任务。"""
        if self._client is not None:
            return self._client
        if self._summarizer is None:
            cfg = load_reply_config(self._config)
            self._summarizer = CloudLLM(
                base_url=cfg["base_url"],
                api_key=cfg["api_key"],
                model=cfg["model"],
                temperature=0.3,
                max_tokens=None,
                system_prompt="你是对话摘要器，只输出摘要正文本身，不要解释、不要 Markdown。",
                thinking=_ACTIVE_THINKING,  # 摘要是 idle 期一次性短任务，绝不开思考
                timeout=cfg["timeout"],
            )
        return self._summarizer

    def summarize_context(self, previous_summary: str, turns: Sequence[Mapping[str, Any]], *,
                          max_chars: int = 300, _client: Any = None) -> str:
        """把对话增量合并进已有摘要，返回纯文本摘要；**绝不抛**。

        ``turns`` 是 ``[{"role": "user"|"assistant", "content": str}, ...]``
        （时间正序），每条 content 截断到 120 字。普通 LLM（thinking 关闭）只发
        一次请求；``turns`` 为空不调模型；LLM 失败/超时/空结果一律返回 ""，
        由调用方保持原摘要不动。``_client`` 为测试注入点（与
        :func:`judge_same_intent` 同款约定）。"""
        if not isinstance(turns, (list, tuple)) or not turns:
            return ""
        prompt = build_summary_prompt(previous_summary, turns, max_chars=max_chars)
        client = _client
        if client is None:
            client = self._ensure_summarizer()
        try:
            raw = _run_async_sync(lambda: _collect_stream(client, prompt))
        except Exception as exc:  # noqa: BLE001 - 失败/超时 → 空串，绝不抛
            log.warning("context summarization failed, keeping previous summary: %s", exc)
            return ""
        return clean_reply(str(raw or ""))


def _fallback_text(memory: Mapping[str, Any] | None) -> str:
    # 0040 清理：这里原本**重复定义了两遍**（后者覆盖前者，行为无差异但易误导）。
    if isinstance(memory, Mapping):
        reply_text = _clean_str(memory.get("reply_text"))
        if reply_text:
            return reply_text
    return DEFAULT_FALLBACK


# --- 0039 C：LLM 精排（三层召回的第 3 层） -----------------------------------

def build_judge_prompt(text: str, candidates: Sequence[Mapping[str, Any]]) -> str:
    """精排 prompt：编号候选列表 + 用户原话（纯函数，便于测试断言）。"""
    lines = [f"用户说：「{text}」。下面哪一条记忆和它是同一个意思？只回答编号，都不像就回答 none。"]
    for position, candidate in enumerate(candidates, start=1):
        if not isinstance(candidate, Mapping):
            continue
        title = _clean_str(candidate.get("title")) or "（无）"
        keywords = _memory_keywords(candidate.get("keywords"))
        reply = _clean_str(candidate.get("reply_text"))[:20]
        parts = [f"{position}. 标题：{title}"]
        if keywords:
            parts.append(f"关键词：{keywords}")
        if reply:
            parts.append(f"回复：{reply}")
        lines.append(" | ".join(parts))
    return "\n".join(lines)


async def _collect_stream(client: Any, prompt: str) -> str:
    chunks: list[str] = []
    async for delta in client.stream_chat(prompt):
        if delta:
            chunks.append(delta)
    return "".join(chunks)


def _run_async_sync(coro_factory: Any) -> Any:
    """``asyncio.run`` when no loop is running, else a worker thread with its
    own loop（与 :meth:`ReplyGenerator.generate_sync` 同款模式）."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro_factory())
    outcome: dict[str, Any] = {}

    def _runner() -> None:
        try:
            outcome["value"] = asyncio.run(coro_factory())
        except BaseException as exc:  # noqa: BLE001 - 回调用方线程重抛
            outcome["error"] = exc

    thread = threading.Thread(target=_runner, daemon=True)
    thread.start()
    thread.join()
    if "error" in outcome:
        raise outcome["error"]
    return outcome["value"]


def judge_same_intent(
    text: str,
    candidates: Sequence[Mapping[str, Any]],
    *,
    base_url: str = "",
    api_key: str = "",
    model: str = "",
    timeout: float = 8.0,
    _client: Any = None,
) -> dict[str, Any]:
    """0039 C：LLM 精排——在初筛候选里挑与输入同义的一条；**绝不抛**。

    用普通 LLM（thinking 关闭）发一次短请求；候选列表为空不调模型。
    返回 ``{"index": int | None, "raw": "<模型原话前 50 字>"}``：
    回答编号且落在候选范围内 → index 指向该候选（0 起）；回答 none / 乱码 /
    超时 / 异常 → index=None。``_client`` 为测试注入点（duck-typed 流式客户端）。"""
    if not candidates:
        return {"index": None, "raw": ""}
    prompt = build_judge_prompt(text, candidates)
    client = _client
    if client is None:
        client = CloudLLM(
            base_url=base_url or DEFAULT_BASE_URL,
            api_key=api_key,
            model=model or DEFAULT_MODEL,
            temperature=0.0,
            max_tokens=None,
            # 0039 实测对比（每例 4 次）：旧的「都不像就只回答 none」把模型推得太保守，
            # 「往前挪一点」4/4 误判为 none（而「往前走两步」却能判对）；
            # 换成下面这版后 5 个用例 4/4 全部正确且稳定：
            #   往前挪一点/往前走两步/向前移动一下 → 0（命中）；今天天气怎么样/讲个笑话 → none。
            system_prompt=(
                "你是意图判别器。只要用户的话和某条记忆要求机器人做同一件事，就算同一条——"
                "措辞、程度、快慢的差别都忽略（例如「往前走」「往前挪一点」「向前移动」是同一件事）。"
                "只回答编号（如 1）；确实没有任何一条在做同一件事时，才回答 none。"
            ),
            thinking=_ACTIVE_THINKING,  # 精排要快（1~2s），绝不开思考
            timeout=timeout,
        )
    try:
        raw = _run_async_sync(lambda: _collect_stream(client, prompt))
    except Exception:  # noqa: BLE001 - 超时/网络异常 → 判不出，绝不抛
        return {"index": None, "raw": ""}
    raw_text = str(raw or "").strip()
    head = raw_text[:50]
    if "none" in raw_text.lower() or "都不像" in raw_text:
        return {"index": None, "raw": head}
    match = re.search(r"\d+", raw_text)
    if match:
        index = int(match.group()) - 1
        if 0 <= index < len(candidates):
            return {"index": index, "raw": head}
    return {"index": None, "raw": head}


# --- 0042b：idle 上下文压缩（summarize_context 的纯 prompt 构造） -------------

_SUMMARY_TURN_MAX_CHARS = 120  # 新增对话每条截断长度（简报 §A）


def build_summary_prompt(previous_summary: Any, turns: Sequence[Mapping[str, Any]], *,
                         max_chars: int = 300) -> str:
    """摘要合并 prompt（纯函数，便于测试断言）：合并要求（含 ``max_chars`` 上限
    与「只输出摘要正文」约束）+ 已有摘要（空则标「暂无」）+ 新增对话
    （每条截断到 120 字；非 user/assistant 或空内容的行跳过）。"""
    old = _clean_str(previous_summary)
    lines = [
        "把下面的对话增量合并进已有摘要。要求："
        f"不超过 {max_chars} 个汉字；保留人物、偏好、约定过的动作、未完成事项；"
        "不要复述寒暄；只输出摘要正文，不要解释、不要 Markdown。",
        f"已有摘要：{old or '（暂无）'}",
        "新增对话：",
    ]
    for turn in turns or []:
        if not isinstance(turn, Mapping):
            continue
        role = turn.get("role")
        content = turn.get("content")
        if role not in ("user", "assistant") or not isinstance(content, str):
            continue
        content = content.strip()
        if not content:
            continue
        speaker = "用户" if role == "user" else "机器人"
        lines.append(f"{speaker}说：{content[:_SUMMARY_TURN_MAX_CHARS]}")
    return "\n".join(lines)
