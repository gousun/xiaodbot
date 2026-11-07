"""Cloud LLM adapter: OpenAI-compatible ``POST /chat/completions`` (S2.7).

Prefers the ``openai`` package when installed; otherwise falls back to a
stdlib ``urllib`` SSE client.  Both paths lazy-import at call time so the
bridge can start without any LLM dependency installed.

Streaming interface used by :class:`session.DeviceSession`:

    async for delta in llm(text):
        ...
"""

from __future__ import annotations

import json
import logging
import contextvars
import threading
import time
from collections import deque
from contextlib import contextmanager
import urllib.error
import urllib.request
from typing import Any, AsyncIterator, Optional

log = logging.getLogger("xiaozhi.llm")


class LlmError(RuntimeError):
    """Raised when the LLM request fails or dependencies are missing."""


# 0048：token 用量累加器（进程级）。
# 回复走 CloudLLM（流式）、agent 走 AgentLLMClient（非流式），两者都往这里累加，
# 这样一次长程对话的总消耗可以一次性读出来。任何异常都不影响主链路。
USAGE_TOTALS: dict[str, int] = {
    "calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0,
}
_METRICS_LOCK = threading.Lock()
# Recent provider attempts contain only provider/status/timing metadata. Keep the
# buffer bounded so long-running robot processes do not accumulate indefinitely.
_MAX_PROVIDER_ATTEMPTS = 500
PROVIDER_ATTEMPTS = deque(maxlen=_MAX_PROVIDER_ATTEMPTS)
_TURN_USAGE: contextvars.ContextVar[dict[str, int] | None] = contextvars.ContextVar("llm_turn_usage", default=None)


@contextmanager
def track_turn_usage():
    # Timing fields describe the last provider attempt in this turn, not turn wall time.
    usage = {"calls": 0, "provider_attempts": 0, "provider_successes": 0,
             "provider_failures": 0, "provider_usage_known": 0,
             "provider_usage_unknown": 0, "provider_local_failures": 0,
             "last_provider_first_content_ms": None, "last_provider_duration_ms": None}
    token = _TURN_USAGE.set(usage)
    try:
        yield usage
    finally:
        _TURN_USAGE.reset(token)


def record_usage(usage: Any) -> None:
    """累加一次 LLM 调用的 token 用量（dict 或 SDK 对象都支持）。"""
    try:
        if usage is None:
            return
        turn_usage = _TURN_USAGE.get()
        with _METRICS_LOCK:
            USAGE_TOTALS["calls"] += 1
            if turn_usage is not None:
                turn_usage["calls"] += 1
            for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
                value = usage.get(key) if isinstance(usage, dict) else getattr(usage, key, None)
                if isinstance(value, int):
                    USAGE_TOTALS[key] += value
                    if turn_usage is not None:
                        turn_usage[key] = turn_usage.get(key, 0) + value
    except Exception:  # noqa: BLE001 - 统计绝不能影响对话
        pass


def start_provider_attempt(transport: str) -> dict[str, Any]:
    """Create an in-memory attempt token immediately before dispatching a request."""
    return {"transport": transport, "started": time.monotonic(), "response_headers_ms": None,
            "first_content_ms": None, "http_status": None, "usage_known": False,
            "usage_partial": {}, "response_received": False, "finished": False}


def mark_response_headers(attempt: dict[str, Any], status: int | None = None) -> None:
    attempt["response_received"] = True
    attempt["response_headers_ms"] = max(0, round((time.monotonic() - attempt["started"]) * 1000))
    attempt["http_status"] = status


def mark_first_content(attempt: dict[str, Any]) -> None:
    if attempt["first_content_ms"] is None:
        attempt["first_content_ms"] = max(0, round((time.monotonic() - attempt["started"]) * 1000))


def observe_provider_usage(attempt: dict[str, Any], usage: Any) -> bool:
    """Retain numeric partials; return true once for the first complete token record."""
    if attempt["usage_known"]:
        return False
    try:
        keys = ("prompt_tokens", "completion_tokens", "total_tokens")
        values = {key: usage.get(key) if isinstance(usage, dict) else getattr(usage, key, None)
                  for key in keys}
        attempt["usage_partial"].update({key: value for key, value in values.items()
                                         if isinstance(value, int) and not isinstance(value, bool)})
        if all(isinstance(value, int) and not isinstance(value, bool) for value in values.values()):
            attempt["usage_known"] = True
            return True
    except Exception:
        pass
    return False


