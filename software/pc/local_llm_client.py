"""Cancellable local HTTP completion client for llama.cpp / OpenAI-compatible APIs.

Production client for the robot's local text model.  Designed for strict
local-only operation with bounded tokens, deadline enforcement and true socket
cancellation when a foreground user action arrives.

Defaults: ``http://127.0.0.1:8081/v1`` , model ``xiaod-action``.

Security constraints:
* Only loopback URLs (127.0.0.1 / localhost / ::1) are accepted.
* Response size is capped; excess is truncated.
* ``cancel_event`` or ``deadline`` closes the socket immediately.

Tests use a self-built fake SSE server on a random loopback port; the real
8081 endpoint is never contacted in tests.
"""

from __future__ import annotations

import http.client
import json
import math
import re
import socket
import threading
import time
from typing import Any, Callable, Iterator
from urllib.parse import urlparse

__all__ = ["LocalLLMClient", "LLMCancelled", "LLMTimeout", "LLMError", "create_completion_fn"]


class LLMCancelled(Exception):
    """Generation was cancelled by caller (foreground action / close)."""


class LLMTimeout(Exception):
    """Deadline exceeded before completion."""


class LLMError(Exception):
    """Transport or protocol error."""


class _RequestState:
    """Resources owned by one in-flight HTTP request."""

    def __init__(self, conn: http.client.HTTPConnection, cancel_event: Any) -> None:
        self.conn = conn
        self.cancel_event = cancel_event
        self.abort = threading.Event()
        self.watchdog_stop = threading.Event()
        self.response: http.client.HTTPResponse | None = None

    def socket(self) -> Any:
        if self.response is not None:
            try:
                fp = self.response.fp
                sock = getattr(fp, "_sock", None)
                if sock is None:
                    sock = fp.raw._sock
                if sock is not None:
                    return sock
            except (AttributeError, OSError):
                pass
        return self.conn.sock


class _UnbufferedHTTPResponse(http.client.HTTPResponse):
    """Use an unbuffered file for headers so the body socket has no read-ahead."""

    def __init__(self, sock: Any, *args: Any, **kwargs: Any) -> None:
        super().__init__(sock, *args, **kwargs)
        if self.fp is not None:
            self.fp.close()
        self.fp = sock.makefile("rb", buffering=0)


class _ChunkedDecoder:
    """Small incremental decoder for HTTP chunked response bodies."""

    def __init__(self, *, max_line_bytes: int, max_trailer_bytes: int,
                 max_chunk_bytes: int) -> None:
        self.buffer = bytearray()
        self.remaining: int | None = None
        self.trailers = False
        self.done = False
        self.max_line_bytes = max_line_bytes
        self.max_trailer_bytes = max_trailer_bytes
        self.max_chunk_bytes = max_chunk_bytes
        self.trailer_bytes = 0

    def feed(self, data: bytes) -> bytes:
        if self.done:
            return b""
        self.buffer.extend(data)
        out = bytearray()
        while True:
            if self.trailers:
                end = self.buffer.find(b"\r\n")
                if end < 0:
                    if len(self.buffer) > self.max_line_bytes or (
                        self.trailer_bytes + len(self.buffer) > self.max_trailer_bytes
                    ):
                        raise LLMError("chunk_trailer_too_large")
                    return bytes(out)
                if end > self.max_line_bytes:
                    raise LLMError("chunk_trailer_too_large")
                line = bytes(self.buffer[:end])
                del self.buffer[:end + 2]
                self.trailer_bytes += end + 2
                if self.trailer_bytes > self.max_trailer_bytes:
                    raise LLMError("chunk_trailer_too_large")
                if not line:
                    self.done = True
                    return bytes(out)
                continue
            if self.remaining is None:
                end = self.buffer.find(b"\r\n")
                if end < 0:
                    if len(self.buffer) > self.max_line_bytes:
                        raise LLMError("chunk_size_line_too_large")
                    return bytes(out)
                if end > self.max_line_bytes:
                    raise LLMError("chunk_size_line_too_large")
                size_line = bytes(self.buffer[:end]).split(b";", 1)[0].strip()
                del self.buffer[:end + 2]
                try:
                    size = int(size_line, 16)
                except ValueError:
                    raise LLMError("invalid_chunked_response") from None
                if size < 0:
                    raise LLMError("invalid_chunked_response")
                if size > self.max_chunk_bytes:
                    raise LLMError("chunk_too_large")
                if size == 0:
                    self.trailers = True
                    continue
                self.remaining = size
            if self.remaining is not None:
                take = min(self.remaining, len(self.buffer))
                if take:
                    out.extend(self.buffer[:take])
                    del self.buffer[:take]
                    self.remaining -= take
                if self.remaining:
                    return bytes(out)
                if len(self.buffer) < 2:
                    return bytes(out)
                if self.buffer[:2] != b"\r\n":
                    raise LLMError("invalid_chunked_response")
                del self.buffer[:2]
                self.remaining = None


