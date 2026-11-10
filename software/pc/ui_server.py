"""Local Web UI server (ROBOT-PROCESSING-STAGE §9 / §9.1).

Stdlib only (http.server / json / urllib / argparse): no Flask, no FastAPI.
Design: ALL business logic lives in the pure :class:`ApiRouter.handle`
(``method, path, query, body, ctx) -> (status, payload)``) so tests exercise
endpoints without opening a socket; the HTTP handler only parses and
forwards.  ``ctx`` carries ``pipeline`` / ``store`` / ``agent`` /
``laya_health`` (callable or value) / ``builtins`` / ``idle_every_rounds``.

Endpoints: GET /api/state, POST /api/input,
GET /api/pending_actions (0040: take + clear the background agent's delayed
actions), GET /api/persona (0043: read-only persona text + revision info),
GET /api/memory/tree, GET /api/memory/search?q=, GET /api/memory/node?path=,
GET /api/memory/{id}, POST /api/agent/organize, GET /api/agent/jobs?limit=,
GET /api/action/builtins, POST /api/idle/tick,
POST /api/heartbeat + POST /api/close (0044: page-liveness beacon +
close-signal beacon, served to a watchdog daemon that shuts the server down
when the UI page is gone — it never fires while no heartbeat was ever seen,
so headless ``--no-browser`` runs are unaffected).  Static files come from
``web/`` (root -> index.html); any path containing ``..`` is 404'd.

Every internal exception becomes ``{"ok": false, "error": "..."}`` with HTTP
500 — never a traceback, never a dead server process.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import logging
import math
import os
import tempfile
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Mapping
from urllib.parse import parse_qs, unquote, urlparse

import action_model
from agent_brain import AgentBrain
from app_runtime import AppRuntime
from idle_coordinator import normalize_idle_every_rounds
from laya_client import LayaClient
from local_context import get_local_context
from memory_store import MemoryStore
from pipeline import ProcessingPipeline
from proxy_env import configure_direct_network_env

log = logging.getLogger("xiaozhi.ui")

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8080
WEB_ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")

# --- 0044：关网页自动关服务（心跳 + 关页信标 + 看门狗）的默认配置 ---

DEFAULT_AUTO_SHUTDOWN_ON_CLOSE = True
DEFAULT_HEARTBEAT_TIMEOUT_SEC = 30.0   # 多久没心跳就认为页面已关闭
DEFAULT_CLOSE_GRACE_SEC = 8.0          # 收到关页信标后的宽限期（容忍刷新）
WATCHDOG_INTERVAL_SEC = 2.0            # 看门狗巡检间隔

_CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
    ".json": "application/json; charset=utf-8",
}
_CONFIG_LOCK = threading.RLock()
_VOLUME_CONFIG_LOCK = threading.RLock()


class _ClientError(Exception):
    """Raised by the router for request mistakes; maps to HTTP 400."""


def _manual_control_active(ctx: Mapping[str, Any]) -> bool:
    runtime = ctx.get("runtime")
    if runtime is not None and getattr(runtime, "manual_mode", False): return True
    link = ctx.get("device_link")
    if link is None:
        return False
    state = link.status()
    return bool(state.get("manual", {}).get("enabled") or state.get("maintenance", {}).get("active"))


def _serialize_result(value: Any) -> dict:
    """Convert a pipeline result without dropping the local entity inspector data.

    The result remains the same summary used by snapshots and ``reply.done``;
    keyword diagnostics are intentionally nested under ``metrics`` and entity
    evidence stays separate from primary-memory hit fields.
    """
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        body = dataclasses.asdict(value)
    elif isinstance(value, Mapping):
        body = dict(value)
    else:
        raise RuntimeError("pipeline result must be a dataclass or a mapping")
    # Keep the structured, source-backed context for the local inspector. This
    # assignment is explicit so later summary allowlists cannot accidentally
    # strip it from SSE or GET snapshots.
    entity_context = getattr(value, "entity_context", None)
    if entity_context is not None:
        body["entity_context"] = entity_context
    metrics = body.get("metrics")
    if isinstance(metrics, Mapping) and isinstance(metrics.get("keyword_index"), Mapping):
        body["metrics"] = dict(metrics)
        body["metrics"]["keyword_index"] = dict(metrics["keyword_index"])
    return body


def _serialize_turn_snapshot(value: Any) -> dict:
    """Copy a runtime turn snapshot while preserving its result summary fields."""
    if not isinstance(value, Mapping):
        return {}
    row = dict(value)
    if row.get("result") is not None:
        row["result"] = _serialize_result(row["result"])
    if isinstance(row.get("metrics"), Mapping):
        row["metrics"] = dict(row["metrics"])
    return row


def _serialize_sse_event(value: Any) -> dict:
    """Preserve the exact summary used by snapshots in an SSE result event."""
    if not isinstance(value, Mapping):
        return {}
    event = dict(value)
    data = event.get("data")
    if isinstance(data, Mapping) and isinstance(data.get("result"), Mapping):
        event["data"] = dict(data)
        event["data"]["result"] = _serialize_result(data["result"])
    return event


# --- settings panel (0013): config read/mask/write ----------------------------

_KEY_ELLIPSIS = "…"

# Groups/fields the settings panel may touch; anything else -> 400.
_CONFIG_GROUPS: dict[str, set[str]] = {
    "asr": {"provider", "base_url", "api_key", "model", "language"},
    "tts": {"provider", "base_url", "api_key", "model", "voice"},
    "llm": {"base_url", "api_key", "model", "temperature", "thinking", "system_prompt"},
    "agent": {"base_url", "api_key", "model", "thinking", "idle_every_rounds"},
    "laya": {"base_url", "enabled", "timeout"},
    "pipeline": {"chat_fast_path", "expressive_actions_enabled"},
    "web_search": {"enabled", "count", "timeout"},
    "local_context": {"city", "timezone", "network_location_enabled", "location_refresh_sec"},
}


def _validate_web_context_setting(group: str, field: str, value: Any) -> Any:
    """Strictly validate settings that control optional network context."""
    label = f"{group}.{field}"
    if group == "web_search":
        if field == "enabled":
            if not isinstance(value, bool):
                raise _ClientError(f"{label} must be a boolean")
            return value
        if field == "count":
            if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 5:
                raise _ClientError(f"{label} must be an integer from 1 to 5")
            return value
        if field == "timeout":
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise _ClientError(f"{label} must be a finite number from 0.2 to 15")
            try:
                parsed = float(value)
            except (OverflowError, ValueError):
                raise _ClientError(f"{label} must be a finite number from 0.2 to 15")
            if not math.isfinite(parsed) or not 0.2 <= parsed <= 15:
                raise _ClientError(f"{label} must be a finite number from 0.2 to 15")
            return parsed
    if group == "local_context":
        if field in ("city", "timezone"):
            if not isinstance(value, str) or len(value) > 100:
                raise _ClientError(f"{label} must be a string no longer than 100 characters")
            if field == "timezone" and value:
                from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
                try:
                    ZoneInfo(value)
                except (ZoneInfoNotFoundError, ValueError, TypeError):
                    raise _ClientError(f"{label} must be empty or a valid IANA timezone")
            return value
        if field == "network_location_enabled":
            if not isinstance(value, bool):
                raise _ClientError(f"{label} must be a boolean")
            return value
        if field == "location_refresh_sec":
            if (isinstance(value, bool) or not isinstance(value, int)
                    or not 60 <= value <= 2_592_000):
                raise _ClientError(f"{label} must be an integer from 60 to 2592000")
            return value
    if group == "pipeline" and field == "expressive_actions_enabled":
        if not isinstance(value, bool):
            raise _ClientError(f"{label} must be a boolean")
        return value
    return value


def _mask_key(value: Any) -> Any:
    """``sk-0…bd7e`` style mask; keys of length <= 8 are fully masked.
    Full keys NEVER leave the server through /api/config."""
    if not isinstance(value, str):
        return value
    if not value:
        return ""
    if len(value) <= 8:
        return "*" * len(value)
    return value[:4] + _KEY_ELLIPSIS + value[-4:]


def _looks_masked(value: Any) -> bool:
    return isinstance(value, str) and _KEY_ELLIPSIS in value


def _mask_config(cfg: dict) -> dict:
    """Deep-copy the config and mask every api_key (any group)."""
    masked = json.loads(json.dumps(cfg))  # json round-trip copy (JSON-safe values only)
    for section in masked.values():
        if isinstance(section, dict) and "api_key" in section:
            section["api_key"] = _mask_key(section["api_key"])
    speech = masked.get("speech")
    endpoint = speech.get("endpointing") if isinstance(speech, dict) else None
    if isinstance(endpoint, dict):
        for key in ("model_dir", "model_path", "model_paths", "silero_model_path", "smart_turn_model_path"):
            endpoint.pop(key, None)
    return masked


# --- auto shutdown (0044)：心跳/关页信标的状态与看门狗 -------------------------

def _flag(value: Any, default: bool) -> bool:
    """Coerce a config value to bool; None/junk falls back to ``default``."""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


def _seconds(value: Any, default: float, minimum: float = 1.0) -> float:
    """Coerce a config value to a finite number of seconds >= minimum."""
    if value is None or isinstance(value, bool):
        return default
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    if number != number:  # NaN
        return default
    return max(minimum, number)


def shutdown_settings(config: Mapping[str, Any] | None) -> dict:
    """Normalize the 0044 keys of the ``ui`` config section (shared by ctx builders)."""
    ui_cfg = (config or {}).get("ui") or {}
    return {
        "auto_shutdown_on_close": _flag(ui_cfg.get("auto_shutdown_on_close"),
                                        DEFAULT_AUTO_SHUTDOWN_ON_CLOSE),
        "heartbeat_timeout_sec": _seconds(ui_cfg.get("heartbeat_timeout_sec"),
                                          DEFAULT_HEARTBEAT_TIMEOUT_SEC),
        "close_grace_sec": _seconds(ui_cfg.get("close_grace_sec"),
                                    DEFAULT_CLOSE_GRACE_SEC),
    }


class ShutdownState:
    """Thread-safe heartbeat / planned-close bookkeeping (monotonic clock)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._last_heartbeat: float | None = None
        self._pending_close_at: float | None = None

    def record_heartbeat(self, now: float) -> None:
        """Store the latest heartbeat and cancel any planned close（刷新页面不误关）."""
        with self._lock:
            self._last_heartbeat = float(now)
            self._pending_close_at = None

    def request_close(self, now: float, grace_sec: float) -> float:
        """Schedule a close at ``now + grace_sec``; returns that timestamp."""
        pending_at = float(now) + float(grace_sec)
        with self._lock:
            self._pending_close_at = pending_at
        return pending_at

    def snapshot(self) -> tuple[float | None, float | None]:
        with self._lock:
            return self._last_heartbeat, self._pending_close_at

    @property
    def shutdown_pending(self) -> bool:
        with self._lock:
            return self._pending_close_at is not None