def finish_provider_attempt(attempt: dict[str, Any], outcome: str) -> None:
    """Record safe metadata once; never retain request, response, or credential data."""
    try:
        if attempt.get("finished"):
            return
        attempt["finished"] = True
        row = {"transport": attempt["transport"], "outcome": outcome,
               "usage_state": "known" if attempt["usage_known"] else "unknown",
               "usage_partial": dict(attempt["usage_partial"]) if not attempt["usage_known"] else {},
               "http_status": attempt["http_status"],
               "response_headers_ms": attempt["response_headers_ms"],
               "first_content_ms": attempt["first_content_ms"],
               "duration_ms": max(0, round((time.monotonic() - attempt["started"]) * 1000))}
        turn_usage = _TURN_USAGE.get()
        with _METRICS_LOCK:
            PROVIDER_ATTEMPTS.append(row)
            if turn_usage is not None:
                if outcome == "local_failure":
                    turn_usage["provider_local_failures"] += 1
                else:
                    turn_usage["provider_attempts"] += 1
                    turn_usage["provider_successes" if outcome == "success" else "provider_failures"] += 1
                    turn_usage["provider_usage_known" if attempt["usage_known"] else "provider_usage_unknown"] += 1
                turn_usage["last_provider_first_content_ms"] = row["first_content_ms"]
                turn_usage["last_provider_duration_ms"] = row["duration_ms"]
    except Exception:  # noqa: BLE001 - metrics must never break the request
        pass


# 0050：最近一次流式调用的 finish_reason（诊断截断用）
LAST_FINISH_REASON: str = ""


def reset_usage() -> None:
    with _METRICS_LOCK:
        for key in USAGE_TOTALS:
            USAGE_TOTALS[key] = 0
        PROVIDER_ATTEMPTS.clear()


