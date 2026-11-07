"""One-click launcher for the complete agent architecture.

Responsibilities (spec F):

* probe the local model port and reuse it only when the identity/health/model
  alias actually match; an unknown occupant is reported, never reused and
  never killed;
* start only the services this run owns, with a sanitized environment
  (no cloud credentials inheritance), hidden windows and no duplicates;
* stop only what this run owns — a reused model process survives;
* bounded shutdown with a fixed error code and no orphan children;
* a testable SQLite backup entry (WAL-inclusive) that never overwrites the
  live database.

``check``/``dry-run`` are pure read-only planning steps.
"""
from __future__ import annotations

import http.client
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

__all__ = [
    "BackupResult",
    "Launcher",
    "ServiceSpec",
    "backup_sqlite",
    "sanitized_env",
]

# Environment keys that are safe to pass to child processes. Everything else
# (cloud API keys, DPAPI paths, device tokens) is dropped explicitly.
ENV_ALLOWLIST = (
    "PATH", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "TEMP", "TMP", "USERPROFILE",
    "LOCALAPPDATA", "APPDATA", "COMSPEC", "PATHEXT", "NUMBER_OF_PROCESSORS",
    "PROCESSOR_ARCHITECTURE", "PYTHONPATH", "PYTHONUTF8", "PYTHONIOENCODING",
    "PYTHONHASHSEED", "OS", "HOMEDRIVE", "HOMEPATH",
)
SECRET_MARKERS = ("TOKEN", "API_KEY", "SECRET", "PASSWORD", "CREDENTIAL",
                  "CLOUDFLARE", "DPAPI")

MODEL_ALIAS = "xiaod-action"
SERVICE_ID = "xiaod-pc-agent"
SERVICE_PROTOCOL = "xiaod.final.service/2"
READY_TIMEOUT_S = 20.0
STOP_TIMEOUT_S = 8.0


def _normalize_path(value: str) -> str:
    return str(value).replace("\\", "/").rstrip("/").lower()