def shutdown_decision(
    now: float,
    last_heartbeat: float | None,
    pending_close_at: float | None,
    *,
    enabled: bool = True,
    heartbeat_timeout_sec: float = DEFAULT_HEARTBEAT_TIMEOUT_SEC,
) -> str | None:
    """Pure watchdog rule: return a shutdown reason or ``None`` (keep serving).

    Checked in order:
    1. disabled (``ui.auto_shutdown_on_close=false``) → 不关；
    2. 从未收到过任何心跳 → 不关（关键：``--no-browser`` 无头运行与自动化探针
       永不自动退出）；
    3. 计划关闭时间已到（``/api/close`` 信标 + 宽限期，心跳会取消计划）→
       ``close_signal``；
    4. 最近心跳距今超过 ``heartbeat_timeout_sec`` → ``heartbeat_timeout``
       （页面崩溃/被强杀的兜底）。
    """
    if not enabled:
        return None
    if last_heartbeat is None:
        return None
    if pending_close_at is not None and now >= pending_close_at:
        return "close_signal"
    if now - last_heartbeat > heartbeat_timeout_sec:
        return "heartbeat_timeout"
    return None


class ShutdownWatchdog(threading.Thread):
    """Daemon watchdog：随服务启动，每 ``interval_sec`` 判定一次是否该自动关闭。

    判定逻辑抽在纯函数 :func:`shutdown_decision`；``clock`` / ``on_shutdown``
    可注入，测试用假时钟 + 假回调（或 :meth:`check_once`），不需要真线程真时钟。
    """

    def __init__(
        self,
        server: Any | None,
        state: ShutdownState,
        *,
        enabled: bool = True,
        heartbeat_timeout_sec: float = DEFAULT_HEARTBEAT_TIMEOUT_SEC,
        interval_sec: float = WATCHDOG_INTERVAL_SEC,
        clock: Callable[[], float] | None = None,
        on_shutdown: Callable[[str], None] | None = None,
    ) -> None:
        super().__init__(name="ui-shutdown-watchdog", daemon=True)
        self._server = server
        self._state = state
        self._enabled = bool(enabled)
        self._heartbeat_timeout_sec = _seconds(heartbeat_timeout_sec,
                                               DEFAULT_HEARTBEAT_TIMEOUT_SEC)
        self._interval_sec = max(0.05, float(interval_sec))
        self._clock = clock or time.monotonic
        self._on_shutdown = on_shutdown or self._default_shutdown
        self._stop_event = threading.Event()
        self.reason: str | None = None  # 触发过则记录原因，便于排查/测试

    def _default_shutdown(self, reason: str) -> None:
        # shutdown() 必须在非请求处理线程里调（这里就是 watchdog 线程），否则会
        # 等待 serve_forever 返回而死锁；serve_forever 退出后由主线程的 finally
        # 统一 server_close / 关记忆库。
        log.info("UI 页面已离开，自动关闭服务（原因: %s）", reason)
        if self._server is None:
            return
        try:
            self._server.shutdown()
        except Exception:  # noqa: BLE001 - 关闭失败也不许让 watchdog 崩出堆栈
            log.exception("auto shutdown failed")

    def stop(self) -> None:
        self._stop_event.set()

    def run(self) -> None:
        while not self._stop_event.wait(self._interval_sec):
            if self.check_once() is not None:
                return

    def check_once(self) -> str | None:
        """单次判定（测试/手动探针用）：该关则执行回调并返回原因。"""
        last_heartbeat, pending_close_at = self._state.snapshot()
        reason = shutdown_decision(
            self._clock(),
            last_heartbeat,
            pending_close_at,
            enabled=self._enabled,
            heartbeat_timeout_sec=self._heartbeat_timeout_sec,
        )
        if reason is not None:
            self.reason = reason
            try:
                self._on_shutdown(reason)
            except Exception:  # noqa: BLE001 - 回调失败不许让线程崩出堆栈
                log.exception("auto-shutdown callback failed")
            return reason
        return None