def _positive_max_tokens(value: Any) -> int:
    """Validate one positive integer token limit with fixed error codes."""
    if isinstance(value, bool):
        raise LLMError("invalid_max_tokens:bool")
    if isinstance(value, int):
        tokens = value
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise LLMError("invalid_max_tokens:non_finite")
        if not value.is_integer():
            raise LLMError("invalid_max_tokens:float")
        tokens = int(value)
    else:
        raise LLMError("invalid_max_tokens:type")
    if tokens <= 0:
        raise LLMError("invalid_max_tokens:non_positive")
    return tokens


_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "[::1]"})


def _validate_local_url(url: str) -> tuple[str, int, str]:
    """Return (host, port, path) if *url* is a strict loopback URL."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise LLMError("unsupported_scheme:%s" % parsed.scheme)
    host = parsed.hostname or ""
    if host not in _LOOPBACK_HOSTS:
        raise LLMError("non_loopback_host:%s" % host)
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    path = parsed.path or "/"
    if parsed.query:
        path += "?" + parsed.query
    return host, port, path


class LocalLLMClient:
    """Thread-safe, cancellable SSE/stream client for a local LLM endpoint."""

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:8081/v1",
        *,
        model: str = "xiaod-action",
        api_key: str = "",
        api_mode: str = "completion",
        max_tokens: int = 512,
        max_response_chars: int = 32_000,
        connect_timeout: float = 3.0,
        read_timeout: float = 30.0,
    ) -> None:
        self._host, self._port, self._base_path = _validate_local_url(base_url)
        if api_mode not in ("completion", "chat"):
            raise LLMError("invalid_api_mode")
        self._model = model
        self._api_key = api_key
        self._api_mode = api_mode
        self._max_tokens = _positive_max_tokens(max_tokens)
        self._max_response_chars = max(64, int(max_response_chars))
        self._max_response_bytes = min(4 * 1024 * 1024,
                                       self._max_response_chars * 8 + 64 * 1024)
        self._max_sse_line_bytes = min(256 * 1024,
                                       max(16 * 1024, self._max_response_chars * 4 + 4096))
        self._max_chunk_metadata_bytes = 1024
        self._max_chunk_trailer_bytes = 16 * 1024
        self._connect_timeout = float(connect_timeout)
        self._read_timeout = float(read_timeout)
        self._active_requests: set[_RequestState] = set()
        self._lock = threading.Lock()

    @property
    def base_url(self) -> str:
        scheme = "https" if self._port == 443 else "http"
        return "%s://%s:%d%s" % (scheme, self._host, self._port, self._base_path)

    def complete(
        self,
        prompt: str,
        *,
        max_tokens: int | None = None,
        cancel_event: Any = None,
        deadline: float | None = None,
        temperature: float = 0.1,
        stop: list[str] | None = None,
    ) -> str:
        """Blocking completion with true socket cancellation.

        Deadline and cancel_event cover the **entire** request lifecycle:
        connect, request send, header wait, and body read.  When no deadline
        is given, a finite total budget (``read_timeout``) is enforced.

        Raises :class:`LLMCancelled` on cancel, :class:`LLMTimeout` on deadline,
        :class:`LLMError` on transport/protocol failure.
        """
        if cancel_event is not None and cancel_event.is_set():
            raise LLMCancelled("cancelled_before_start")

        # Validate max_tokens: must be positive int (not bool/0/negative/NaN)
        tokens = self._validate_max_tokens(max_tokens)

        # Effective deadline: explicit deadline or finite total budget
        if deadline is not None:
            effective_deadline = deadline
        else:
            effective_deadline = time.monotonic() + self._read_timeout

        if time.monotonic() >= effective_deadline:
            raise LLMTimeout("deadline_before_start")

        if self._api_mode == "chat":
            payload = {
                "model": self._model,
                "messages": [{"role": "user", "content": prompt}],
                "max_tokens": tokens,
                "temperature": temperature,
                "stream": True,
                "response_format": {"type": "json_object"},
                "chat_template_kwargs": {"enable_thinking": False},
            }
            endpoint = "/chat/completions"
        else:
            payload = {
                "model": self._model,
                "prompt": prompt,
                "max_tokens": tokens,
                "temperature": temperature,
                "stream": True,
            }
            endpoint = "/completions"
        if stop:
            payload["stop"] = stop[:4]

        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        url_path = self._base_path.rstrip("/") + endpoint

        # Compute connect timeout from remaining deadline
        remaining = effective_deadline - time.monotonic()
        connect_timeout = max(0.05, min(self._connect_timeout, remaining))

        conn = http.client.HTTPConnection(
            self._host, self._port, timeout=connect_timeout,
        )
        conn.response_class = _UnbufferedHTTPResponse
        headers = {
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
        }
        if self._api_key:
            headers["Authorization"] = "Bearer " + self._api_key

        request = _RequestState(conn, cancel_event)
        with self._lock:
            self._active_requests.add(request)
        watchdog = threading.Thread(
            target=self._cancel_watchdog,
            args=(request,),
            daemon=True,
        )
        watchdog.start()

        try:
            # --- request send phase (covered by deadline/cancel) ---
            if request.abort.is_set() or (cancel_event is not None and cancel_event.is_set()):
                raise LLMCancelled("cancelled_before_request")
            remaining = effective_deadline - time.monotonic()
            if remaining <= 0:
                raise LLMTimeout("deadline_before_request")
            self._set_timeout(request, min(self._connect_timeout, remaining))
            conn.request("POST", url_path, body=body, headers=headers)

            # --- header wait phase (covered by deadline/cancel) ---
            if request.abort.is_set() or (cancel_event is not None and cancel_event.is_set()):
                raise LLMCancelled("cancelled_before_response")
            remaining = effective_deadline - time.monotonic()
            if remaining <= 0:
                raise LLMTimeout("deadline_before_response")
            self._set_timeout(request, min(self._connect_timeout, remaining))
            resp = conn.getresponse()
            request.response = resp
            if request.abort.is_set():
                raise LLMCancelled("cancelled_during_headers")
            if resp.status != 200:
                err_body = resp.read(2048).decode("utf-8", "replace")
                raise LLMError("http_%d:%s" % (resp.status, err_body[:200]))

            # --- body read phase ---
            return self._read_stream(resp, request=request,
                                     deadline=effective_deadline)
        except (socket.timeout, TimeoutError) as exc:
            if request.abort.is_set() or (cancel_event is not None and cancel_event.is_set()):
                raise LLMCancelled("cancelled_during_timeout") from exc
            raise LLMTimeout("timeout") from exc
        except (LLMCancelled, LLMTimeout, LLMError):
            raise
        except Exception as exc:  # noqa: BLE001
            if request.abort.is_set() or (cancel_event is not None and cancel_event.is_set()):
                raise LLMCancelled("cancelled_during_error") from exc
            raise LLMError("transport:%s" % type(exc).__name__) from exc
        finally:
            request.watchdog_stop.set()
            with self._lock:
                self._active_requests.discard(request)
            self._close_request_resources(request)

    def _cancel_watchdog(self, request: _RequestState) -> None:
        """Shutdown this request's socket when cancellation/close is requested."""
        while not request.watchdog_stop.is_set():
            if request.abort.is_set() or (
                request.cancel_event is not None and request.cancel_event.is_set()
            ):
                request.abort.set()
                self._force_close(request)
                return
            request.watchdog_stop.wait(0.02)

    def _validate_max_tokens(self, max_tokens: Any) -> int:
        """Validate and clamp max_tokens: must be a positive integer."""
        if max_tokens is None:
            return self._max_tokens
        return min(_positive_max_tokens(max_tokens), self._max_tokens)

    def _read_stream(
        self,
        resp: Any,
        *,
        request: _RequestState,
        deadline: float,
    ) -> str:
        """Read raw HTTP body bytes, decode framing, then assemble SSE lines.

        The body path uses socket recv timeouts and its own bounded buffers;
        it never retries a timed-out BufferedReader operation.
        """
        chunks: list[str] = []
        total_chars = 0
        line_buffer = bytearray()
        raw_sock = request.socket()
        if raw_sock is None:
            raise LLMError("response_socket_missing")
        chunked = bool(getattr(resp, "chunked", False))
        decoder = (
            _ChunkedDecoder(
                max_line_bytes=self._max_chunk_metadata_bytes,
                max_trailer_bytes=self._max_chunk_trailer_bytes,
                max_chunk_bytes=self._max_response_bytes,
            ) if chunked else None
        )
        content_length = getattr(resp, "length", None)
        if content_length is not None and content_length > self._max_response_bytes:
            raise LLMError("response_too_large")
        body_bytes = 0
        raw_response_bytes = 0
        idle_deadline = time.monotonic() + self._read_timeout

        def consume_line(raw_line: bytes) -> bool:
            nonlocal total_chars
            line = raw_line.rstrip(b"\r").decode("utf-8", "replace").strip()
            if not line:
                return False
            if line.startswith("data: "):
                data = line[6:]
            elif line.startswith("data:"):
                data = line[5:]
            else:
                return False
            if data.strip() == "[DONE]":
                return True
            try:
                obj = json.loads(data)
            except (json.JSONDecodeError, ValueError):
                return False
            choices = obj.get("choices")
            if isinstance(choices, list) and choices:
                choice = choices[0]
                if isinstance(choice, Mapping):
                    text = choice.get("text") or ""
                    delta = choice.get("delta") or {}
                    if isinstance(delta, Mapping):
                        text = text or delta.get("content") or ""
                    if text:
                        chunks.append(text)
                        total_chars += len(text)
                        if total_chars >= self._max_response_chars:
                            return True
                    if choice.get("finish_reason"):
                        return True
            return False

        def consume_body(body: bytes) -> bool:
            line_buffer.extend(body)
            while True:
                pos = line_buffer.find(b"\n")
                if pos < 0:
                    if len(line_buffer) > self._max_sse_line_bytes:
                        raise LLMError("sse_line_too_large")
                    return False
                if pos > self._max_sse_line_bytes:
                    raise LLMError("sse_line_too_large")
                raw_line = bytes(line_buffer[:pos])
                del line_buffer[:pos + 1]
                if consume_line(raw_line):
                    return True

        while True:
            if request.abort.is_set() or (
                request.cancel_event is not None and request.cancel_event.is_set()
            ):
                raise LLMCancelled("cancelled_during_read")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise LLMTimeout("deadline_during_read")
            idle_remaining = idle_deadline - time.monotonic()
            if idle_remaining <= 0:
                raise LLMTimeout("read_idle_timeout")
            raw_sock.settimeout(min(0.05, remaining, idle_remaining))
            try:
                raw = raw_sock.recv(4096)
            except socket.timeout:
                continue
            except OSError as exc:
                if request.abort.is_set() or (
                    request.cancel_event is not None and request.cancel_event.is_set()
                ):
                    raise LLMCancelled("cancelled_during_read") from exc
                raise LLMError("read:OSError") from None
            raw_response_bytes += len(raw)
            if raw_response_bytes > self._max_response_bytes:
                raise LLMError("response_too_large")
            if not raw:
                if request.abort.is_set() or (
                    request.cancel_event is not None and request.cancel_event.is_set()
                ):
                    raise LLMCancelled("cancelled_during_read")
                if content_length is not None and body_bytes < content_length:
                    raise LLMError("response_body_truncated")
                if line_buffer and consume_line(bytes(line_buffer)):
                    line_buffer.clear()
                break
            idle_deadline = time.monotonic() + self._read_timeout
            if decoder is not None:
                body = decoder.feed(raw)
            elif content_length is not None:
                need = max(0, content_length - body_bytes)
                body = raw[:need]
            else:
                body = raw
            body_bytes += len(body)
            if consume_body(body):
                break
            if decoder is not None and decoder.done:
                if line_buffer:
                    consume_line(bytes(line_buffer))
                    line_buffer.clear()
                break
            if content_length is not None and body_bytes >= content_length:
                if line_buffer:
                    consume_line(bytes(line_buffer))
                    line_buffer.clear()
                break
        return "".join(chunks)[: self._max_response_chars]

    @staticmethod
    def _set_timeout(request: _RequestState, timeout: float) -> None:
        sock = request.socket()
        if sock is not None:
            try:
                sock.settimeout(max(0.01, timeout))
            except OSError:
                pass

    @staticmethod
    def _shutdown_socket(sock: Any) -> None:
        if sock is None:
            return
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            sock.close()
        except OSError:
            pass

    def _close_request_resources(self, request: _RequestState) -> None:
        self._shutdown_socket(request.socket())
        try:
            if request.response is not None:
                request.response.close()
        except Exception:  # noqa: BLE001
            pass
        try:
            request.conn.close()
        except Exception:  # noqa: BLE001
            pass

    def _force_close(self, request: _RequestState | None = None) -> None:
        """Request cancellation and wake body readers without losing clean EOF."""
        with self._lock:
            requests = list(self._active_requests) if request is None else [request]
            for active in requests:
                active.abort.set()
        for active in requests:
            sock = active.socket()
            if active.response is not None:
                try:
                    sock.shutdown(socket.SHUT_WR)
                except (AttributeError, OSError):
                    pass
            else:
                self._shutdown_socket(sock)

    def close(self) -> None:
        """Cancel all in-flight requests and release their sockets."""
        self._force_close()


