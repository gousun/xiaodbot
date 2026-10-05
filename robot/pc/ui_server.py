"""Local Web UI server (ROBOT-PROCESSING-STAGE §9 / §9.1).

Stdlib only (http.server / json / urllib / argparse): no Flask, no FastAPI.
Design: ALL business logic lives in the pure :class:`ApiRouter.handle`
(``method, path, query, body, ctx) -> (status, payload)``) so tests exercise
endpoints without opening a socket; the HTTP handler only parses and
forwards.  ``ctx`` carries ``pipeline`` / ``store`` / ``agent`` /
``laya_health`` (callable or value) / ``builtins`` / ``idle_interval_sec``.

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
import os
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Mapping
from urllib.parse import parse_qs, unquote, urlparse

import action_model
from agent_brain import AgentBrain, normalize_idle_interval
from laya_client import LayaClient
from memory_store import MemoryStore
from pipeline import ProcessingPipeline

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
    ".json": "application/json; charset=utf-8",
}


class _ClientError(Exception):
    """Raised by the router for request mistakes; maps to HTTP 400."""


# --- settings panel (0013): config read/mask/write ----------------------------

_KEY_ELLIPSIS = "…"

# Groups/fields the settings panel may touch; anything else -> 400.
_CONFIG_GROUPS: dict[str, set[str]] = {
    "asr": {"provider", "base_url", "api_key", "model", "language"},
    "tts": {"provider", "base_url", "api_key", "model", "voice"},
    "llm": {"base_url", "api_key", "model", "temperature", "thinking", "system_prompt"},
    "agent": {"base_url", "api_key", "model", "thinking", "idle_interval_sec"},
    "laya": {"base_url", "enabled", "timeout"},
}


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
        stats = pipeline.stats() if pipeline is not None else dict(ctx["store"].stats())
        # 0040：待处理动作数量（只读不取走，供 UI 决定何时拉取）；
        # getattr 容错：旧测试替身没有该方法时视为 0。
        count_fn = getattr(pipeline, "pending_action_count", None)
        return 200, {
            "ok": True,
            "stats": stats,
            "laya": self._laya_health(ctx),
            "agent": {
                # 0021 (R6)：无论 ctx 里是不是未夹取的裸配置，对外一律给夹取后的值
                "idle_interval_sec": normalize_idle_interval(ctx.get("idle_interval_sec")),
                "last_idle_ts": stats.get("last_idle_ts"),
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
            raise RuntimeError("pipeline is not configured")
        take = getattr(pipeline, "take_pending_actions", None)
        items = list(take()) if callable(take) else []
        return 200, {"ok": True, "actions": items}

    def _api_persona(self, ctx: Mapping[str, Any], query: dict,
                     payload: dict) -> tuple[int, dict]:
        """0043：只读人格展示——文本 + 版本号 + 今日改进次数（不提供写接口，
        人格只由 idle 进化改写）。"""
        store = ctx.get("store")
        if store is None:
            raise RuntimeError("store is not configured")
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
        text = payload.get("text")
        if not isinstance(text, str) or not text.strip():
            raise _ClientError("field 'text' must be a non-empty string")
        history = payload.get("history")
        if not isinstance(history, list):
            history = None
        pipeline = ctx.get("pipeline")
        if pipeline is None:
            raise RuntimeError("pipeline is not configured")
        result = pipeline.process(text, history=history)
        # 契约上 process() 返回 ProcessResult(dataclass)；同时容忍 Mapping，
        # 避免下游换成 dict 时整个端点 500（Lead 冒烟时踩到）。
        if dataclasses.is_dataclass(result) and not isinstance(result, type):
            body = dataclasses.asdict(result)
        elif isinstance(result, Mapping):
            body = dict(result)
        else:
            raise RuntimeError("pipeline.process() must return a dataclass or a mapping")
        return 200, {"ok": True, "result": body}

    def _api_config_get(self, ctx: Mapping[str, Any], query: dict, payload: dict) -> tuple[int, dict]:
        """config.json content with every api_key MASKED (never the real key)."""
        path = str(ctx.get("config_path") or "config.json")
        cfg = _read_config_file(path)
        return 200, {"ok": True, "config": _mask_config(cfg), "path": path}

    def _api_config_post(self, ctx: Mapping[str, Any], query: dict, payload: dict) -> tuple[int, dict]:
        """Partial update of the whitelisted config groups.

        Rules: unknown group/field -> 400; a masked-looking api_key means
        "keep the stored key"; write is atomic (tmp file + os.replace) and
        read-modify-write so unknown keys in the file survive.
        """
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
        cfg = _read_config_file(path)
        updated: list[str] = []
        key_changed = False
        for group, fields in payload.items():
            target = cfg.setdefault(group, {})
            if not isinstance(target, dict):
                target = cfg[group] = {}
            for field, value in fields.items():
                if field == "api_key" and _looks_masked(value):
                    continue  # 打码值 = 不修改
                if group == "agent" and field == "idle_interval_sec":
                    # 0021 (R6)：非法值 400（显式报错好过静默回落）；数字先取整再夹到 >=60 落盘
                    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
                        raise _ClientError("agent.idle_interval_sec must be a number of seconds")
                    try:
                        float(value)
                    except (TypeError, ValueError):
                        raise _ClientError(f"agent.idle_interval_sec must be a number, got {value!r}")
                    value = normalize_idle_interval(value)
                if target.get(field) != value:
                    updated.append(f"{group}.{field}")
                    if field == "api_key":
                        key_changed = True
                target[field] = value

        data = json.dumps(cfg, ensure_ascii=False, indent=2)
        tmp_path = path + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as fh:
            fh.write(data)
        os.replace(tmp_path, path)  # 原子写：无 .tmp 残留
        return 200, {"ok": True, "updated": updated, "restart_required": key_changed}

    def _api_memory_tree(self, ctx: Mapping[str, Any], query: dict, payload: dict) -> tuple[int, dict]:
        return 200, {"ok": True, "tree": ctx["store"].tree()}

    def _api_memory_search(self, ctx: Mapping[str, Any], query: dict, payload: dict) -> tuple[int, dict]:
        q = str(query.get("q") or "").strip()
        if not q:
            raise _ClientError("query parameter 'q' is required")
        try:
            limit = int(query.get("limit", 20))
        except (TypeError, ValueError):
            limit = 20
        limit = max(1, min(limit, 100))
        return 200, {"ok": True, "memories": ctx["store"].search_memories(q, limit=limit)}

    def _api_memory_node(self, ctx: Mapping[str, Any], query: dict, payload: dict) -> tuple[int, dict]:
        path = str(query.get("path") or "").strip()
        if not path:
            raise _ClientError("query parameter 'path' is required")
        return 200, {"ok": True, "memories": ctx["store"].find_memories(path)}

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
        memory = ctx["store"].get_memory(memory_id)  # action_json already deserialized
        if memory is None:
            return 404, {"ok": False, "error": f"memory {memory_id} not found"}
        return 200, {"ok": True, "memory": memory}

    def _api_agent_organize(self, ctx: Mapping[str, Any], query: dict, payload: dict) -> tuple[int, dict]:
        agent = ctx.get("agent")
        if agent is None:
            raise RuntimeError("agent is not configured")
        result = agent.organize("manual")
        return 200, {"ok": True, **(result if isinstance(result, dict) else {})}

    def _api_agent_jobs(self, ctx: Mapping[str, Any], query: dict, payload: dict) -> tuple[int, dict]:
        try:
            limit = int(query.get("limit", 20))
        except (TypeError, ValueError):
            limit = 20
        limit = max(1, min(limit, 100))
        return 200, {"ok": True, "jobs": ctx["store"].recent_agent_jobs(limit=limit)}

    def _api_action_builtins(self, ctx: Mapping[str, Any], query: dict, payload: dict) -> tuple[int, dict]:
        actions = ctx.get("builtins")
        if not isinstance(actions, dict) or not actions:
            actions = action_model.builtin_actions()
        return 200, {"ok": True, "actions": actions}

    def _api_idle_tick(self, ctx: Mapping[str, Any], query: dict, payload: dict) -> tuple[int, dict]:
        pipeline = ctx.get("pipeline")
        if pipeline is None:
            raise RuntimeError("pipeline is not configured")
        result = pipeline.maybe_run_idle()
        if result is None:
            return 200, {"ok": True, "ran": False}
        return 200, {"ok": True, "ran": True, "result": result}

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
    except (OSError, json.JSONDecodeError):
        return {}
    return cfg if isinstance(cfg, dict) else {}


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
    cfg = _read_config_file(config_path)
    memory_cfg = cfg.get("memory") or {}
    store = MemoryStore(db_path=str(memory_cfg.get("db_path") or "memory.db"))
    pipeline = ProcessingPipeline(store, config=cfg)
    agent = AgentBrain(store, config=cfg)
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
        "pipeline": pipeline,
        "store": store,
        "agent": agent,
        "laya_health": laya_health,
        "builtins": action_model.builtin_actions(),
        "idle_interval_sec": normalize_idle_interval((cfg.get("agent") or {}).get("idle_interval_sec")),
        "config_path": config_path,
        "shutdown": ShutdownState(),  # 0044：心跳/关页信标状态
    }
    ctx.update(shutdown_settings(cfg))
    return ctx


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Xiaozhi robot local Web UI (§9)")
    parser.add_argument("--host", default=None, help="bind address (default: config ui.host or 127.0.0.1)")
    parser.add_argument("--port", type=int, default=None, help="port; 0 = random (default: config ui.port or 8080)")
    parser.add_argument("--config", default="config.json")
    args = parser.parse_args(argv)

    cfg = _read_config_file(args.config)
    ui_cfg = cfg.get("ui") or {}
    host = args.host or str(ui_cfg.get("host") or DEFAULT_HOST)
    port_cfg = ui_cfg.get("port")
    port = args.port if args.port is not None else (int(port_cfg) if port_cfg is not None else DEFAULT_PORT)

    ctx = build_ctx(args.config)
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
        store = ctx.get("store")
        if isinstance(store, MemoryStore):
            store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