class ApiRouter:
    """Pure request router — no sockets, no globals, fully unit-testable."""

    def handle(self, method: str, path: str, query: Mapping[str, str] | None,
               body: bytes | None, ctx: Mapping[str, Any]) -> tuple[int, dict]:
        """Returns ``(status, payload)``; never raises."""
        try:
            payload = self._parse_body(body)
        except _ClientError as exc:
            return 400, {"ok": False, "error": str(exc)}
        try:
            return self._dispatch(method, path, dict(query or {}), payload, ctx)
        except _ClientError as exc:
            return 400, {"ok": False, "error": str(exc)}
        except Exception as exc:  # noqa: BLE001 - the UI must never 500 with a traceback
            log.exception("api %s %s failed", method, path)
            return 500, {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    # --- dispatch -----------------------------------------------------------

    def _dispatch(self, method: str, path: str, query: dict, payload: dict,
                  ctx: Mapping[str, Any]) -> tuple[int, dict]:
        handlers = {
            ("POST", "/api/turns"): self._api_turn_submit,
            ("GET", "/api/turns"): self._api_turn_list,
            ("GET", "/api/conversations"): self._api_conversation_list,
            ("GET", "/api/llm/requests"): self._api_llm_requests,
            ("GET", "/api/console/activity"): self._api_console_activity,
            ("POST", "/api/stop"): self._api_stop,
            ("GET", "/api/device/status"): self._api_device_status,
            ("GET", "/api/device/ble/status"): self._api_ble_status,
            ("POST", "/api/device/ble/scan"): self._api_ble_scan,
            ("POST", "/api/device/ble/provision"): self._api_ble_provision,
            ("GET", "/api/device/camera/status"): self._api_device_camera_status,
            ("POST", "/api/device/camera/start"): self._api_device_camera_start,
            ("POST", "/api/device/camera/stop"): self._api_device_camera_stop,
            ("GET", "/api/device/ota/status"): self._api_device_ota_status,
            ("GET", "/api/device/voice/status"): self._api_device_voice_status,
            ("GET", "/api/device/voice/settings"): self._api_device_voice_settings_get,
            ("POST", "/api/device/voice/settings"): self._api_device_voice_settings_post,
            ("POST", "/api/device/voice/volume"): self._api_device_voice_volume,
            ("POST", "/api/device/voice/listen"): self._api_device_voice_listen,
            ("POST", "/api/device/voice/speak"): self._api_device_voice_speak,
            ("POST", "/api/device/voice/stop"): self._api_device_voice_stop,
            ("POST", "/api/device/manual"): self._api_device_manual,
            ("POST", "/api/device/control"): self._api_device_control,
            ("POST", "/api/device/stop"): self._api_device_stop,
            ("POST", "/api/device/provision"): self._api_device_provision,
            ("GET", "/api/state"): self._api_state,
            ("POST", "/api/input"): self._api_input,
            ("GET", "/api/pending_actions"): self._api_pending_actions,
            ("GET", "/api/persona"): self._api_persona,
            ("GET", "/api/config"): self._api_config_get,
            ("POST", "/api/config"): self._api_config_post,
            ("GET", "/api/memory/tree"): self._api_memory_tree,
            ("GET", "/api/memory/search"): self._api_memory_search,
            ("GET", "/api/memory/node"): self._api_memory_node,
            ("GET", "/api/conversation"): self._api_conversation,
            ("POST", "/api/agent/organize"): self._api_agent_organize,
            ("GET", "/api/agent/jobs"): self._api_agent_jobs,
            ("GET", "/api/action/builtins"): self._api_action_builtins,
            ("POST", "/api/idle/tick"): self._api_idle_tick,
            ("POST", "/api/heartbeat"): self._api_heartbeat,
            ("POST", "/api/close"): self._api_close,
        }
        handler = handlers.get((method, path))
        if handler is not None:
            return handler(ctx, query, payload)
        if method == "POST" and path.startswith("/api/turns/") and path.endswith("/cancel"):
            turn_id = path[len("/api/turns/"):-len("/cancel")].strip("/")
            if not turn_id or "/" in turn_id:
                return 404, {"ok": False, "error": "unknown turn"}
            runtime = ctx.get("runtime")
            if runtime is None:
                return 503, {"ok": False, "error": "runtime unavailable"}
            cancelled = runtime.cancel(turn_id)
            return (200 if cancelled else 404), {"ok": cancelled, "turn_id": turn_id,
                "status": "cancelled" if cancelled else "not_cancellable"}
        known = {route_path for _m, route_path in handlers}
        if path in known:
            return 405, {"ok": False, "error": f"method {method} not allowed for {path}"}
        if path.startswith("/api/memory/"):
            rest = path[len("/api/memory/"):]
            if method == "GET" and rest and "/" not in rest:
                try:
                    memory_id = int(rest)
                except ValueError:
                    return 404, {"ok": False, "error": f"unknown path: {path}"}
                return self._api_memory_detail(ctx, memory_id)
            return 405, {"ok": False, "error": f"method {method} not allowed for {path}"}
        return 404, {"ok": False, "error": f"unknown path: {path}"}

    def _parse_body(self, body: bytes | None) -> dict:
        if not body:
            return {}
        try:
            data = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise _ClientError(f"request body is not valid JSON: {exc}")
        if not isinstance(data, dict):
            raise _ClientError("request body must be a JSON object")
        return data

    # --- endpoints ------------------------------------------------------------

    def _api_state(self, ctx: Mapping[str, Any], query: dict, payload: dict) -> tuple[int, dict]:
        pipeline = ctx.get("pipeline")
        store = ctx.get("store")
        stats = pipeline.stats() if pipeline is not None else (dict(store.stats()) if store is not None else {})
        # 0040：待处理动作数量（只读不取走，供 UI 决定何时拉取）；
        # getattr 容错：旧测试替身没有该方法时视为 0。
        count_fn = getattr(pipeline, "pending_action_count", None)
        runtime = ctx.get("runtime")
        config = ctx.get("config") or {}
        search_cfg = config.get("web_search") or {}
        local_snapshot = get_local_context(config).snapshot()
        safe_local_context = {
            key: local_snapshot.get(key)
            for key in (
                "datetime", "year", "month", "day", "hour", "minute", "second",
                "weekday", "weekday_name", "timezone", "timezone_source", "time_source",
                "city", "country", "country_code", "region", "location_source",
                "location_observed_at", "location_stale", "location_status",
                "location_approximate",
            )
        }
        llm_model = str((config.get("llm") or {}).get("model") or "")
        runtime_state = runtime.state() if runtime is not None else {"ready": False, "accepting": False}
        pending_config = ctx.get("saved_config") or {}
        configured_model = str((pending_config.get("llm") or {}).get("model") or llm_model)
        runtime_state.update(model=llm_model, configured_model=configured_model,
                             restart_required=bool(ctx.get("restart_required", False)))
        idle = ctx.get("idle_coordinator")
        if idle is not None:
            idle_state = idle.status()
        else:
            threshold = normalize_idle_every_rounds(
                (config.get("agent") or {}).get("idle_every_rounds", ctx.get("idle_every_rounds", 50)))
            idle_state = {"threshold": threshold, "pending_count": 0, "due": False}
        return 200, {
            "ok": True,
            "device_console": bool(ctx.get("device_console", False)),
            "runtime": runtime_state,
            "stats": stats,
            "laya": self._laya_health(ctx),
            "web_search": {
                "enabled": search_cfg.get("enabled", False) is True,
                "count": search_cfg.get("count", 3),
                "timeout": search_cfg.get("timeout", 8),
            },
            "local_context": safe_local_context,
            "agent": {
                "idle_every_rounds": idle_state["threshold"],
                "idle_pending_rounds": idle_state["pending_count"],
                "idle_due": idle_state["due"],
            },
            "counts": {
                "index_nodes": stats.get("index_nodes", 0),
                "memories": stats.get("memories", 0),
                "hits": stats.get("hits", 0),
                "agent_jobs": stats.get("agent_jobs", 0),
            },
            "builtin_actions": len(ctx.get("builtins") or {}),
            "pending_actions": count_fn() if callable(count_fn) else 0,
        }

    def _api_pending_actions(self, ctx: Mapping[str, Any], query: dict,
                             payload: dict) -> tuple[int, dict]:
        """0040：取走后台 agent 补发的全部待处理动作（取走即清空）。"""
        pipeline = ctx.get("pipeline")
        if pipeline is None:
            return 200, {"ok": True, "actions": []}
        if _manual_control_active(ctx):
            return 200, {"ok": True, "actions": []}
        take = getattr(pipeline, "take_pending_actions", None)
        items = list(take()) if callable(take) else []
        return 200, {"ok": True, "actions": items}

    def _api_persona(self, ctx: Mapping[str, Any], query: dict,
                     payload: dict) -> tuple[int, dict]:
        """0043：只读人格展示——文本 + 版本号 + 今日改进次数（不提供写接口，
        人格只由 idle 进化改写）。"""
        store = ctx.get("store")
        if store is None:
            return 200, {"ok": True, "persona": {"text": "", "revision": 0, "updated_at": "", "revisions_today": 0}}
        data = store.get_persona()
        midnight = datetime.combine(
            datetime.now().date(), datetime.min.time()
        ).isoformat(timespec="seconds")
        return 200, {
            "ok": True,
            "persona": {
                "text": str(data.get("text") or ""),
                "revision": int(data.get("revision") or 0),
                "updated_at": str(data.get("updated_at") or ""),
                "revisions_today": int(store.persona_revisions_since(midnight)),
            },
        }

    def _api_input(self, ctx: Mapping[str, Any], query: dict, payload: dict) -> tuple[int, dict]:
        if ctx.get("device_console"):
            return 503, {"ok": False, "error": "AI runtime unavailable in device console"}
        text = payload.get("text")
        if not isinstance(text, str) or not text.strip():
            raise _ClientError("field 'text' must be a non-empty string")
        history = payload.get("history")
        if not isinstance(history, list):
            history = None
        if _manual_control_active(ctx):
            return 409, {"ok": False, "error": "manual control is active"}
        pipeline = ctx.get("pipeline")
        if pipeline is None:
            return 503, {"ok": False, "error": "pipeline unavailable"}
        runtime = ctx.get("runtime")
        if runtime is not None:
            try:
                turn_id = runtime.submit(text, history=history)
            except Exception as exc:
                from app_runtime import RuntimeBusy
                if isinstance(exc, RuntimeBusy):
                    return 429, {"ok": False, "error": str(exc)}
                raise
            row = runtime.wait_foreground(turn_id, timeout=300)
            if row is None:
                runtime.cancel(turn_id)
                return 504, {"ok": False, "error": "turn timed out", "turn_id": turn_id}
            if row.get("status") in ("done", "waiting_action") and row.get("result") is not None:
                return 200, {"ok": True, "result": _serialize_result(row["result"])}
            if row.get("status") != "done":
                return 500, {"ok": False, "error": row.get("error") or row.get("status"), "turn_id": turn_id}
            return 200, {"ok": True, "result": _serialize_result(row["result"])}
        result = pipeline.process(text, history=history)
        # 契约上 process() 返回 ProcessResult(dataclass)；同时容忍 Mapping，
        # 避免下游换成 dict 时整个端点 500（Lead 冒烟时踩到）。
        if dataclasses.is_dataclass(result) and not isinstance(result, type):
            body = _serialize_result(result)
        elif isinstance(result, Mapping):
            body = _serialize_result(result)
        else:
            raise RuntimeError("pipeline.process() must return a dataclass or a mapping")
        return 200, {"ok": True, "result": body}

    def _api_turn_submit(self, ctx: Mapping[str, Any], query: dict, payload: dict) -> tuple[int, dict]:
        if ctx.get("device_console"):
            return 503, {"ok": False, "error": "AI runtime unavailable in device console"}
        text = payload.get("text")
        if not isinstance(text, str) or not text.strip():
            raise _ClientError("field 'text' must be a non-empty string")
        if _manual_control_active(ctx):
            return 409, {"ok": False, "error": "manual control is active"}
        runtime = ctx.get("runtime")
        if runtime is None:
            return 503, {"ok": False, "error": "runtime unavailable"}
        try:
            turn_id = runtime.submit(text, force_agent=bool(payload.get("force_agent", False)))
        except Exception as exc:
            from app_runtime import RuntimeBusy
            if isinstance(exc, RuntimeBusy):
                return 429, {"ok": False, "error": str(exc)}
            raise
        return 202, {"ok": True, "turn_id": turn_id, "status": "queued"}

    def _api_console_activity(self, ctx: Mapping[str, Any], query: dict, payload: dict) -> tuple[int, dict]:
        if ctx.get('device_console'):return 200, {'ok':True,'activities':[]}
        reader=getattr(ctx.get('runtime'),'console_activities',None)
        if not callable(reader):return 503, {'ok':False,'error':'runtime unavailable'}
        try:limit=max(1,min(100,int(query.get('limit',100))))
        except (ValueError,TypeError):limit=100
        return 200, {'ok':True,'activities':reader(limit)}

    def _api_llm_requests(self, ctx: Mapping[str, Any], query: dict, payload: dict) -> tuple[int, dict]:
        if ctx.get('device_console'):return 200, {'ok':True,'requests':[]}
        reader=getattr(ctx.get('runtime'),'llm_requests',None)
        if not callable(reader):return 503, {'ok':False,'error':'runtime unavailable'}
        try:limit=max(1,min(100,int(query.get('limit',100))))
        except (ValueError,TypeError):limit=100
        rows=reader(limit,query.get('turn_id'))
        if query.get('summary')=='1':
            rows=[{k:r[k] for k in ('request_id','route','turn_id','at','image_count','state','result') if k in r} for r in rows]
        return 200, {'ok':True,'retention_requests':100,'requests':rows}

    def _api_conversation_list(self, ctx: Mapping[str, Any], query: dict, payload: dict) -> tuple[int, dict]:
        if ctx.get('device_console'):
            return 200, {'ok': True, 'conversations': []}
        runtime = ctx.get('runtime')
        reader = getattr(runtime, 'conversation_records', None)
        if not callable(reader):
            return 503, {'ok': False, 'error': 'runtime unavailable'}
        try:
            limit = max(1, min(100, int(query.get('limit', 100))))
        except (ValueError, TypeError):
            limit = 100
        return 200, {'ok': True, 'retention_turns': 100, 'conversations': reader(limit)}

    def _api_turn_list(self, ctx: Mapping[str, Any], query: dict, payload: dict) -> tuple[int, dict]:
        if ctx.get("device_console"):
            return 200, {"ok": True, "turns": []}
        runtime = ctx.get("runtime")
        if runtime is None:
            return 503, {"ok": False, "error": "runtime unavailable"}
        try: limit = int(query.get("limit", 50))
        except (ValueError, TypeError): limit = 50
        return 200, {"ok": True, "turns": [_serialize_turn_snapshot(row) for row in runtime.turns(limit)]}

    def _api_stop(self, ctx: Mapping[str, Any], query: dict, payload: dict) -> tuple[int, dict]:
        link = ctx.get("device_link")
        if link is not None: link.stop("global_stop")
        runtime = ctx.get("runtime")
        if runtime: runtime.stop()
        return 200, {"ok": True}

    def _api_ble_status(self, ctx, query, payload):
        bridge=ctx.get("ble_bridge")
        return (200,bridge.status()) if bridge else (503,{"ok":False,"error":"ble_unavailable"})

    def _api_ble_scan(self, ctx, query, payload):
        bridge=ctx.get("ble_bridge")
        return (200,bridge.rescan()) if bridge else (503,{"ok":False,"error":"ble_unavailable"})

    def _api_ble_provision(self, ctx, query, payload):
        bridge=ctx.get("ble_bridge")
        if bridge is None:return 503,{"ok":False,"error":"ble_unavailable"}
        try:return 202,bridge.submit(payload)
        except (ValueError,UnicodeError) as exc:
            allowed={"invalid_config","invalid_address","config_too_long","busy","connection_changed","maintenance"}
            code=str(exc)
            return 400,{"ok":False,"error":code if code in allowed else "invalid_config"}

    def _api_device_status(self, ctx: Mapping[str, Any], query: dict, payload: dict) -> tuple[int, dict]:
        link = ctx.get("device_link")
        return (200, link.status()) if link is not None else (200, {"ok": True, "device": {"connected": False, "device_id": None, "ws_url": None, "telemetry": None}, "manual": {"enabled": False, "armed": False, "estop": True, "reason": "unavailable", "speed_limit": 1.0}})

    def _api_device_camera_status(self, ctx: Mapping[str, Any], query: dict,
                                  payload: dict) -> tuple[int, dict]:
        camera = ctx.get("device_camera")
        if camera is None:
            return 200, {"ok": True, "phase": "stopped", "active": False,
                         "supported": False, "frame_ready": False, "reason": "unsupported"}
        result = camera.status()
        result["supported"] = bool(result.get("supported", True))
        return 200, result

    def _api_device_camera_start(self, ctx: Mapping[str, Any], query: dict,
                                 payload: dict) -> tuple[int, dict]:
        camera = ctx.get("device_camera")
        if camera is None:
            return 503, {"ok": False, "state": "stopped", "reason": "unsupported"}
        session_coordinator = ctx.get("wake_rtc_session_coordinator")
        if (session_coordinator is not None and
                not session_coordinator.manual_start_allowed()):
            return 409, {"ok": False, "state": "stopped", "reason": "wake_required"}
        return camera.start()

    def _api_device_camera_stop(self, ctx: Mapping[str, Any], query: dict,
                                payload: dict) -> tuple[int, dict]:
        camera = ctx.get("device_camera")
        if camera is None:
            return 200, {"ok": True, "phase": "stopped", "active": False,
                         "frame_ready": False}
        session_coordinator = ctx.get("wake_rtc_session_coordinator")
        if session_coordinator is not None:
            session_coordinator.suppress_current_epoch()
        result = camera.stop()
        if session_coordinator is not None:
            session_coordinator.manual_camera_stopped()
        return result

    def _api_device_ota_status(self, ctx: Mapping[str, Any], query: dict, payload: dict) -> tuple[int, dict]:
        ota = ctx.get("device_ota")
        if ota is None:
            return 200, {"ok": True, "phase": "idle", "supported": False,
                         "connected": False, "received_bytes": 0, "total_bytes": 0,
                         "sent_bytes": 0, "message": "OTA unavailable", "device_info": None,
                         "error": None}
        return 200, ota.status()

    def _api_device_voice_status(self, ctx: Mapping[str, Any], query: dict, payload: dict) -> tuple[int, dict]:
        voice = ctx.get("device_voice")
        if voice is not None:
            if query.get('diagnostics') == '1':
                diagnostic = getattr(voice, 'device_diagnostics', None)
                if not callable(diagnostic): return 503, {'ok':False,'error':'diagnostics_unavailable'}
                try: return 200, {'ok':True,'device_voice':diagnostic()}
                except Exception: return 409, {'ok':False,'error':'device_voice_diagnostics_unavailable'}
            return 200, voice.status()
        return 200, {"ok": True, "voice": {"phase": "idle", "busy": False,
            "supported": False, "runtime_available": ctx.get("runtime") is not None,
            "transcript": "", "reply": "", "error": None, "job_id": None,
            "volume_percent": 50, "volume_synced": False}}

    @staticmethod
    def _voice_settings_defaults() -> dict:
        # Generic defaults must match the production DeviceVoice default
        # (bounded); the trial selects continuous explicitly in run_trial.
        return {"conversation": {"enabled": True, "followup_window_ms": 30000,
                                "session_mode": "bounded"},
                "endpointing": {"enabled": True, "backend": "silero_smart_turn",
                    "vad_threshold": 0.5, "vad_silence_ms": 800,
                    "smart_turn_candidate_ms": 500, "long_silence_ms": 1800,
                    "pre_roll_ms": 300, "min_speech_ms": 128,
                    "max_duration_ms": 20000, "allow_energy_fallback": False}}

    @staticmethod
    def _voice_settings_payload(voice: Any, cfg: Mapping[str, Any]) -> dict:
        defaults = ApiRouter._voice_settings_defaults()
        saved = cfg.get("speech") if isinstance(cfg.get("speech"), dict) else {}
        result = {}
        for group, fields in defaults.items():
            current = saved.get(group) if isinstance(saved.get(group), dict) else {}
            result[group] = {**fields, **{k: v for k, v in current.items() if k in fields}}
        status = {}
        if voice is not None:
            getter = getattr(voice, "get_settings", None)
            if callable(getter):
                try:
                    live = getter()
                    if isinstance(live, Mapping):
                        if isinstance(live.get("speech"), Mapping):
                            for group in result:
                                if isinstance(live["speech"].get(group), Mapping):
                                    result[group].update({k: v for k, v in live["speech"][group].items() if k in result[group]})
                        runtime = live.get("runtime") if isinstance(live.get("runtime"), Mapping) else live
                        if isinstance(runtime.get("session"), Mapping):
                            status["session"] = dict(runtime["session"])
                        if isinstance(runtime.get("endpoint"), Mapping):
                            status["endpoint"] = dict(runtime["endpoint"])
                except Exception:
                    pass
            if "endpoint" not in status:
                get_status = getattr(voice, "status", None)
                try:
                    snapshot = get_status() if callable(get_status) else {}
                    inner = snapshot.get("voice", {}) if isinstance(snapshot, Mapping) else {}
                    if isinstance(inner, Mapping) and isinstance(inner.get("endpointing"), Mapping):
                        status["endpoint"] = dict(inner["endpointing"])
                except Exception:
                    pass
        # Filesystem locations are configuration details and never leave this endpoint.
        status.pop("model_dir", None)
        if isinstance(status.get("endpoint"), dict):
            status["endpoint"].pop("model_dir", None)
            status["endpoint"].pop("model_path", None)
        return {"speech": result, **status}

    def _api_device_voice_settings_get(self, ctx: Mapping[str, Any], query: dict, payload: dict) -> tuple[int, dict]:
        return 200, {"ok": True, **self._voice_settings_payload(ctx.get("device_voice"), ctx.get("config") or {})}

    def _api_device_voice_settings_post(self, ctx: Mapping[str, Any], query: dict, payload: dict) -> tuple[int, dict]:
        voice = ctx.get("device_voice")
        if voice is None:
            return 503, {"ok": False, "error": "voice service unavailable"}
        speech = payload.get("speech")
        if not isinstance(speech, dict):
            raise _ClientError("speech must be an object")
        defaults = self._voice_settings_defaults()
        clean = {}
        for group, fields in defaults.items():
            value = speech.get(group)
            if value is None:
                continue
            if not isinstance(value, dict):
                raise _ClientError(f"speech.{group} must be an object")
            clean[group] = {}
            for key, item in value.items():
                if key not in fields:
                    raise _ClientError(f"unsupported speech.{group}.{key}")
                if key in ("enabled", "allow_energy_fallback"):
                    if not isinstance(item, bool):
                        raise _ClientError(f"speech.{group}.{key} must be boolean")
                elif key == "backend":
                    if item not in ("silero_smart_turn", "silero_vad"):
                        raise _ClientError("speech.endpointing.backend is unsupported")
                else:
                    if isinstance(item, bool) or not isinstance(item, (int, float)):
                        raise _ClientError(f"speech.{group}.{key} must be numeric")
                    bounds = {"followup_window_ms": (5000, 120000), "vad_threshold": (0.0, 1.0),
                        "vad_silence_ms": (100, 3000), "smart_turn_candidate_ms": (100, 3000),
                        "long_silence_ms": (500, 8000), "pre_roll_ms": (0, 1000),
                        "min_speech_ms": (32, 3000), "max_duration_ms": (1000, 20000)}
                    lo, hi = bounds[key]
                    if not lo <= item <= hi:
                        raise _ClientError(f"speech.{group}.{key} must be from {lo} to {hi}")
                    item = float(item) if isinstance(fields[key], float) else int(item)
                clean[group][key] = item
        if not clean:
            raise _ClientError("no supported speech settings were provided")
        setter = getattr(voice, "set_settings", None)
        if not callable(setter):
            return 503, {"ok": False, "error": "voice settings are unavailable"}
        with _VOLUME_CONFIG_LOCK, _CONFIG_LOCK:
            path = str(ctx.get("config_path") or "config.json")
            old_cfg = None
            applied = False
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    cfg = json.load(fh)
                if not isinstance(cfg, dict):
                    raise ValueError("configuration must be an object")
                old_cfg = json.loads(json.dumps(cfg))
                stored = cfg.setdefault("speech", {})
                if not isinstance(stored, dict):
                    raise ValueError("speech configuration must be an object")
                for group, fields in clean.items():
                    target = stored.setdefault(group, {})
                    if not isinstance(target, dict):
                        target = stored[group] = {}
                    target.update(fields)
                # Apply to the running coordinator before committing disk state.
                # DeviceVoice returns (HTTP-style code, payload) and invalidates any
                # current capture; a failed apply leaves the saved config untouched.
                conversation_fields = {"enabled", "followup_window_ms", "session_mode"}
                endpoint_fields = {"enabled", "backend", "vad_threshold", "vad_silence_ms",
                    "smart_turn_candidate_ms", "long_silence_ms", "pre_roll_ms",
                    "min_speech_ms", "max_duration_ms", "allow_energy_fallback"}
                effective_speech = {
                    "conversation": {k: v for k, v in (stored.get("conversation") or {}).items()
                                     if k in conversation_fields},
                    "endpointing": {k: v for k, v in (stored.get("endpointing") or {}).items()
                                    if k in endpoint_fields},
                }
                try:
                    result = setter(effective_speech)
                except Exception as exc:
                    return 500, {"ok": False, "error": f"voice settings apply failed: {type(exc).__name__}"}
                if isinstance(result, tuple) and len(result) >= 2:
                    code, detail = result[0], result[1]
                    if code != 200 or (isinstance(detail, Mapping) and detail.get("ok") is False):
                        if old_cfg is not None:
                            old_speech = old_cfg.get("speech") if isinstance(old_cfg.get("speech"), dict) else {}
                            try:
                                setter({group: dict(old_speech.get(group) or {})
                                        for group in ("conversation", "endpointing")})
                            except Exception:
                                log.exception("voice settings rollback failed after apply rejection")
                        return int(code) if isinstance(code, int) else 500, {
                            "ok": False, "error": (detail.get("error") if isinstance(detail, Mapping) else None)
                            or "voice settings could not be applied"}
                elif isinstance(result, Mapping) and result.get("ok") is False:
                    return 500, {"ok": False, "error": str(result.get("error") or "voice settings could not be applied")}
                applied = True
                data = json.dumps(cfg, ensure_ascii=False, indent=2)
                directory = os.path.dirname(os.path.abspath(path))
                fd, tmp_path = tempfile.mkstemp(prefix=".config-", suffix=".tmp", dir=directory)
                try:
                    os.fchmod(fd, 0o600)
                    with os.fdopen(fd, "w", encoding="utf-8") as fh:
                        fh.write(data); fh.flush(); os.fsync(fh.fileno())
                    with open(tmp_path, "r", encoding="utf-8") as fh:
                        if not isinstance(json.load(fh), dict):
                            raise ValueError("configuration verification failed")
                    os.replace(tmp_path, path)
                    os.chmod(path, 0o600)
                finally:
                    if os.path.exists(tmp_path): os.unlink(tmp_path)
                setter({"speech": {group: {**(stored.get(group) or {})} for group in clean}})
                if isinstance(ctx, dict):
                    ctx["config"] = cfg
                    ctx["saved_config"] = cfg
            except (OSError, json.JSONDecodeError, ValueError) as exc:
                if applied and old_cfg is not None:
                    old_speech = old_cfg.get("speech") if isinstance(old_cfg.get("speech"), dict) else {}
                    try:
                        setter({group: dict(old_speech.get(group) or {})
                                for group in ("conversation", "endpointing")})
                    except Exception:
                        log.exception("voice settings rollback failed after save error")
                return 500, {"ok": False, "error": f"voice settings save failed: {type(exc).__name__}"}
        return 200, {"ok": True, **self._voice_settings_payload(voice, cfg)}

    def _api_device_voice_volume(self, ctx: Mapping[str, Any], query: dict, payload: dict) -> tuple[int, dict]:
        voice = ctx.get("device_voice")
        if voice is None: return 503, {"ok": False, "error": "voice service unavailable"}
        volume = payload.get("volume")
        if isinstance(volume, bool) or not isinstance(volume, int) or not 0 <= volume <= 100:
            return 400, {"ok": False, "error": "volume must be an integer from 0 to 100"}
        # Serialize device application, persistence, and in-memory desired state
        # as one operation across browser tabs.
        with _VOLUME_CONFIG_LOCK:
            code, result = voice.set_volume(volume)
            if code != 200: return code, result
            path = str(ctx.get("config_path") or "config.json")
            with _CONFIG_LOCK:
                try:
                    with open(path, "r", encoding="utf-8") as fh:
                        cfg = json.load(fh)
                    if not isinstance(cfg, dict): raise ValueError("config top level must be an object")
                    speech = cfg.setdefault("speech", {})
                    if not isinstance(speech, dict): speech = cfg["speech"] = {}
                    speech["volume_percent"] = volume
                    data = json.dumps(cfg, ensure_ascii=False, indent=2)
                    directory = os.path.dirname(os.path.abspath(path))
                    fd, tmp_path = tempfile.mkstemp(prefix=".config-", suffix=".tmp", dir=directory)
                    try:
                        with os.fdopen(fd, "w", encoding="utf-8") as fh:
                            fh.write(data); fh.flush(); os.fsync(fh.fileno())
                        with open(tmp_path, "r", encoding="utf-8") as fh:
                            if not isinstance(json.load(fh), dict): raise ValueError("config verification failed")
                        os.replace(tmp_path, path)
                    finally:
                        if os.path.exists(tmp_path): os.unlink(tmp_path)
                except (OSError, json.JSONDecodeError, ValueError) as exc:
                    return 500, {"ok": False, "error": f"volume applied, but configuration save failed: {type(exc).__name__}"}
            voice.remember_saved_volume(volume)
            if isinstance(ctx, dict):
                ctx["config"] = cfg
                ctx["saved_config"] = cfg
            return 200, {"ok": True, "volume": volume, "saved": True}

    def _api_device_voice_listen(self, ctx: Mapping[str, Any], query: dict, payload: dict) -> tuple[int, dict]:
        voice = ctx.get("device_voice")
        if voice is None: return 503, {"ok": False, "error": "voice service unavailable"}
        return voice.listen(payload.get("mode", "conversation"), payload.get("duration_ms", 3000))

    def _api_device_voice_speak(self, ctx: Mapping[str, Any], query: dict, payload: dict) -> tuple[int, dict]:
        voice = ctx.get("device_voice")
        if voice is None: return 503, {"ok": False, "error": "voice service unavailable"}
        return voice.speak(payload.get("text"))

    def _api_device_voice_stop(self, ctx: Mapping[str, Any], query: dict, payload: dict) -> tuple[int, dict]:
        voice = ctx.get("device_voice")
        if voice is None: return 503, {"ok": False, "error": "voice service unavailable"}
        if not voice.stop():
            return 409, {"ok": False, "error": "device voice cancellation was not confirmed"}
        return 200, voice.status()

    def _api_device_manual(self, ctx: Mapping[str, Any], query: dict, payload: dict) -> tuple[int, dict]:
        link = ctx.get("device_link")
        if link is None: return 503, {"ok": False, "error": "device link unavailable"}
        if link.status().get("maintenance", {}).get("active"):
            return 409, {"ok": False, "error": "device maintenance is in progress"}
        enabled = payload.get("enabled")
        if not isinstance(enabled, bool): raise _ClientError("enabled must be boolean")
        if enabled:
            try: lease, state = link.enable_manual()
            except ValueError as exc: raise _ClientError(str(exc))
            return 200, {"ok": True, "lease_id": lease, "device": state["device"],
                         "manual": state["manual"]}
        try:
            state = link.stop("manual_exit", disable=True)
        except ValueError as exc:
            return 409, {"ok": False, "error": str(exc)}
        return 200, state

    def _api_device_control(self, ctx: Mapping[str, Any], query: dict, payload: dict) -> tuple[int, dict]:
        link = ctx.get("device_link")
        if link is None: return 503, {"ok": False, "error": "device link unavailable"}
        try: return 200, link.control(payload)
        except ValueError as exc: raise _ClientError(str(exc))

    def _api_device_stop(self, ctx: Mapping[str, Any], query: dict, payload: dict) -> tuple[int, dict]:
        link = ctx.get("device_link")
        if link is None: return 503, {"ok": False, "error": "device link unavailable"}
        log.warning("device stop API invoked; camera stop endpoint was not requested")
        lease = payload.get("lease_id")
        reason = payload.get("reason", "manual_stop")
        if not isinstance(reason, str) or len(reason) > 80:
            raise _ClientError("reason must be a short string")
        try:
            state = link.stop(reason, require_lease=True, lease_id=lease)
        except ValueError as exc:
            if str(exc) == "manual lease mismatch":
                return 403, {"ok": False, "error": "manual lease mismatch"}
            raise _ClientError(str(exc))
        runtime = ctx.get("runtime")
        if runtime is not None: runtime.stop()
        return 200, state

    def _api_device_provision(self, ctx: Mapping[str, Any], query: dict, payload: dict) -> tuple[int, dict]:
        from tools.provision_device import provision
        link = ctx.get("device_link")
        try:
            if link is not None:
                with link.provision_guard():
                    result = provision(payload, payload.get("serial_port"))
            else:
                result = provision(payload, payload.get("serial_port"))
        except ValueError as exc:
            return 409, {"ok": False, "error": str(exc)}
        except Exception as exc:
            # Never include exception messages from serial libraries or request data.
            return 400, {"ok": False, "error": f"provision failed: {type(exc).__name__}"}
        return 200, result

    def _api_config_get(self, ctx: Mapping[str, Any], query: dict, payload: dict) -> tuple[int, dict]:
        """config.json content with every api_key MASKED (never the real key)."""
        if ctx.get("device_console"):
            config = ctx.get("config") or {}
            return 200, {"ok": True, "config": {"device": dict(config.get("device") or {}), "ui": dict(config.get("ui") or {}), "laya": {"enabled": False}}, "path": "device-console"}
        path = str(ctx.get("config_path") or "config.json")
        try:
            with open(path, "r", encoding="utf-8") as fh:
                cfg = json.load(fh)
            if not isinstance(cfg, dict):
                raise ValueError("config top level must be an object")
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            return 500, {"ok": False, "error": f"配置读取失败：{exc}", "path": path}
        return 200, {"ok": True, "config": _mask_config(cfg), "path": path}

    def _api_config_post(self, ctx: Mapping[str, Any], query: dict, payload: dict) -> tuple[int, dict]:
        """Partial update of the whitelisted config groups.

        Rules: unknown group/field -> 400; a masked-looking api_key means
        "keep the stored key"; write is atomic (tmp file + os.replace) and
        read-modify-write so unknown keys in the file survive.
        """
        if ctx.get("device_console"):
            return 503, {"ok": False, "error": "configuration editing unavailable in device console"}
        if not payload:
            raise _ClientError("request body is required")
        for group, fields in payload.items():
            if group not in _CONFIG_GROUPS:
                raise _ClientError(f"unknown config section: {group}")
            if not isinstance(fields, dict):
                raise _ClientError(f"section '{group}' must be an object")
            for field in fields:
                if field not in _CONFIG_GROUPS[group]:
                    raise _ClientError(f"unknown config field: {group}.{field}")

        path = str(ctx.get("config_path") or "config.json")
        with _CONFIG_LOCK:
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    cfg = json.load(fh)
                if not isinstance(cfg, dict):
                    raise ValueError("config top level must be an object")
            except (OSError, json.JSONDecodeError, ValueError) as exc:
                return 500, {"ok": False, "error": f"配置读取失败：{exc}"}
            updated: list[str] = []
            for group, fields in payload.items():
                target = cfg.setdefault(group, {})
                if not isinstance(target, dict):
                    target = cfg[group] = {}
                for field, value in fields.items():
                    if field == "api_key" and _looks_masked(value):
                        continue
                    if group in ("web_search", "local_context"):
                        value = _validate_web_context_setting(group, field, value)
                    if group == "agent" and field == "idle_every_rounds":
                        if isinstance(value, bool) or not isinstance(value, (int, float, str)):
                            raise _ClientError("agent.idle_every_rounds must be an integer from 1 to 10000")
                        try:
                            parsed = float(value)
                        except (TypeError, ValueError, OverflowError):
                            raise _ClientError("agent.idle_every_rounds must be an integer from 1 to 10000")
                        if not parsed.is_integer() or not 1 <= parsed <= 10000:
                            raise _ClientError("agent.idle_every_rounds must be an integer from 1 to 10000")
                        value = int(parsed)
                    if target.get(field) != value:
                        updated.append(f"{group}.{field}")
                    target[field] = value
            data = json.dumps(cfg, ensure_ascii=False, indent=2)
            directory = os.path.dirname(os.path.abspath(path))
            fd, tmp_path = tempfile.mkstemp(prefix=".config-", suffix=".tmp", dir=directory)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(data)
                    fh.flush()
                    os.fsync(fh.fileno())
                with open(tmp_path, "r", encoding="utf-8") as fh:
                    if not isinstance(json.load(fh), dict):
                        raise ValueError("config verification failed")
                os.replace(tmp_path, path)
            finally:
                if os.path.exists(tmp_path): os.unlink(tmp_path)
        if isinstance(ctx, dict) and updated:
            ctx["restart_required"] = True
            ctx["saved_config"] = cfg
        restart_required = bool(ctx.get("restart_required", False))
        return 200, {"ok": True, "updated": updated, "restart_required": restart_required,
                     "saved": True, "applied": not restart_required}

    def _api_memory_tree(self, ctx: Mapping[str, Any], query: dict, payload: dict) -> tuple[int, dict]:
        store = ctx.get("store")
        return 200, {"ok": True, "tree": store.tree() if store is not None else []}

    def _api_memory_search(self, ctx: Mapping[str, Any], query: dict, payload: dict) -> tuple[int, dict]:
        q = str(query.get("q") or "").strip()
        if not q:
            raise _ClientError("query parameter 'q' is required")
        try:
            limit = int(query.get("limit", 20))
        except (TypeError, ValueError):
            limit = 20
        limit = max(1, min(limit, 100))
        store = ctx.get("store")
        return 200, {"ok": True, "memories": store.search_memories(q, limit=limit) if store is not None else []}

    def _api_memory_node(self, ctx: Mapping[str, Any], query: dict, payload: dict) -> tuple[int, dict]:
        path = str(query.get("path") or "").strip()
        if not path:
            raise _ClientError("query parameter 'path' is required")
        store = ctx.get("store")
        return 200, {"ok": True, "memories": store.find_memories(path) if store is not None else []}

    def _api_conversation(self, ctx: Mapping[str, Any], query: dict, payload: dict) -> tuple[int, dict]:
        """Recent conversation turns (0014, chat history panel); no store -> empty."""
        store = ctx.get("store")
        if store is None:
            return 200, {"ok": True, "turns": []}
        try:
            limit = int(query.get("limit", 20))
        except (TypeError, ValueError):
            limit = 20
        limit = max(1, min(limit, 200))
        return 200, {"ok": True, "turns": store.recent_turns(limit=limit)}

    def _api_memory_detail(self, ctx: Mapping[str, Any], memory_id: int) -> tuple[int, dict]:
        store = ctx.get("store")
        if store is None: return 404, {"ok": False, "error": "memory store unavailable"}
        memory = store.get_memory(memory_id)  # action_json already deserialized
        if memory is None:
            return 404, {"ok": False, "error": f"memory {memory_id} not found"}
        return 200, {"ok": True, "memory": memory}

    def _api_agent_organize(self, ctx: Mapping[str, Any], query: dict, payload: dict) -> tuple[int, dict]:
        if ctx.get("device_console"):
            return 503, {"ok": False, "error": "AI runtime unavailable in device console"}
        if _manual_control_active(ctx):
            return 409, {"ok": False, "error": "manual control is active"}
        agent = ctx.get("agent")
        if agent is None:
            return 503, {"ok": False, "error": "agent unavailable"}
        runtime = ctx.get("runtime")
        if runtime is not None:
            accepted, result = runtime.call_background(agent.organize, "manual")
            if not accepted:
                return 429, {"ok": False, "error": "background worker is busy"}
        else:
            result = agent.organize("manual")
        return 200, {"ok": True, **(result if isinstance(result, dict) else {})}

    def _api_agent_jobs(self, ctx: Mapping[str, Any], query: dict, payload: dict) -> tuple[int, dict]:
        try:
            limit = int(query.get("limit", 20))
        except (TypeError, ValueError):
            limit = 20
        limit = max(1, min(limit, 100))
        store = ctx.get("store")
        return 200, {"ok": True, "jobs": store.recent_agent_jobs(limit=limit) if store is not None else []}

    def _api_action_builtins(self, ctx: Mapping[str, Any], query: dict, payload: dict) -> tuple[int, dict]:
        actions = ctx.get("builtins")
        if not isinstance(actions, dict) or not actions:
            actions = action_model.builtin_actions()
        return 200, {"ok": True, "actions": actions}

    def _api_idle_tick(self, ctx: Mapping[str, Any], query: dict, payload: dict) -> tuple[int, dict]:
        if ctx.get("device_console"):
            return 503, {"ok": False, "error": "AI runtime unavailable in device console"}
        if _manual_control_active(ctx):
            return 409, {"ok": False, "error": "manual control is active"}
        coordinator = ctx.get("idle_coordinator")
        if coordinator is None:
            return 503, {"ok": False, "error": "idle coordinator unavailable"}
        coordinator.request_check()
        return 200, {"ok": True, "queued": True, "idle": coordinator.status()}

    def _api_heartbeat(self, ctx: Mapping[str, Any], query: dict, payload: dict) -> tuple[int, dict]:
        """0044：页面心跳——记录最近心跳时间并取消待执行的关闭（刷新页面不误关）。

        ``shutdown_pending`` 回报的是本次心跳之前有没有计划中的关闭
        （心跳本身总会取消它，所以处理完之后永远是 False）。
        """
        state = ctx.get("shutdown")
        if state is None:
            raise RuntimeError("shutdown state is not configured")
        shutdown_pending = state.shutdown_pending
        state.record_heartbeat(time.monotonic())
        return 200, {"ok": True, "shutdown_pending": shutdown_pending}

    def _api_close(self, ctx: Mapping[str, Any], query: dict, payload: dict) -> tuple[int, dict]:
        """0044：关页信标——不立即关闭，安排 now+close_grace_sec 的计划关闭。

        宽限期的作用是容忍刷新：刷新会先触发 unload 信标再重新加载页面，
        新页面的心跳（5s 内）会取消这个计划关闭。
        """
        state = ctx.get("shutdown")
        if state is None:
            raise RuntimeError("shutdown state is not configured")
        log.warning("UI close beacon received")
        grace_sec = _seconds(ctx.get("close_grace_sec"), DEFAULT_CLOSE_GRACE_SEC)
        state.request_close(time.monotonic(), grace_sec)
        return 200, {"ok": True, "grace_sec": grace_sec}

    def _laya_health(self, ctx: Mapping[str, Any]) -> dict:
        value = ctx.get("laya_health")
        if callable(value):
            try:
                value = value()
            except Exception as exc:  # noqa: BLE001 - offline, not broken
                return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        if isinstance(value, dict):
            return value
        if isinstance(value, bool):
            return {"ok": value}
        return {"ok": False, "error": "laya health unknown"}


# --- HTTP layer ---------------------------------------------------------------

class UiHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address: tuple[str, int], ctx: Mapping[str, Any], web_root: str) -> None:
        super().__init__(address, UiRequestHandler)
        self.ctx = dict(ctx)
        self.web_root = web_root
        self.watchdog: ShutdownWatchdog | None = None  # make_server 里启动并挂上来

    def server_close(self) -> None:
        watchdog = self.watchdog
        if watchdog is not None:
            watchdog.stop()
        voice = self.ctx.get("device_voice")
        if voice is not None:
            try: voice.close()
            except Exception: log.exception("voice shutdown failed")
        super().server_close()