# typing helper for isinstance check
from collections.abc import Mapping  # noqa: E402


def create_completion_fn(
    base_url: str = "http://127.0.0.1:8081/v1",
    *,
    model: str = "xiaod-action",
    api_key: str = "",
    api_mode: str = "completion",
    max_tokens: int = 512,
    max_response_chars: int = 32_000,
    connect_timeout: float = 3.0,
    read_timeout: float = 30.0,
) -> Callable[..., str]:
    """Return a callable matching ``LocalMemoryMaintenance``'s completion
    protocol: ``(prompt, *, max_tokens, cancel_event, timeout) -> str``."""
    client = LocalLLMClient(
        base_url,
        model=model,
        api_key=api_key,
        api_mode=api_mode,
        max_tokens=max_tokens,
        max_response_chars=max_response_chars,
        connect_timeout=connect_timeout,
        read_timeout=read_timeout,
    )

    def _complete(
        prompt: str,
        *,
        max_tokens: int = 0,
        cancel_event: Any = None,
        timeout: float = 0,
    ) -> str:
        deadline = time.monotonic() + timeout if timeout and timeout > 0 else None
        return client.complete(
            prompt,
            max_tokens=max_tokens or None,
            cancel_event=cancel_event,
            deadline=deadline,
        )

    _complete.client = client  # type: ignore[attr-defined]
    return _complete
