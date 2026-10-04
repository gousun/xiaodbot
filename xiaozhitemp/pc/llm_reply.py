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
import threading
from typing import Any, Mapping, Sequence

from llm_cloud import CloudLLM, LlmError

log = logging.getLogger("xiaozhi.llm_reply")

DEFAULT_BASE_URL = "https://ark.cn-beijing.volces.com/api/v3"
DEFAULT_MODEL = "doubao-seed-2-1-lite-260915"
DEFAULT_TEMPERATURE = 0.7
DEFAULT_TIMEOUT = 60.0
DEFAULT_SYSTEM_PROMPT = "你是桌面机器人小 S 的语音大脑，亲切自然。回答简短口语化，通常 50 字以内。"
MEMORY_RULES = "回答只依据用户消息中给出的【记忆块】，不要编造记忆里没有的信息；没有相关记忆时自然承认并简短回应。"
NO_MEMORY_NOTE = "（没有相关记忆）"

DEFAULT_FALLBACK = "抱歉，这一下我没答上来，等我学一学再回答你。"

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


def _satisfaction_line(value: Any) -> str:
    if value is None:
        return ""
    if value is True or value == 1:
        return "满意度：满意"
    if value is False or value == 0:
        return "满意度：不满意"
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
    notes = _clean_str(memory.get("notes"))
    if notes:
        lines.append(f"备注：{notes}")
    action_line = _action_line(memory.get("action"))
    if action_line:
        lines.append(action_line)
    satisfaction_line = _satisfaction_line(memory.get("satisfaction"))
    if satisfaction_line:
        lines.append(satisfaction_line)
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
) -> list[dict]:
    """OpenAI-style messages: system (persona + memory rules), optional
    history, then the user payload.  ``memory=None`` (MISS fallback) keeps a
    valid message list and tells the model there is no matching memory."""
    messages: list[dict] = [{"role": "system", "content": f"{DEFAULT_SYSTEM_PROMPT}{MEMORY_RULES}"}]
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
                thinking="disabled",  # 硬约束：普通回复绝不开思考（首字延迟 0.66s vs 6s）
                timeout=cfg["timeout"],
            )
        return self._client

    async def generate(self, user_text: str, memory: Mapping[str, Any] | None = None, *,
                       history: Sequence[Mapping[str, str]] | None = None) -> str:
        """Stream one reply and return the cleaned text; ``LlmError`` from the
        client propagates untouched (the caller decides about fallbacks)."""
        client = self._ensure_client()
        lines = _fold_history(history)
        lines.append(_user_payload(user_text, memory))
        chunks: list[str] = []
        async for delta in client.stream_chat("\n".join(lines)):
            if delta:
                chunks.append(delta)
        return clean_reply("".join(chunks))

    def generate_sync(self, user_text: str, memory: Mapping[str, Any] | None = None, *,
                      history: Sequence[Mapping[str, str]] | None = None) -> str:
        """Synchronous wrapper: ``asyncio.run`` when no loop is running, else a
        dedicated worker thread with its own loop (never kills the caller's)."""
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(self.generate(user_text, memory=memory, history=history))
        outcome: dict[str, Any] = {}

        def _runner() -> None:
            try:
                outcome["value"] = asyncio.run(self.generate(user_text, memory=memory, history=history))
            except BaseException as exc:  # noqa: BLE001 - re-raised on the caller thread
                outcome["error"] = exc

        thread = threading.Thread(target=_runner, daemon=True)
        thread.start()
        thread.join()
        if "error" in outcome:
            raise outcome["error"]
        return outcome["value"]

    def generate_with_fallback(self, user_text: str, memory: Mapping[str, Any] | None = None, *,
                               history: Sequence[Mapping[str, str]] | None = None) -> tuple[str, bool]:
        """Never-fail variant: ``(text, False)`` on success, else
        ``(memory.reply_text or DEFAULT_FALLBACK, True)`` with a WARNING log —
        failures are never silent.  Non-LlmError exceptions still propagate
        (they are bugs, not LLM failures)."""
        try:
            text = self.generate_sync(user_text, memory=memory, history=history)
        except LlmError as exc:
            log.warning("LLM reply failed, falling back: %s", exc)
            return _fallback_text(memory), True
        if not text:
            log.warning("LLM reply was empty, falling back")
            return _fallback_text(memory), True
        return text, False


def _fallback_text(memory: Mapping[str, Any] | None) -> str:
    if isinstance(memory, Mapping):
        reply_text = _clean_str(memory.get("reply_text"))
        if reply_text:
            return reply_text
    return DEFAULT_FALLBACK