class UiRequestHandler(BaseHTTPRequestHandler):
    server_version = "XiaozhiUI/1.0"
    protocol_version = "HTTP/1.1"
    router = ApiRouter()

    def do_GET(self) -> None:  # noqa: N802 - http.server API name
        self._handle("GET")

    def do_POST(self) -> None:  # noqa: N802 - http.server API name
        self._handle("POST")

    def _handle(self, method: str) -> None:
        try:
            parsed = urlparse(self.path)
            path = unquote(parsed.path)
            if path == "/api/device/ota/upload":
                if method != "POST":
                    self.close_connection = True
                    self._send_json(405, {"ok": False, "error": "method not allowed"})
                    return
                self._serve_ota_upload()
                return
            if path == "/api/device/camera/frame.jpg":
                if method != "GET":
                    self._send_json(405, {"ok": False, "error": "method not allowed"})
                    return
                self._serve_camera_frame()
                return
            if method == "GET" and path == "/api/events":
                if self.server.ctx.get("device_console"):
                    self.send_response(204)
                    self.end_headers()
                    return
                self._serve_events(parse_qs(parsed.query))
                return
            if not path.startswith("/api/"):
                self._serve_static(method, path)
                return
            query = {key: values[0] for key, values in parse_qs(parsed.query).items()}
            body = self._read_body()
            status, payload = self.router.handle(method, path, query, body, self.server.ctx)
            self._send_json(status, payload)
        except Exception as exc:  # noqa: BLE001 - a request must never kill the server
            log.exception("request %s %s crashed", method, self.path)
            self._send_json(500, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})

    def _serve_ota_upload(self) -> None:
        from device_ota import MAX_FIRMWARE_SIZE
        # Rejected requests may still have a body queued on this HTTP/1.1
        # connection. Always close it so those bytes cannot become a new request.
        self.close_connection = True
        content_type = (self.headers.get("Content-Type") or "").strip().lower()
        if content_type != "application/octet-stream":
            self._send_json(415, {"ok": False, "error": "Content-Type must be application/octet-stream"})
            return
        if self.headers.get("Transfer-Encoding"):
            self._send_json(400, {"ok": False, "error": "Transfer-Encoding is not supported"})
            return
        lengths = self.headers.get_all("Content-Length") or []
        raw_length = lengths[0] if len(lengths) == 1 else None
        if raw_length is None or len(raw_length) > 7 or not raw_length.isascii() or not raw_length.isdigit():
            self._send_json(411, {"ok": False, "error": "a valid Content-Length is required"})
            return
        length = int(raw_length)
        if not 1 <= length <= MAX_FIRMWARE_SIZE:
            self._send_json(413, {"ok": False, "error": "firmware size must be 1..3145728 bytes (3 MiB)"})
            return
        ota = self.server.ctx.get("device_ota")
        if ota is None:
            self._send_json(503, {"ok": False, "error": "device OTA is unavailable"})
            return
        # Bound idle time between chunks. The coordinator also enforces a total
        # receive deadline and never buffers the complete browser body in RAM.
        self.connection.settimeout(10.0)
        status, payload = ota.upload(self.rfile, length, self.headers.get("X-Firmware-Name"))
        self._send_json(status, payload)

    def _serve_camera_frame(self) -> None:
        camera = self.server.ctx.get("device_camera")
        if camera is None:
            self._send_json(503, {"ok": False, "state": "stopped", "reason": "unsupported"})
            return
        status, frame, payload = camera.frame_snapshot()
        if frame is None:
            self._send_json(status, payload)
            return
        jpeg = frame.jpeg
        self.send_response(status)
        self.send_header("Content-Type", "image/jpeg")
        self.send_header("Content-Length", str(len(jpeg)))
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
        self.send_header("Pragma", "no-cache")
        self.send_header("Expires", "0")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(jpeg)

    def _serve_events(self, query: Mapping[str, list[str]]) -> None:
        runtime = self.server.ctx.get("runtime")
        if runtime is None:
            self._send_json(503, {"ok": False, "error": "runtime is not configured"})
            return
        header = self.headers.get("Last-Event-ID")
        try: cursor = int(header or (query.get("after") or ["0"])[0])
        except (TypeError, ValueError): cursor = 0
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        deadline = time.monotonic() + 25
        try:
            while time.monotonic() < deadline:
                events, _stale = runtime.events_after(cursor, timeout=10)
                if not events:
                    self.wfile.write(b": keepalive\n\n"); self.wfile.flush()
                    continue
                for event in events:
                    cursor = max(cursor, int(event["id"]))
                    wire_event = _serialize_sse_event(event)
                    data = json.dumps(wire_event, ensure_ascii=False, separators=(",", ":"))
                    packet = f"id: {event['id']}\nevent: message\ndata: {data}\n\n"
                    self.wfile.write(packet.encode("utf-8"))
                self.wfile.flush()
                if any(event.get("type") == "stop" for event in events):
                    break
        except (BrokenPipeError, ConnectionResetError, OSError):
            return

    def _read_body(self) -> bytes | None:
        header = self.headers.get("Content-Length")
        try:
            length = int(header) if header is not None else 0
        except ValueError:
            length = 0
        if length <= 0:
            return None
        return self.rfile.read(length)

    def _serve_static(self, method: str, path: str) -> None:
        if method != "GET":
            self._send_json(405, {"ok": False, "error": f"method {method} not allowed for {path}"})
            return
        if ".." in path:  # 路径穿越一律 404（含 %2e%2e，上面已 unquote）
            self._send_json(404, {"ok": False, "error": f"unknown path: {path}"})
            return
        rel = path.lstrip("/") or "index.html"
        web_root = os.path.abspath(self.server.web_root)
        file_path = os.path.abspath(os.path.join(web_root, rel))
        if not file_path.startswith(web_root + os.sep):  # 双保险：解析后必须仍在 web/ 内
            self._send_json(404, {"ok": False, "error": f"unknown path: {path}"})
            return
        if not os.path.isfile(file_path):
            self._send_json(404, {"ok": False, "error": f"unknown path: {path}"})
            return
        ext = os.path.splitext(file_path)[1].lower()
        content_type = _CONTENT_TYPES.get(ext, "application/octet-stream")
        try:
            with open(file_path, "rb") as fh:
                data = fh.read()
        except OSError as exc:
            self._send_json(500, {"ok": False, "error": f"cannot read {rel}: {exc}"})
            return
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _send_json(self, status: int, payload: dict) -> None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - stdlib signature
        log.info("%s - %s", self.address_string(), format % args)