def sanitized_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Child env: allowlist only, never any cloud credential."""
    base = {key: os.environ[key] for key in ENV_ALLOWLIST if key in os.environ}
    for key, value in (extra or {}).items():
        if any(marker in key.upper() for marker in SECRET_MARKERS):
            continue
        base[str(key)] = str(value)
    return base


@dataclass(frozen=True)
class ServiceSpec:
    name: str
    argv: tuple[str, ...]
    host: str = "127.0.0.1"
    port: int = 0
    health_path: str = "/v1/models"
    expect_alias: str | None = None
    # Full-service identity: the API port is only reused when the payload
    # proves it is our service/protocol (a bare HTTP 200 is never enough, so a
    # running trial_no_memory or an unknown occupant is refused, not adopted).
    expect_service: str | None = None
    expect_protocol: str | None = None
    # Local model identity: /props exposes the loaded GGUF path when available.
    expect_model_path: str | None = None
    props_path: str = "/props"
    env: tuple[tuple[str, str], ...] = ()


@dataclass
class BackupResult:
    ok: bool
    backup_path: str | None = None
    error: str | None = None
    source_rows: dict[str, int] = field(default_factory=dict)
    backup_rows: dict[str, int] = field(default_factory=dict)
    schema_match: bool = False


def _table_counts(conn: sqlite3.Connection) -> dict[str, int]:
    names = [row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
    counts: dict[str, int] = {}
    for name in names:
        try:
            counts[name] = int(conn.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0])
        except sqlite3.Error:
            counts[name] = -1
    return counts


def backup_sqlite(db_path: str | Path, backup_dir: str | Path) -> BackupResult:
    """SQLite online backup (includes committed WAL) into a separate directory.

    Never writes the source database; never overwrites an existing backup with
    a stale snapshot (unique timestamped file name).
    """
    source = Path(db_path)
    target_dir = Path(backup_dir)
    if not source.is_file():
        return BackupResult(False, error="source_missing")
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return BackupResult(False, error=f"backup_dir_unwritable:{exc}")
    stamp = time.strftime("%Y%m%d-%H%M%S")
    target = target_dir / f"{source.stem}-{stamp}-{os.getpid()}.sqlite3"
    if target.exists():
        return BackupResult(False, error="backup_exists")
    src = dst = None
    try:
        src = sqlite3.connect(str(source))
        dst = sqlite3.connect(str(target))
        src.backup(dst)                    # WAL-committed content included
        dst.execute("PRAGMA wal_checkpoint(FULL)")
        source_rows = _table_counts(src)
        backup_rows = _table_counts(dst)
        schema_match = source_rows.keys() == backup_rows.keys()
        dst.close()
        dst = None
        src.close()
        src = None
        # Verify the backup opens independently.
        check = sqlite3.connect(str(target))
        try:
            _table_counts(check)
        finally:
            check.close()
        return BackupResult(True, backup_path=str(target), source_rows=source_rows,
                            backup_rows=backup_rows, schema_match=schema_match)
    except Exception as exc:               # noqa: BLE001 - reported, never raised
        try:
            if dst is not None:
                dst.close()
        except Exception:
            pass
        try:
            if src is not None:
                src.close()
        except Exception:
            pass
        try:
            if target.exists():
                target.unlink()            # never leave a half-written backup
        except OSError:
            pass
        return BackupResult(False, error=f"backup_failed:{type(exc).__name__}")


class Launcher:
    """Owns child services and decides reuse/refuse per port identity."""

    def __init__(self, *, popen: Callable[..., Any] | None = None,
                 probe: Callable[[str, int, str], dict[str, Any] | None] | None = None,
                 now: Callable[[], float] = time.monotonic,
                 ready_timeout_s: float = READY_TIMEOUT_S) -> None:
        self._popen = popen or self._default_popen
        self._probe = probe or probe_http
        self._now = now
        self._ready_timeout_s = max(0.1, float(ready_timeout_s))
        self._owned: dict[str, subprocess.Popen[Any]] = {}
        self._lock = threading.RLock()

    # ------------------------------------------------------------- probing

    def probe_service(self, spec: ServiceSpec) -> dict[str, Any]:
        payload = self._probe(spec.host, spec.port, spec.health_path)
        if payload is None:
            return {"state": "free", "reuse": False}
        if not isinstance(payload, dict):
            return {"state": "unknown_occupant", "reuse": False}
        if spec.expect_alias is not None:
            models = payload.get("data")
            aliases = set()
            if isinstance(models, list):
                for entry in models:
                    if isinstance(entry, dict) and isinstance(entry.get("id"), str):
                        aliases.add(entry["id"])
            if spec.expect_alias not in aliases:
                return {"state": "unknown_occupant", "reuse": False,
                        "aliases": sorted(aliases)[:8]}
        if spec.expect_service is not None or spec.expect_protocol is not None:
            if payload.get("service") != spec.expect_service:
                return {"state": "unknown_occupant", "reuse": False,
                        "reason": "service_identity_mismatch",
                        "service": str(payload.get("service"))[:48]}
            if payload.get("protocol") != spec.expect_protocol:
                return {"state": "unknown_occupant", "reuse": False,
                        "reason": "protocol_mismatch",
                        "protocol": str(payload.get("protocol"))[:48]}
        if spec.expect_model_path is not None:
            props = self._probe(spec.host, spec.port, spec.props_path)
            if not isinstance(props, dict):
                return {"state": "unknown_occupant", "reuse": False,
                        "reason": "model_identity_unavailable"}
            loaded = props.get("model_path") or props.get("model")
            if isinstance(loaded, str) and loaded:
                if _normalize_path(loaded) != _normalize_path(spec.expect_model_path):
                    return {"state": "unknown_occupant", "reuse": False,
                            "reason": "model_path_mismatch"}
            else:
                return {"state": "unknown_occupant", "reuse": False,
                        "reason": "model_identity_unavailable"}
        return {"state": "healthy", "reuse": True, "payload_keys": sorted(
            payload.keys())[:8] if isinstance(payload, dict) else []}

    # --------------------------------------------------------------- plan

    def plan(self, specs: list[ServiceSpec]) -> dict[str, Any]:
        entries = []
        for spec in specs:
            status = self.probe_service(spec)
            action = "reuse" if status["reuse"] else (
                "start" if status["state"] == "free" else "refuse")
            entries.append({"name": spec.name, "port": spec.port,
                            "state": status["state"], "action": action})
        return {"ok": all(e["action"] != "refuse" for e in entries),
                "services": entries}

    def check(self, specs: list[ServiceSpec]) -> dict[str, Any]:
        return self.plan(specs)

    # -------------------------------------------------------------- start

    def start(self, specs: list[ServiceSpec], *, dry_run: bool = False) -> dict[str, Any]:
        planned = self.plan(specs)
        if not planned["ok"] and not dry_run:
            return {"ok": False, "error": "port_conflict", **planned}
        started: list[str] = []
        reused: list[str] = []
        by_name = {spec.name: spec for spec in specs}
        for entry in planned["services"]:
            if entry["action"] == "reuse":
                reused.append(entry["name"])
                continue
            if entry["action"] == "refuse":
                self._stop_all()
                return {"ok": False, "error": "port_conflict", **planned}
            if dry_run:
                continue
            spec = by_name[entry["name"]]
            try:
                child = self._popen(
                    list(spec.argv),
                    env=sanitized_env(dict(spec.env)),
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    stdin=subprocess.DEVNULL,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except Exception:
                self._stop_all()
                return {"ok": False, "error": "spawn_failed", "service": spec.name}
            with self._lock:
                self._owned[spec.name] = child
            started.append(spec.name)
        if dry_run:
            return {"ok": planned["ok"], "dry_run": True, "services": planned["services"],
                    "reused": reused, "would_start": [
                        e["name"] for e in planned["services"] if e["action"] == "start"]}
        # Wait for readiness; on failure, clean up only what we started.
        deadline = self._now() + self._ready_timeout_s
        pending = [by_name[name] for name in started]
        while pending and self._now() < deadline:
            pending = [spec for spec in pending
                       if not self.probe_service(spec)["reuse"]]
            if pending:
                time.sleep(0.1)
        if pending:
            self._stop_all()
            return {"ok": False, "error": "service_not_ready",
                    "pending": [spec.name for spec in pending]}
        return {"ok": True, "started": started, "reused": reused,
                "services": planned["services"]}

    # --------------------------------------------------------------- stop

    def stop(self) -> dict[str, Any]:
        with self._lock:
            owned = dict(self._owned)
            self._owned.clear()
        stopped: list[str] = []
        errors: list[str] = []
        error_reasons: dict[str, str] = {}
        for name, child in owned.items():
            try:
                if child.poll() is None:
                    if os.name == "nt" and isinstance(child, subprocess.Popen):
                        reason = self._stop_windows_process_tree(child)
                        if reason is not None:
                            errors.append(name)
                            error_reasons[name] = reason
                            with self._lock:
                                if name not in self._owned:
                                    self._owned[name] = child
                            continue
                    else:
                        child.terminate()
                        try:
                            child.wait(timeout=STOP_TIMEOUT_S)
                        except Exception:
                            child.kill()
                            try:
                                child.wait(timeout=2.0)
                            except Exception:
                                errors.append(name)
                                error_reasons[name] = "process_stop_failed"
                                with self._lock:
                                    if name not in self._owned:
                                        self._owned[name] = child
                                continue
                stopped.append(name)
            except Exception:
                errors.append(name)
                error_reasons[name] = "process_stop_failed"
                with self._lock:
                    if name not in self._owned:
                        self._owned[name] = child
        return {"ok": not errors, "stopped": stopped, "errors": errors,
                "error_reasons": error_reasons,
                "reused_survive": True}

    @staticmethod
    def _stop_windows_process_tree(child: Any) -> str | None:
        """Stop the exact owned Popen tree without first orphaning its children."""
        pid = getattr(child, "pid", None)
        if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
            return "process_tree_pid_unavailable"
        system_root = os.environ.get("SystemRoot") or os.environ.get("WINDIR")
        if not isinstance(system_root, str) or not system_root:
            return "process_tree_stop_unavailable"
        taskkill = Path(system_root) / "System32" / "taskkill.exe"
        if not taskkill.is_file():
            return "process_tree_stop_unavailable"
        deadline = time.monotonic() + STOP_TIMEOUT_S
        try:
            completed = subprocess.run(
                [str(taskkill), "/PID", str(pid), "/T", "/F"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=sanitized_env(),
                timeout=max(0.1, deadline - time.monotonic()),
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                check=False,
            )
        except subprocess.TimeoutExpired:
            return "process_tree_stop_timeout"
        except Exception:
            return "process_tree_stop_failed"
        if completed.returncode != 0 and child.poll() is None:
            return "process_tree_stop_failed"
        try:
            child.wait(timeout=max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            return "process_tree_stop_timeout"
        except Exception:
            return "process_tree_stop_failed"
        if child.poll() is None:
            return "process_tree_stop_timeout"
        return None

    def _stop_all(self) -> None:
        self.stop()

    @staticmethod
    def _default_popen(*args: Any, **kwargs: Any) -> Any:
        return subprocess.Popen(*args, **kwargs)


def probe_http(host: str, port: int, path: str,
               timeout: float = 1.0) -> dict[str, Any] | None:
    """Return decoded JSON from ``GET path`` or None when nothing listens."""
    if not isinstance(port, int) or port <= 0:
        return None
    conn = None
    try:
        conn = http.client.HTTPConnection(host, port, timeout=timeout)
        conn.request("GET", path)
        response = conn.getresponse()
        body = response.read(65536)
        if response.status != 200:
            return {"status": response.status}
        try:
            payload = json.loads(body.decode("utf-8", "replace"))
        except ValueError:
            return {"status": response.status}
        return payload if isinstance(payload, dict) else {"status": response.status}
    except (OSError, http.client.HTTPException):
        return None
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


DEFAULT_MODEL_SERVER = "F:/ai/llama-b8672-bin-win-cuda-13.1-x64/llama-server.exe"
DEFAULT_MODEL_FILE = ("F:/ai/llama-b8672-bin-win-cuda-13.1-x64/models/"
                      "Qwen3.5-4B-Q4_K_M.gguf")
LOCAL_MODEL_FILE = "llama_runtime.local.json"


def load_model_paths(project_dir: str) -> tuple[str, str]:
    """Native llama-server + GGUF paths.

    The ignored, non-sensitive deployment file (``llama_runtime.local.json``)
    wins when present; otherwise DEFAULT_MODEL_SERVER and DEFAULT_MODEL_FILE
    provide the native executable and model paths. No alias, no Python module.
    """
    server, model = DEFAULT_MODEL_SERVER, DEFAULT_MODEL_FILE
    candidate = Path(project_dir) / LOCAL_MODEL_FILE
    if candidate.is_file():
        try:
            data = json.loads(candidate.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        if isinstance(data, dict):
            for key, current in (("server_path", "server"), ("model_path", "model")):
                value = data.get(key)
                if isinstance(value, str) and value.strip():
                    if current == "server":
                        server = value.strip()
                    else:
                        model = value.strip()
    return server, model


def model_argv(server_path: str, model_path: str, model_port: int) -> tuple[str, ...]:
    """Two foreground slots, each retaining a 4096-token context."""
    return (
        server_path,
        "--model", model_path,
        "--host", "127.0.0.1",
        "--port", str(model_port),
        "--alias", MODEL_ALIAS,
        "--ctx-size", "8192",
        "--parallel", "2",
        "--gpu-layers", "99",
        "--jinja",
        "--reasoning", "off",
        "--reasoning-budget", "0",
        "--predict", "256",
    )


def default_specs(project_dir: str, python_exe: str | None = None,
                  *, model_port: int = 8081, api_port: int = 8080,
                  device_port: int = 8765, config_path: str = "config.json",
                  enable_face: bool = True, enable_memory: bool = True,
                  face_runtime: str | None = None, face_db: str | None = None,
                  memory_db: str | None = None,
                  model_server: str | None = None,
                  model_file: str | None = None) -> list[ServiceSpec]:
    """The complete-architecture default: local model + the real PC service.

    ``pc_service`` points at ``service.py --serve`` (never at this launcher), so
    no child can recurse back into the launcher.
    """
    py = python_exe or sys.executable
    base = Path(project_dir).resolve()
    server, model = load_model_paths(str(base))
    server = model_server or server
    model = model_file or model
    service_args: list[str] = [
        py, str(base / "service.py"), "--serve",
        "--config", str(Path(config_path) if Path(config_path).is_absolute()
                        else base / config_path),
        "--project-dir", str(base),
        "--port", str(api_port),
        "--device-port", str(device_port),
        "--model-url", "http://127.0.0.1:%d/v1" % model_port,
        "--model-name", MODEL_ALIAS,
    ]
    if not enable_face:
        service_args.append("--no-face")
    if not enable_memory:
        service_args.append("--no-memory")
    for flag, value in (("--face-runtime", face_runtime), ("--face-db", face_db),
                        ("--memory-db", memory_db)):
        if isinstance(value, str) and value:
            service_args.extend((flag, value))
    specs = [
        ServiceSpec(name="local_model",
                    argv=model_argv(server, model, model_port),
                    port=model_port, health_path="/v1/models",
                    expect_alias=MODEL_ALIAS, expect_model_path=model),
        ServiceSpec(name="pc_service", argv=tuple(service_args),
                    port=api_port, health_path="/api/agent/identity",
                    expect_service=SERVICE_ID, expect_protocol=SERVICE_PROTOCOL),
    ]

    # An explicitly configured cloud or external auxiliary endpoint does not
    # depend on the bundled llama-server or its GGUF file.
    profile_path=base/'assistant_model.local.json'
    if profile_path.exists():
        try:
            profile=json.loads(profile_path.read_text(encoding='utf-8'))
            provider=profile.get('provider');endpoint=profile.get('base_url','').rstrip('/')
            if provider not in ('local','cloud'):raise ValueError()
        except Exception:raise ValueError('assistant_config_invalid') from None
        if provider=='cloud' or endpoint not in ('http://127.0.0.1:%d/v1'%model_port,'http://localhost:%d/v1'%model_port):
            return specs[1:]
    return specs
