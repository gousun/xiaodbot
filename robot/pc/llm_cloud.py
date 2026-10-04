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
import urllib.error
import urllib.request
from typing import Any, AsyncIterator, Optional

log = logging.getLogger("xiaozhi.llm")


class LlmError(RuntimeError):
    """Raised when the LLM request fails or dependencies are missing."""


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
    async def stream_chat(self, user_text: str) -> AsyncIterator[str]:
        """Yield content deltas for one user turn."""
        messages = []
        if self.system_prompt:
            messages.append({"role": "system", "content": self.system_prompt})
        messages.append({"role": "user", "content": user_text})

        try:
            from openai import AsyncOpenAI
        except ImportError:
            async for delta in self._stream_urllib(messages):
                yield delta
            return

        client = AsyncOpenAI(
            base_url=self.base_url or None,
            api_key=self.api_key,
            timeout=self.timeout,
        )
        kwargs: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": self.temperature,
            "stream": True,
        }
        if self.max_tokens is not None:
            kwargs["max_tokens"] = self.max_tokens
        if self.thinking:
            # 豆包 seed 系列：思考会让首个 content 延迟数秒（实测 6s -> 0.66s）
            kwargs["extra_body"] = {"thinking": {"type": self.thinking}}
        try:
            stream = await client.chat.completions.create(**kwargs)
            async for chunk in stream:
                if not chunk.choices:
                    continue
                delta = chunk.choices[0].delta
                text = getattr(delta, "content", None)
                if text:
                    yield text
        except ImportError as exc:  # pragma: no cover
            raise LlmError(
                "openai package is not installed. Install it with: pip install openai"
            ) from exc
        except Exception as exc:  # noqa: BLE001
            raise LlmError(f"LLM request failed: {exc}") from exc

    # called by session as ``llm(text)``
    def __call__(self, user_text: str) -> AsyncIterator[str]:
        return self.stream_chat(user_text)

    # --------------------------------------------------------------- urllib
    def _stream_urllib(self, messages: list) -> AsyncIterator[str]:
        """Stdlib fallback: stream SSE from /chat/completions."""
        # implemented as async generator below
        return self._stream_urllib_gen(messages)

    async def _stream_urllib_gen(self, messages: list) -> AsyncIterator[str]:
        url = self.base_url + "/chat/completions"
        body: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": self.temperature,
            "stream": True,
        }
        if self.max_tokens is not None:
            body["max_tokens"] = self.max_tokens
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
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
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
                    choices = obj.get("choices") or []
                    if not choices:
                        continue
                    delta = (choices[0].get("delta") or {}).get("content")
                    if delta:
                        yield delta
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", errors="replace")
            except Exception:  # noqa: BLE001
                pass
            raise LlmError(f"LLM HTTP {exc.code}: {detail or exc.reason}") from exc
        except Exception as exc:  # noqa: BLE001
            raise LlmError(f"LLM request failed: {exc}") from exc