# --- assembly -------------------------------------------------------------------

def _read_config_file(path: str = "config.json") -> dict:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            cfg = json.load(fh)
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"配置文件读取失败 {os.path.abspath(path)}: {exc}") from exc
    if not isinstance(cfg, dict):
        raise ValueError(f"配置文件顶层必须是 JSON 对象：{os.path.abspath(path)}")
    return cfg


def make_server(host: str, port: int, ctx: Mapping[str, Any], web_root: str | None = None) -> ThreadingHTTPServer:
    """Bind the UI server; ``port=0`` picks a random free port (tests).

    0044：缺省注入 ShutdownState 并随服务启动自动关闭看门狗（daemon）。
    从未收到心跳时看门狗永不触发，无头 ``--no-browser`` 运行与自动化探针
    不受影响；ctx 里 ``auto_shutdown_on_close=false`` 可整体禁用。
    """
    full_ctx = dict(ctx)
    full_ctx.setdefault("shutdown", ShutdownState())
    server = UiHTTPServer((host, int(port)), full_ctx, web_root or WEB_ROOT)
    watchdog = ShutdownWatchdog(
        server,
        full_ctx["shutdown"],
        enabled=_flag(full_ctx.get("auto_shutdown_on_close"), DEFAULT_AUTO_SHUTDOWN_ON_CLOSE),
        heartbeat_timeout_sec=_seconds(full_ctx.get("heartbeat_timeout_sec"),
                                       DEFAULT_HEARTBEAT_TIMEOUT_SEC),
    )
    watchdog.start()
    server.watchdog = watchdog
    return server


