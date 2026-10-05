"""Assembly + one-click launcher (ROBOT-PROCESSING-STAGE §2 / §10).

Builds the full processing context (MemoryStore -> LayaClient ->
ReplyGenerator -> AgentBrain -> ProcessingPipeline), makes sure the resident
Laya service is up (spawns ``laya_service.py --warmup`` with the F:\\laya
venv when needed; idempotent), starts the Web UI (§9) and a background idle
scheduler (§6), then serves until Ctrl+C.

    python run_robot.py [--port N] [--no-laya] [--no-browser]
                        [--no-auto-shutdown] [--config path]

Stdlib only (subprocess/threading/webbrowser/argparse/pathlib) plus the
in-repo modules.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import subprocess
import threading
import time
import webbrowser
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlparse

import action_model
from agent_brain import AgentBrain
from laya_client import LayaClient, LayaError
from llm_reply import ReplyGenerator
from memory_store import MemoryStore
from pipeline import ProcessingPipeline
from ui_server import ShutdownState, make_server, shutdown_settings

log = logging.getLogger("xiaozhi.run_robot")

DEFAULT_LAYA_BASE_URL = "http://127.0.0.1:7861"
DEFAULT_LAYA_PORT = 7861
DEFAULT_LAYA_PYTHON = r"F:\laya\.venv\Scripts\python.exe"
# Laya 的模型权重缓存在 F:\laya\.hf_cache（见 F:\laya\README.md 与 run.bat）。
# 之前默认到 ~/.laya/hf-cache，导致子进程找不到缓存去联网下载，撞 xet 401 直接崩。
DEFAULT_LAYA_HF_HOME = r"F:\laya\.hf_cache"
HEALTH_TIMEOUT_S = 120.0
HEALTH_POLL_INTERVAL_S = 1.0


def _log(message: str) -> None:
    stamp = time.strftime("%H:%M:%S")
    print(f"[run_robot {stamp}] {message}", flush=True)


def _read_config(path: str = "config.json") -> dict:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            cfg = json.load(fh)
    except (OSError, ValueError):
        return {}
    return cfg if isinstance(cfg, dict) else {}


def build_context(
    config: Mapping[str, Any] | None = None,
    *,
    store: MemoryStore | None = None,
    laya: Any = None,
    reply: Any = None,
    agent: Any = None,
) -> dict:
    """Assemble the processing stack in order; every part is injectable.

    Returns the ui_server-style ctx dict plus the raw parts for callers.
    """
    cfg = config if isinstance(config, Mapping) else _read_config()
    memory_cfg = cfg.get("memory") or {}
    store = store or MemoryStore(db_path=str(memory_cfg.get("db_path") or "memory.db"))
    laya_cfg = cfg.get("laya") or {}
    laya = laya or LayaClient(
        base_url=str(laya_cfg.get("base_url") or DEFAULT_LAYA_BASE_URL),
        timeout=float(laya_cfg.get("timeout") or 10.0),
    )
    reply = reply or ReplyGenerator(config=cfg)
    agent = agent or AgentBrain(store, config=cfg)
    pipeline = ProcessingPipeline(store, laya=laya, reply=reply, agent=agent, config=cfg)
    return {
        "config": cfg,
        "store": store,
        "laya": laya,
        "reply": reply,
        "agent": agent,
        "pipeline": pipeline,
        # ui_server 的 ctx 还认这几个键；不对齐会导致 /api/state 里
        # builtin_actions 永远是 0、Laya 健康显示 unknown（Lead 端到端时踩到）。
        "builtins": action_model.builtin_actions(),
        "laya_health": getattr(laya, "health", None),
        "idle_interval_sec": int((cfg.get("agent") or {}).get("idle_interval_sec") or 600),
        # 0044：心跳/关页信标状态 + 自动关闭配置（--no-auto-shutdown 已在
        # main 里把 ui.auto_shutdown_on_close 改写为 false，这里只是透传）
        "shutdown": ShutdownState(),
        **shutdown_settings(cfg),
    }


def ensure_laya_service(config: Mapping[str, Any] | None = None, *, spawn: bool = True) -> dict:
    """Make sure the resident Laya service (§2) answers /health.

    Idempotent: if health answers, nothing is spawned.  Otherwise (spawn=True)
    ``laya_service.py --warmup`` is started with the laya venv python and
    health is polled for up to HEALTH_TIMEOUT_S.
    """
    cfg = config if isinstance(config, Mapping) else {}
    laya_cfg = cfg.get("laya") or {}
    base_url = str(laya_cfg.get("base_url") or DEFAULT_LAYA_BASE_URL)
    timeout = float(laya_cfg.get("timeout") or 10.0)
    client = LayaClient(base_url=base_url, timeout=timeout)
    try:
        client.health()
        return {"ok": True, "started": False, "detail": "Laya 已在运行（幂等：不再重复拉起）"}
    except LayaError as exc:
        down_reason = f"{type(exc).__name__}: {exc}"
    if not spawn:
        return {"ok": False, "started": False, "detail": f"Laya 未运行且未启用自动拉起：{down_reason}"}

    robot_cfg = cfg.get("robot") or {}
    python_exe = str(robot_cfg.get("laya_python") or DEFAULT_LAYA_PYTHON)
    here = Path(__file__).resolve().parent
    script = str(here / "laya_service.py")
    port = urlparse(base_url).port or DEFAULT_LAYA_PORT
    env = dict(os.environ)
    env.setdefault("HF_ENDPOINT", "https://hf-mirror.com")
    env.setdefault("HF_HOME", DEFAULT_LAYA_HF_HOME)
    env.setdefault("PYTHONUTF8", "1")
    try:
        proc = subprocess.Popen(
            [python_exe, script, "--warmup", "--port", str(port)],
            cwd=str(here),
            env=env,
        )
    except OSError as exc:
        return {"ok": False, "started": False, "detail": f"启动 Laya 失败：{exc}"}
    _log(f"Laya 服务已拉起（pid={proc.pid}），等待 health 就绪（最长 {HEALTH_TIMEOUT_S:.0f}s，冷加载约 69s）...")

    deadline = time.monotonic() + HEALTH_TIMEOUT_S
    while time.monotonic() < deadline:
        try:
            client.health()
            return {"ok": True, "started": True, "detail": f"Laya 就绪（pid={proc.pid}）"}
        except LayaError:
            pass
        if proc.poll() is not None:
            return {"ok": False, "started": True, "detail": f"Laya 进程提前退出（code={proc.returncode}）"}
        time.sleep(HEALTH_POLL_INTERVAL_S)
    return {"ok": False, "started": True, "detail": f"等待 Laya health 超时（{HEALTH_TIMEOUT_S:.0f}s）"}


class IdleScheduler:
    """Daemon thread ticking ``pipeline.maybe_run_idle()`` every tick_sec (§6).

    ``stop()`` exits cleanly: a ``threading.Event`` interrupts the sleep and
    joins the thread.
    """

    def __init__(self, pipeline: Any, *, tick_sec: float = 30.0) -> None:
        self._pipeline = pipeline
        self._tick_sec = max(0.05, float(tick_sec))
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self.run_count = 0

    def _loop(self) -> None:
        while not self._stop_event.wait(self._tick_sec):
            try:
                self._pipeline.maybe_run_idle()
                self.run_count += 1
            except Exception:  # noqa: BLE001 - the scheduler must survive bad ticks
                log.exception("idle tick failed")

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._loop, name="idle-scheduler", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout)
            self._thread = None


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="小 S 机器人一键总装启动（设计 §2/§10）")
    parser.add_argument("--port", type=int, default=None, help="UI 端口覆盖（0=随机；默认 config ui.port=8080）")
    parser.add_argument("--no-laya", action="store_true", help="跳过 Laya 服务自动拉起")
    parser.add_argument("--no-browser", action="store_true", help="不自动打开浏览器")
    parser.add_argument("--no-auto-shutdown", action="store_true",
                        help="禁用“关闭网页自动退出服务”（调试/自动化用，0044）")
    parser.add_argument("--config", default="config.json")
    return parser.parse_args(argv)


def apply_auto_shutdown_override(config: dict, *, disabled: bool) -> dict:
    """0044：``--no-auto-shutdown`` 时强制 ui.auto_shutdown_on_close=false。"""
    if disabled:
        ui = config.setdefault("ui", {})
        if not isinstance(ui, dict):
            ui = config["ui"] = {}
        ui["auto_shutdown_on_close"] = False
    return config


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)

    cfg = _read_config(args.config)
    apply_auto_shutdown_override(cfg, disabled=args.no_auto_shutdown)
    _log("step 1/5 配置就绪")

    if args.no_laya:
        _log("step 2/5 跳过 Laya 自动启动（--no-laya）")
    else:
        _log("step 2/5 检查/启动 Laya 服务（首次冷加载模型约 69s）...")
        laya_result = ensure_laya_service(cfg)
        _log(f"  Laya: {laya_result['detail']}")
        if not laya_result["ok"]:
            _log("  Laya 不可用：路由将按 unavailable_policy 降级，应用继续启动")

    _log("step 3/5 装配处理管线（记忆库/路由/回复/agent）...")
    ctx = build_context(cfg)

    ui_cfg = cfg.get("ui") or {}
    host = str(ui_cfg.get("host") or "127.0.0.1")
    port_cfg = ui_cfg.get("port")
    port = args.port if args.port is not None else (int(port_cfg) if port_cfg is not None else 8080)
    server = make_server(host, port, ctx)
    actual_port = server.server_address[1]
    _log(f"step 4/5 Web UI: http://{host}:{actual_port}")
    if ctx.get("auto_shutdown_on_close"):
        _log("关闭网页将自动退出服务（刷新有宽限；调试/自动化可加 --no-auto-shutdown）")
    else:
        _log("自动关闭已禁用")

    robot_cfg = cfg.get("robot") or {}
    scheduler = IdleScheduler(ctx["pipeline"], tick_sec=float(robot_cfg.get("idle_tick_sec") or 30.0))
    scheduler.start()
    _log("step 5/5 空闲整理调度器已启动（Ctrl+C 退出）")

    if not args.no_browser and str(ui_cfg.get("open_browser", True)).lower() in ("1", "true", "yes"):
        try:
            webbrowser.open(f"http://{host}:{actual_port}")
        except Exception:  # noqa: BLE001 - headless hosts must not crash
            _log("浏览器打开失败（忽略）")

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        _log("收到 Ctrl+C，正在优雅退出...")
    finally:
        scheduler.stop()
        server.server_close()
        store = ctx.get("store")
        if isinstance(store, MemoryStore):
            store.close()
        _log("已退出")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