class CloudLLM:
    """OpenAI-compatible chat completions client."""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        model: str,
        temperature: float = 0.7,
        max_tokens: Optional[int] = None,
        system_prompt: Optional[str] = None,
        thinking: Optional[str] = None,  # "disabled" / "enabled" / None
        timeout: float = 60.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.temperature = temperature
        self.max_tokens = max_tokens
        self.system_prompt = system_prompt
        self.thinking = thinking
        self.timeout = timeout

    # ----------------------------------------------------------------- public
    async def stream_chat(self, user_text: str, *, max_tokens: int | None = None) -> AsyncIterator[str]:
        """Yield content deltas for one user turn."""
        token_budget = self.max_tokens if max_tokens is None else max_tokens
        messages = []
        if self.system_prompt:
            messages.append({"role": "system", "content": self.system_prompt})
        messages.append({"role": "user", "content": user_text})

        try:
            from openai import AsyncOpenAI
        except ImportError:
            async for delta in self._stream_urllib(messages, max_tokens=token_budget):
                yield delta
            return

        client = AsyncOpenAI(
            base_url=self.base_url or None,
            api_key=self.api_key,
            timeout=self.timeout,
            max_retries=0,
        )
        kwargs: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": self.temperature,
            "stream": True,
        }
        if token_budget is not None:
            kwargs["max_tokens"] = token_budget
        if self.thinking:
            # 豆包 seed 系列：思考会让首个 content 延迟数秒（实测 6s -> 0.66s）
            kwargs["extra_body"] = {"thinking": {"type": self.thinking}}
        # 0048：请求返回 token 用量（流式下最后一个 chunk 带 usage）。
        # 不支持的提供方会忽略该参数，不影响调用。
        kwargs["stream_options"] = {"include_usage": True}
        attempt = start_provider_attempt("openai_sdk")
        try:
            stream = await client.chat.completions.create(**kwargs)
            attempt["response_received"] = True
            try:
                attempt["http_status"] = getattr(getattr(stream, "response", None), "status_code", None)
            except Exception:
                pass
            async for chunk in stream:
                usage = getattr(chunk, "usage", None)
                if usage is not None and observe_provider_usage(attempt, usage):
                    record_usage(usage)
                if not chunk.choices:
                    continue
                # 0050：记录结束原因——"length" 说明被 max_tokens 截断
                # （GLM 默认会推理，推理 token 会把正文预算吃光，正文即为空）。
                try:
                    global LAST_FINISH_REASON
                    fr = getattr(chunk.choices[0], "finish_reason", None)
                    if fr:
                        LAST_FINISH_REASON = fr
                except Exception:  # noqa: BLE001
                    pass
                delta = chunk.choices[0].delta
                text = getattr(delta, "content", None)
                if text:
                    mark_first_content(attempt)
                    yield text
            finish_provider_attempt(attempt, "success")
        except ImportError as exc:  # pragma: no cover
            raise LlmError(
                "openai package is not installed. Install it with: pip install openai"
            ) from exc
        except TypeError as exc:
            finish_provider_attempt(attempt, "failure" if attempt["response_received"] else "local_failure")
            raise LlmError(f"LLM request failed: {exc}") from exc
        except Exception as exc:  # noqa: BLE001
            finish_provider_attempt(attempt, "failure")
            raise LlmError(f"LLM request failed: {exc}") from exc
        finally:
            if not attempt["finished"]:
                finish_provider_attempt(attempt, "failure")

    # called by session as ``llm(text)``
    def __call__(self, user_text: str) -> AsyncIterator[str]:
        return self.stream_chat(user_text)

    # --------------------------------------------------------------- urllib
    def _stream_urllib(self, messages: list, *, max_tokens: int | None = None) -> AsyncIterator[str]:
        """Stdlib fallback: stream SSE from /chat/completions."""
        # implemented as async generator below
        return self._stream_urllib_gen(messages, max_tokens=max_tokens)

    async def _stream_urllib_gen(self, messages: list, *, max_tokens: int | None = None) -> AsyncIterator[str]:
        url = self.base_url + "/chat/completions"
        body: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": self.temperature,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        if max_tokens is not None:
            body["max_tokens"] = max_tokens
        if self.thinking:
            body["thinking"] = {"type": self.thinking}
        req = urllib.request.Request(
            url,
            data=json.dumps(body).encode("utf-8"),
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.api_key}",
                "Accept": "text/event-stream",
            },
        )
        attempt = start_provider_attempt("urllib")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                mark_response_headers(attempt, getattr(resp, "status", None))
                for raw in resp:
                    line = raw.decode("utf-8", errors="replace").strip()
                    if not line or not line.startswith("data:"):
                        continue
                    payload = line[len("data:") :].strip()
                    if payload == "[DONE]":
                        break
                    try:
                        obj = json.loads(payload)
                    except json.JSONDecodeError:
                        continue
                    usage = obj.get("usage")
                    if usage is not None and observe_provider_usage(attempt, usage):
                        record_usage(usage)
                    choices = obj.get("choices") or []
                    if not choices:
                        continue
                    try:
                        global LAST_FINISH_REASON
                        finish_reason = choices[0].get("finish_reason")
                        if finish_reason:
                            LAST_FINISH_REASON = finish_reason
                    except (AttributeError, IndexError, TypeError):
                        pass
                    delta = (choices[0].get("delta") or {}).get("content")
                    if delta:
                        mark_first_content(attempt)
                        yield delta
            finish_provider_attempt(attempt, "success")
        except urllib.error.HTTPError as exc:
            mark_response_headers(attempt, exc.code)
            finish_provider_attempt(attempt, "failure")
            detail = ""
            try:
                detail = exc.read().decode("utf-8", errors="replace")
            except Exception:  # noqa: BLE001
                pass
            raise LlmError(f"LLM HTTP {exc.code}: {detail or exc.reason}") from exc
        except TypeError as exc:
            finish_provider_attempt(attempt, "failure" if attempt["response_headers_ms"] is not None else "local_failure")
            raise LlmError(f"LLM request failed: {exc}") from exc
        except Exception as exc:  # noqa: BLE001
            finish_provider_attempt(attempt, "failure")
            raise LlmError(f"LLM request failed: {exc}") from exc
        finally:
            if not attempt["finished"]:
                finish_provider_attempt(attempt, "failure")