def build_ctx(config_path: str = "config.json") -> dict:
    """Real context: pipeline + store + agent + laya health probe + builtins."""
    config_path = os.path.abspath(config_path)
    with open(config_path, "r", encoding="utf-8") as fh:
        cfg = json.load(fh)
    if not isinstance(cfg, dict):
        raise ValueError(f"配置文件顶层必须是 JSON 对象：{config_path}")
    memory_cfg = cfg.get("memory") or {}
    store = MemoryStore(db_path=str(memory_cfg.get("db_path") or "memory.db"))
    agent = AgentBrain(store, config=cfg)
    pipeline = ProcessingPipeline(store, config=cfg, agent=agent)
    laya_cfg = cfg.get("laya") or {}

    def laya_health() -> dict:
        try:
            client = LayaClient(
                base_url=str(laya_cfg.get("base_url") or "http://127.0.0.1:7861"),
                timeout=float(laya_cfg.get("timeout") or 10.0),
            )
            return client.health()
        except Exception as exc:  # noqa: BLE001 - offline is a normal state
            return {"ok": False, "error": str(exc)}

    ctx = {
        "config": cfg,
        "pipeline": pipeline,
        "store": store,
        "agent": agent,
        "laya_health": laya_health,
        "builtins": action_model.builtin_actions(),
        "idle_every_rounds": normalize_idle_every_rounds((cfg.get("agent") or {}).get("idle_every_rounds", 50)),
        "config_path": config_path,
        "shutdown": ShutdownState(),  # 0044：心跳/关页信标状态
    }
    ctx.update(shutdown_settings(cfg))
    return ctx


