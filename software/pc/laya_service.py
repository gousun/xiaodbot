"""Resident Laya micro-service (ROBOT-PROCESSING-STAGE §2 / §4.5).

Laya runs as a standalone resident service in the Python environment selected
by ``robot.laya_python`` / ``LAYA_PYTHON`` and the PC application calls it over
HTTP via :mod:`laya_client`. A cold checkpoint load costs ~69s while a warm
decision costs ~26ms, hence "resident": checkpoints are preloaded at startup
and every request pays none of that.

Endpoints (default ``127.0.0.1:7861``):

* ``GET  /health`` -> ``{"ok": true, "loaded": [...], "device": "...", "pid": n}``
* ``POST /decide`` -> ``{"ok": true, "answers": {...}, "routing": {...},
  "shortlist": {...}|null, "latency_ms": n}``; client errors answer 400,
  server errors 500, and a bad request never takes the process down.
* ``POST /embed`` (0039) -> ``{"ok": true, "dim": n, "vectors": [[...], ...]}``;
  embeds a list of texts with the resident encoder for semantic recall.
  ``embed_fn`` unavailable answers ``{"ok": false, "error": ...}`` (400) and
  the client falls back to local similarity.

HARD DESIGN RULE: ``laya`` / ``torch`` must never be imported at module top
level — only lazily inside :func:`build_router` / :func:`build_embed_fn` /
:func:`_predict_with_shortlist` — so the system Python can still import this
module (e.g. for static checks) without the venv.

Run with the Python environment that has Laya and its model dependencies::

    python laya_service.py --warmup

Stdlib only at import time (http.server / json / argparse / time), mirroring
:mod:`protocol` and :mod:`memory_store`.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import shlex
import shutil
import threading
import time
import traceback
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from proxy_env import configure_direct_network_env

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 7861
DEFAULT_MODELS = ("english", "multilingual")
DEFAULT_SHORTLIST_K = 20
MAX_BODY_BYTES = 4 * 1024 * 1024


def _log(message: str) -> None:
    """Timestamped log line to stdout (never to a file)."""
    stamp = datetime.now().isoformat(timespec="milliseconds")
    print(f"[laya_service {stamp}] {message}", flush=True)


def _log_exception_frames(exc: BaseException, *, context: str) -> None:
    """Log traceback locations without locals, environment values, or payloads."""
    frames = traceback.extract_tb(exc.__traceback__)
    if len(frames) > 24:
        _log(f"{context} traceback: showing last 24 of {len(frames)} frames")
        frames = frames[-24:]
    for frame in frames:
        _log(f"{context} traceback frame: {frame.filename}:{frame.lineno} in {frame.name}")


_COMPILER_ENV_PREPARED = False


def _is_executable(path: str) -> bool:
    return os.path.isfile(path) and os.access(path, os.X_OK)


def _resolve_compiler_command(command: str) -> str | None:
    """Resolve a single compiler executable, without invoking a shell or probe."""
    try:
        parts = shlex.split(command)
    except ValueError:
        return None
    if len(parts) != 1 or not parts[0]:
        return None
    executable = parts[0]
    if os.path.dirname(executable):
        return os.path.abspath(executable) if _is_executable(executable) else None
    return shutil.which(executable)


def _conda_prefix_candidates() -> list[str]:
    """Find likely existing Conda prefixes without scanning outside known roots."""
    prefixes: list[str] = []
    seen: set[str] = set()

    def add(path: str | None) -> None:
        if not path:
            return
        normalized = os.path.abspath(os.path.expanduser(path))
        if normalized not in seen and os.path.isdir(normalized):
            seen.add(normalized)
            prefixes.append(normalized)

    add(os.environ.get("CONDA_PREFIX"))
    conda_exe = os.environ.get("CONDA_EXE")
    if conda_exe:
        conda_bin = os.path.dirname(os.path.abspath(conda_exe))
        add(os.path.dirname(conda_bin))

    # The active Laya process may inherit a Conda base bin on PATH without
    # CONDA_PREFIX. Infer only recognizable Conda roots from those PATH entries.
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        path = os.path.abspath(os.path.expanduser(entry or os.curdir))
        if os.path.basename(path) != "bin":
            continue
        root = os.path.dirname(path)
        if os.path.basename(root).lower() in {
            "miniforge", "miniforge3", "miniconda", "miniconda3",
            "anaconda", "anaconda3", "mambaforge", "mambaforge3",
        }:
            envs_dir = os.path.join(root, "envs")
            if os.path.isdir(envs_dir):
                try:
                    env_names = sorted(os.listdir(envs_dir), key=lambda name: (name != "cuda", name))
                except OSError:
                    env_names = []
                for env_name in env_names:
                    add(os.path.join(envs_dir, env_name))
            add(root)
    return prefixes


def _prepare_host_compiler_env() -> None:
    """Expose an existing native host C compiler to Triton in this Laya process.

    Triton builds a small CUDA driver helper through ``CC`` even when the model
    itself uses eager PyTorch and SDPA. This process-local setup avoids changing
    the parent robot or unrelated processes.
    """
    global _COMPILER_ENV_PREPARED
    if _COMPILER_ENV_PREPARED:
        return
    _COMPILER_ENV_PREPARED = True

    configured_cc = os.environ.get("CC")
    if configured_cc is not None:
        compiler = _resolve_compiler_command(configured_cc)
        if compiler is None:
            _log("host compiler mode: explicit CC is unavailable; leaving it unchanged")
        else:
            compiler_bin = os.path.dirname(compiler)
            path_entries = os.environ.get("PATH", "").split(os.pathsep)
            if compiler_bin not in path_entries:
                os.environ["PATH"] = compiler_bin + os.pathsep + os.environ.get("PATH", "")
            _log("host compiler mode: explicit CC available")
        return

    path_compiler = next((shutil.which(name) for name in ("cc", "gcc", "clang") if shutil.which(name)), None)
    if path_compiler:
        _log("host compiler mode: available on PATH")
        return

    if platform.system() != "Linux" or platform.machine().lower() not in {"x86_64", "amd64"}:
        _log("host compiler mode: no PATH compiler; Conda native compiler discovery skipped on this platform")
        return

    compiler_names = ("x86_64-conda-linux-gnu-gcc", "gcc", "cc", "clang")
    for prefix in _conda_prefix_candidates():
        for name in compiler_names:
            candidate = os.path.join(prefix, "bin", name)
            if _is_executable(candidate):
                compiler_bin = os.path.dirname(candidate)
                os.environ["CC"] = candidate
                os.environ["PATH"] = compiler_bin + os.pathsep + os.environ.get("PATH", "")
                _log("host compiler mode: auto-selected existing Linux x86_64 Conda compiler")
                return
    _log("host compiler mode: no PATH or discovered Conda compiler; leaving compile settings unchanged")


# --- decision core -------------------------------------------------------

def handle_decide(payload: dict[str, Any], router: Any, embed_fn: Any = None) -> dict[str, Any]:
    """Answer one ``/decide`` payload; raises ``ValueError`` for client errors.

    ``router`` only needs ``predict(state, questions, **kw)`` — the real
    :class:`laya.Router` or any test double.  ``embed_fn`` (optional) enables
    embedding pre-filtering for high-cardinality choice questions through
    ``laya.shortlist.predict_shortlist``; without it a requested shortlist is
    skipped (reported, not fatal) so test doubles keep working.
    """
    if not isinstance(payload, dict):
        raise ValueError("payload must be a JSON object")
    state = payload.get("state")
    if not isinstance(state, (str, dict, list)):
        raise ValueError("'state' must be a string, object or list")
    questions = payload.get("questions")
    if not isinstance(questions, dict) or not questions:
        raise ValueError("'questions' must be a non-empty object")
    model = payload.get("model")
    if model is not None and not isinstance(model, str):
        raise ValueError("'model' must be null or a string")
    shortlist = _parse_shortlist(payload.get("shortlist"))

    kwargs: dict[str, Any] = {}
    if model is not None:
        kwargs["model"] = model
    started = time.perf_counter()
    if shortlist is not None and shortlist["enabled"]:
        result, shortlist_meta = _predict_with_shortlist(
            state, questions, router, embed_fn, shortlist["k"], kwargs
        )
    else:
        result = router.predict(state, questions, **kwargs)
        shortlist_meta = None
    latency_ms = int((time.perf_counter() - started) * 1000)

    return {
        "ok": True,
        "answers": result.get("answers", {}),
        "routing": result.get("routing", {}),
        "shortlist": shortlist_meta,
        "latency_ms": latency_ms,
    }


def _parse_shortlist(raw: Any) -> dict[str, Any] | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError("'shortlist' must be an object when present")
    enabled = raw.get("enabled", False)
    if not isinstance(enabled, bool):
        raise ValueError("'shortlist.enabled' must be a boolean")
    k = raw.get("k", DEFAULT_SHORTLIST_K)
    if isinstance(k, bool) or not isinstance(k, int) or k < 1:
        raise ValueError("'shortlist.k' must be a positive integer")
    return {"enabled": enabled, "k": k}


def handle_embed(payload: dict[str, Any], embed_fn: Any) -> dict[str, Any]:
    """Answer one ``/embed`` payload (0039); raises ``ValueError`` for client errors.

    ``embed_fn`` is Laya's own encoder (built by :func:`build_embed_fn`); when
    the service started without one this raises ``ValueError`` -> HTTP 400 with
    ``ok: false`` and the client falls back to local similarity.  Read-only:
    nothing touches the store or the checkpoints."""
    if not isinstance(payload, dict):
        raise ValueError("payload must be a JSON object")
    texts = payload.get("texts")
    if not isinstance(texts, list) or not texts or not all(isinstance(t, str) for t in texts):
        raise ValueError("'texts' must be a non-empty list of strings")
    if embed_fn is None:
        raise ValueError("embed_fn unavailable on this service")
    vectors = embed_fn(texts)
    if vectors is None:
        raise ValueError("encoder returned nothing")
    # 0039 修复：Laya 的 encoder 常常返回 numpy 数组——可能是 2-D 数组
    # （整个批次一个 array），也可能把每个向量变成 np.ndarray。这两种都既不是
    # list 也不是 list[list]，原先的 isinstance 检查会把它们误判成
    # "encoder returned a non-list vector"（线上就是这个 400）。
    # 先统一用 .tolist() 归一化，再走原来的类型校验。
    if hasattr(vectors, "tolist"):
        vectors = vectors.tolist()
    if not isinstance(vectors, (list, tuple)):
        vectors = [vectors]  # 单条模式（encoder 返回一个向量）→ 包一层
    normalized: list[list[float]] = []
    for vector in vectors:
        if hasattr(vector, "tolist"):
            vector = vector.tolist()
        if not isinstance(vector, (list, tuple)):
            raise ValueError("encoder returned a non-list vector")
        normalized.append([float(x) for x in vector])
    if not normalized or len(set(len(v) for v in normalized)) != 1:
        raise ValueError("encoder returned ragged or empty vectors")
    return {"ok": True, "dim": len(normalized[0]), "vectors": normalized}


def _predict_with_shortlist(
    state: Any,
    questions: dict[str, Any],
    router: Any,
    embed_fn: Any,
    k: int,
    kwargs: dict[str, Any],
) -> tuple[dict[str, Any], Any]:
    """Predict with embedding pre-filtering; returns ``(result, shortlist_meta)``."""
    if embed_fn is None:
        # No encoder available (test double or failed embed_fn build): answer
        # without pre-filtering rather than failing the request.
        result = router.predict(state, questions, **kwargs)
        return result, {"skipped": True, "reason": "embed_fn unavailable"}
    from laya import shortlist as laya_shortlist  # lazy: laya venv only

    result = laya_shortlist.predict_shortlist(router, state, questions, embed_fn, k=int(k), **kwargs)
    return result, result.get("shortlist")


# --- real router construction (laya venv only) ---------------------------

def build_router(preload: bool = True, device: str | None = None) -> Any:
    """Build the real :class:`laya.Router`; MUST run inside the laya venv.

    ``laya``/``torch`` are imported here (never at module top level).  With
    ``device=None`` CUDA is used when available, else CPU.  ``preload``
    builds the two resident checkpoints so no request pays the ~69s cold load.
    """
    _prepare_host_compiler_env()
    import torch  # lazy: laya venv only
    from laya import Router  # lazy: laya venv only

    resolved = device or ("cuda" if torch.cuda.is_available() else "cpu")
    _log(f"building laya Router (device={resolved})")
    router = Router(device=resolved)
    if preload:
        _log(f"preloading checkpoints {list(DEFAULT_MODELS)} (cold load ~69s)...")
        started = time.perf_counter()
        router.preload(list(DEFAULT_MODELS))
        _log(f"preloaded {router.loaded} in {time.perf_counter() - started:.1f}s")
    return router


def build_embed_fn(router: Any) -> Any:
    """Build the shortlist embed_fn from an already-resident checkpoint.

    Uses Laya's own encoder (``laya.shortlist.embed_fn_from_agent``) so no
    second embedding model is needed (design §4.5).
    """
    from laya import shortlist as laya_shortlist  # lazy: laya venv only

    agent = router.load(DEFAULT_MODELS[0])
    return laya_shortlist.embed_fn_from_agent(agent)


def warmup(router: Any) -> None:
    """One trivial prediction per checkpoint so the first real request is fast."""
    questions = {"warmup": {"type": "noul", "instructions": "Warmup call; the statement is true."}}
    # One English and one Chinese state: language routing then touches both
    # resident checkpoints (english / multilingual).
    for state in ("Hello there, this is a warmup call.", "你好呀，这是一次预热调用。"):
        started = time.perf_counter()
        result = router.predict(state, questions)
        model = result.get("routing", {}).get("model")
        _log(f"warmup done in {(time.perf_counter() - started) * 1000:.0f}ms (model={model})")


# --- HTTP layer ----------------------------------------------------------

class LayaService(ThreadingHTTPServer):
    """Threading HTTP server carrying the router and embed_fn."""

    daemon_threads = True

    def __init__(self, address: tuple[str, int], router: Any, embed_fn: Any) -> None:
        super().__init__(address, LayaRequestHandler)
        self.router = router
        self.embed_fn = embed_fn
        self.device = getattr(router, "device", None) or "unknown"
        self.inference_lock = threading.Lock()
        self.ready = bool(getattr(router, "loaded", None))
        self.embed_ready = embed_fn is not None
        self.warmup_status = "not_requested"
        self.warmup_error: str | None = None
        self.last_stage = "startup"
        self.last_success: float | None = None
        self.last_error: str | None = None


class LayaRequestHandler(BaseHTTPRequestHandler):
    server_version = "LayaService/1.0"

    def do_GET(self) -> None:  # noqa: N802 - http.server API name
        if self.path.split("?")[0] != "/health":
            self._send_json(404, _error_body(f"unknown endpoint: {self.path}", "NotFound"))
            return
        loaded = list(getattr(self.server.router, "loaded", []) or [])
        ready = bool(getattr(self.server, "ready", bool(loaded)))
        self._send_json(
            200,
            {"ok": ready, "live": True, "ready": ready,
             "embed_ready": bool(getattr(self.server, "embed_ready", False)),
             "warmup_status": getattr(self.server, "warmup_status", "unknown"),
             "warmup_error": getattr(self.server, "warmup_error", None),
             "last_stage": getattr(self.server, "last_stage", "unknown"),
             "last_success": getattr(self.server, "last_success", None),
             "last_error": getattr(self.server, "last_error", None),
             "loaded": loaded, "device": self.server.device, "pid": os.getpid()},
        )

    def do_POST(self) -> None:  # noqa: N802 - http.server API name
        path = self.path.split("?")[0]
        if path not in ("/decide", "/embed"):
            self._send_json(404, _error_body(f"unknown endpoint: {self.path}", "NotFound"))
            return
        try:
            payload = self._read_json_body()
        except ValueError as exc:
            self._send_json(400, _error_body(str(exc), "BadRequest"))
            return
        try:
            self.server.last_stage = "decide" if path == "/decide" else "embed"
            if not self.server.inference_lock.acquire(blocking=False):
                self._send_json(503, _error_body("inference busy", "Busy"))
                return
            try:
                if path == "/decide":
                    result = handle_decide(payload, self.server.router, self.server.embed_fn)
                else:
                    result = handle_embed(payload, self.server.embed_fn)
                self.server.last_success = time.time()
                self.server.last_error = None
            finally:
                self.server.inference_lock.release()
        except ValueError as exc:  # client mistake (bad questions, unknown model...)
            self._send_json(400, _error_body(str(exc), "ValueError"))
            return
        except Exception as exc:  # never let one request take the process down
            self.server.last_error = f"{type(exc).__name__}: {exc}"
            _log(f"{path} failed: {type(exc).__name__}: {exc}")
            self._send_json(500, _error_body(f"{type(exc).__name__}: {exc}", type(exc).__name__))
            return
        self._send_json(200, result)

    def _read_json_body(self) -> dict[str, Any]:
        header = self.headers.get("Content-Length")
        try:
            length = int(header) if header is not None else 0
        except ValueError:
            raise ValueError("invalid Content-Length header")
        if length <= 0:
            raise ValueError("request body is required")
        if length > MAX_BODY_BYTES:
            raise ValueError("request body too large")
        raw = self.rfile.read(length)
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"body is not valid JSON: {exc}")
        if not isinstance(payload, dict):
            raise ValueError("body must be a JSON object")
        return payload

    def _send_json(self, status: int, body: dict[str, Any]) -> None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - stdlib signature
        _log("%s - %s" % (self.address_string(), format % args))


def _error_body(message: str, error_type: str) -> dict[str, Any]:
    return {"ok": False, "error": message, "error_type": error_type}


# --- entry point ---------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    changed_proxy_variables = configure_direct_network_env()
    if changed_proxy_variables:
        _log("上位机已设为直连；环境变量名: "
             + ", ".join(changed_proxy_variables))
    parser = argparse.ArgumentParser(description="Resident Laya decision service (127.0.0.1:7861)")
    parser.add_argument("--host", default=DEFAULT_HOST, help="bind address (default %(default)s)")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="port (default %(default)s)")
    parser.add_argument("--device", default=None, help="cuda / cpu (default: auto)")
    parser.add_argument("--no-preload", action="store_true", help="skip checkpoint preloading")
    parser.add_argument("--warmup", action="store_true", help="run one warmup prediction per checkpoint")
    args = parser.parse_args(argv)

    _log(f"laya_service starting (pid={os.getpid()})")
    router = build_router(preload=not args.no_preload, device=args.device)
    embed_fn = None
    try:
        embed_fn = build_embed_fn(router)
        _log("shortlist embed_fn ready")
    except Exception as exc:
        _log(f"embed_fn unavailable, shortlist disabled: {type(exc).__name__}: {exc}")

    warmup_status = "running" if args.warmup else "not_requested"
    warmup_error = None
    if args.warmup:
        try:
            warmup(router)
            warmup_status = "ready"
        except Exception as exc:
            warmup_status = "failed"
            warmup_error = f"{type(exc).__name__}: {exc}"
            _log(f"warmup failed (continuing): {type(exc).__name__}: {exc}")
            _log_exception_frames(exc, context="warmup")

    server = LayaService((args.host, args.port), router, embed_fn)
    server.ready = bool(getattr(router, "loaded", None)) and warmup_status != "failed"
    server.warmup_status = warmup_status
    server.warmup_error = warmup_error
    server.last_error = warmup_error
    _log(f"listening on http://{args.host}:{args.port} (device={server.device})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        _log("shutdown requested (Ctrl+C)")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
