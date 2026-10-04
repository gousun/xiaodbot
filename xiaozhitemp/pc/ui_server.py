"""Local Web UI server (ROBOT-PROCESSING-STAGE §9 / §9.1).

Stdlib only (http.server / json / urllib / argparse): no Flask, no FastAPI.
Design: ALL business logic lives in the pure :class:`ApiRouter.handle`
(``method, path, query, body, ctx) -> (status, payload)``) so tests exercise
endpoints without opening a socket; the HTTP handler only parses and
forwards.  ``ctx`` carries ``pipeline`` / ``store`` / ``agent`` /
``laya_health`` (callable or value) / ``builtins`` / ``idle_interval_sec``.

Endpoints: GET /api/state, POST /api/input, POST /api/satisfaction,
GET /api/memory/tree, GET /api/memory/search?q=, GET /api/memory/node?path=,
GET /api/memory/{id}, POST /api/agent/organize, GET /api/agent/jobs?limit=,
GET /api/action/builtins, POST /api/idle/tick.  Static files come from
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
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Mapping
from urllib.parse import parse_qs, unquote, urlparse

import action_model
from agent_brain import AgentBrain
from laya_client import LayaClient
from memory_store import MemoryStore
from pipeline import ProcessingPipeline

log = logging.getLogger("xiaozhi.ui")

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8080
WEB_ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")

_CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".svg": "image/svg+xml",
    ".json": "application/json; charset=utf-8",
}


class _ClientError(Exception):
    """Raised by the router for request mistakes; maps to HTTP 400."""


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
            ("POST", "/api/satisfaction"): self._api_satisfaction,
            ("GET", "/api/memory/tree"): self._api_memory_tree,
            ("GET", "/api/memory/search"): self._api_memory_search,
            ("GET", "/api/memory/node"): self._api_memory_node,
            ("POST", "/api/agent/organize"): self._api_agent_organize,
            ("GET", "/api/agent/jobs"): self._api_agent_jobs,
            ("GET", "/api/action/builtins"): self._api_action_builtins,
            ("POST", "/api/idle/tick"): self._api_idle_tick,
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
        return 200, {
            "ok": True,
            "stats": stats,
            "laya": self._laya_health(ctx),
            "agent": {
                "idle_interval_sec": int(ctx.get("idle_interval_sec", 600)),
                "last_idle_ts": stats.get("last_idle_ts"),
            },
            "counts": {
                "index_nodes": stats.get("index_nodes", 0),
                "memories": stats.get("memories", 0),
                "hits": stats.get("hits", 0),
                "agent_jobs": stats.get("agent_jobs", 0),
            },
            "builtin_actions": len(ctx.get("builtins") or {}),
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

    def _api_satisfaction(self, ctx: Mapping[str, Any], query: dict, payload: dict) -> tuple[int, dict]:
        ok = payload.get("ok")
        if not isinstance(ok, bool):
            raise _ClientError("field 'ok' must be a boolean")
        if payload.get("memory_id") is None:
            raise _ClientError("field 'memory_id' is required")
        pipeline = ctx.get("pipeline")
        if pipeline is None:
            raise RuntimeError("pipeline is not configured")
        result = pipeline.record_satisfaction(
            payload["memory_id"],
            ok,
            feedback=str(payload.get("feedback") or ""),
            user_text=str(payload.get("user_text") or ""),
        )
        if isinstance(result, dict) and result.get("error"):
            return 400, {"ok": False, "error": str(result["error"])}
        return 200, {"ok": True, **(result if isinstance(result, dict) else {})}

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
    """Bind the UI server; ``port=0`` picks a random free port (tests)."""
    return UiHTTPServer((host, int(port)), ctx, web_root or WEB_ROOT)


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

    return {
        "pipeline": pipeline,
        "store": store,
        "agent": agent,
        "laya_health": laya_health,
        "builtins": action_model.builtin_actions(),
        "idle_interval_sec": int((cfg.get("agent") or {}).get("idle_interval_sec") or 600),
    }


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