def attach_device_link(ctx: dict) -> Any:
    """Start the optional ESP WS server against this context's one AppRuntime."""
    from device_link import DeviceLink
    cfg = (ctx.get("config") or {}).get("device") or {}
    link = DeviceLink(ctx.get("runtime"), host=str(cfg.get("host") or "0.0.0.0"),
                      port=int(cfg.get("port", 8765)), ws_url=cfg.get("ws_url"),
                      lease_ms=int(cfg.get("manual_lease_ms", 300)), device_timeout_ms=int(cfg.get("device_timeout_ms", 6000)))
    ctx["device_link"] = link
    from device_ota import DeviceOta
    ctx["device_ota"] = DeviceOta(link)
    from device_voice import DeviceVoice
    voice = DeviceVoice(link, ctx.get("runtime"), ctx.get("config") or {},
                        config_path=ctx.get("config_path"))
    ctx["device_voice"] = voice
    link.bind_voice_controller(voice)
    runtime = ctx.get("runtime")
    # 宿主可能是 legacy stub 或测试里的 fake，没有事件总线；硬调用会让整个
    # attach_device_link 抛在这里，设备和语音都挂不上，报错却只指向这一行。
    add_listener = getattr(runtime, "add_event_listener", None)
    if callable(add_listener): add_listener(link.on_runtime_event)
    link.start()
    return link


def main(argv: list[str] | None = None) -> int:
    changed_proxy_variables = configure_direct_network_env()
    if changed_proxy_variables:
        log.info("上位机已设为直连；环境变量名: %s", ", ".join(changed_proxy_variables))
    parser = argparse.ArgumentParser(description="Xiaozhi robot local Web UI (§9)")
    parser.add_argument("--host", default=None, help="bind address (default: config ui.host or 127.0.0.1)")
    parser.add_argument("--port", type=int, default=None, help="port; 0 = random (default: config ui.port or 8080)")
    parser.add_argument("--config", default="config.json")
    args = parser.parse_args(argv)

    try:
        config_path = os.path.abspath(args.config)
        cfg = _read_config_file(config_path)
        ctx = build_ctx(config_path)
    except (OSError, ValueError) as exc:
        log.error("%s", exc)
        return 2
    ui_cfg = cfg.get("ui") or {}
    host = args.host or str(ui_cfg.get("host") or DEFAULT_HOST)
    port_cfg = ui_cfg.get("port")
    port = args.port if args.port is not None else (int(port_cfg) if port_cfg is not None else DEFAULT_PORT)

    runtime = AppRuntime(ctx["pipeline"])
    ctx["runtime"] = runtime
    device_link = attach_device_link(ctx)
    server = make_server(host, port, ctx)
    ui_settings = shutdown_settings(cfg)
    if ui_settings["auto_shutdown_on_close"]:
        log.info("关闭网页将自动退出服务（心跳超时 %.0fs / 关页宽限 %.0fs）",
                 ui_settings["heartbeat_timeout_sec"], ui_settings["close_grace_sec"])
    else:
        log.info("自动关闭已禁用（ui.auto_shutdown_on_close=false）")
    log.info("UI listening on http://%s:%d", host, server.server_address[1])
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log.info("shutdown requested (Ctrl+C)")
    finally:
        server.server_close()
        device_link.close()
        runtime_stopped = False
        try:
            runtime.close()
            runtime_stopped = True
        except TimeoutError as exc:
            log.error("runtime shutdown timed out; leaving store open to prevent late writes: %s", exc)
        store = ctx.get("store")
        if runtime_stopped and isinstance(store, MemoryStore):
            store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
