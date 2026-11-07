"""Assembly + one-click launcher (ROBOT-PROCESSING-STAGE §2 / §10).

Builds the full processing context (MemoryStore -> LayaClient ->
ReplyGenerator -> AgentBrain -> ProcessingPipeline), makes sure the resident
Laya service is up (spawns ``laya_service.py --warmup`` with the configured
Laya Python environment when needed; idempotent), starts the Web UI (§9) and
event-driven idle coordinator, then serves until Ctrl+C.

    python run_robot.py [--port N] [--no-laya] [--restart-laya]
                        [--no-browser] [--no-auto-shutdown] [--config path]

    Laya readiness is judged by ``GET /health``, not by the port (0046): a
    port that accepts connections but never answers belongs to a stale
    instance, which is cleaned up and respawned; a
    cold-loading instance (process alive, port not listening yet) is only
    waited for, never spawned twice.  ``--restart-laya`` forces the cleanup.

    Stdlib only (subprocess/threading/webbrowser/argparse/pathlib/socket)
    plus the in-repo modules.
    """

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence
from urllib.parse import urlparse

import action_model
from agent_brain import AgentBrain
from laya_client import LayaClient, LayaError
from laya_client_config import laya_client_flag_kwargs
from llm_reply import ReplyGenerator
from memory_store import MemoryStore
from pipeline import ProcessingPipeline
from proxy_env import configure_direct_network_env
from ui_server import ShutdownState, make_server, shutdown_settings, attach_device_link
from app_runtime import AppRuntime
from idle_coordinator import IdleCoordinator, normalize_idle_every_rounds
from browser_launcher import (
    explain_occupied_port,
    normalize_browser_url,
    probe_existing_spheribot,
    report_reused_server,
    schedule_browser_open,
)

log = logging.getLogger("xiaozhi.run_robot")

DEFAULT_LAYA_BASE_URL = "http://127.0.0.1:7861"
DEFAULT_LAYA_PORT = 7861
DEFAULT_LAYA_HF_HOME = str(Path.home() / ".cache" / "huggingface")
# 0046：等待上限 120 → 180（冷加载约 66-69s + 余量），可用 laya.health_timeout_s 覆盖。
HEALTH_TIMEOUT_S = 180.0
HEALTH_POLL_INTERVAL_S = 1.0
# 0046：等待期间每 10s 打一条进度日志（已等待秒数 + 最近一次 health 错误原因）。
HEALTH_PROGRESS_INTERVAL_S = 10.0


def _log(message: str) -> None:
    stamp = time.strftime("%H:%M:%S")
    print(f"[run_robot {stamp}] {message}", flush=True)


def _read_config(path: str = "config.json") -> dict:
    with open(path, "r", encoding="utf-8") as fh:
        cfg = json.load(fh)
    if not isinstance(cfg, dict):
        raise ValueError(f"配置文件顶层必须是 JSON 对象：{path}")
    return cfg


def build_context(
    config: Mapping[str, Any] | None = None,
    *,
    store: MemoryStore | None = None,
    laya: Any = None,
    reply: Any = None,
    agent: Any = None,
    config_path: str | None = None,
) -> dict:
    """Assemble the processing stack in order; every part is injectable.

    Returns the ui_server-style ctx dict plus the raw parts for callers.
    """
    cfg = config if isinstance(config, Mapping) else _read_config()
    memory_cfg = cfg.get("memory") or {}
    owns_store = store is None
    if store is None:
        store = MemoryStore(db_path=str(memory_cfg.get("db_path") or "memory.db"))
    pipeline = None
    try:
        laya_cfg = cfg.get("laya") or {}
        laya = laya or LayaClient(
            base_url=str(laya_cfg.get("base_url") or DEFAULT_LAYA_BASE_URL),
            timeout=float(laya_cfg.get("timeout") or 10.0),
            **laya_client_flag_kwargs(laya_cfg),
        )
        reply = reply or ReplyGenerator(config=cfg)
        agent = agent or AgentBrain(store, config=cfg)
        pipeline = ProcessingPipeline(store, laya=laya, reply=reply, agent=agent, config=cfg)
    except BaseException:
        if pipeline is not None:
            try:
                pipeline.close_fact_index(timeout=2.0)
            except Exception as close_exc:  # noqa: BLE001 - preserve construction failure
                _log(f"管线构建失败后的事实索引清理失败：{type(close_exc).__name__}")
        if owns_store:
            try:
                store.close()
            except Exception as close_exc:  # noqa: BLE001 - preserve constructor failure
                _log(f"管线构建失败后的记忆库清理失败：{type(close_exc).__name__}")
        raise
    return {
        "config": cfg,
        "config_path": os.path.abspath(config_path) if config_path else None,
        "store": store,
        "laya": laya,
        "reply": reply,
        "agent": agent,
        "pipeline": pipeline,
        # ui_server 的 ctx 还认这几个键；不对齐会导致 /api/state 里
        # builtin_actions 永远是 0、Laya 健康显示 unknown（Lead 端到端时踩到）。
        "builtins": action_model.builtin_actions(),
        "laya_health": getattr(laya, "health", None),
        "idle_every_rounds": normalize_idle_every_rounds((cfg.get("agent") or {}).get("idle_every_rounds", 50)),
        # 0044：心跳/关页信标状态 + 自动关闭配置（--no-auto-shutdown 已在
        # main 里把 ui.auto_shutdown_on_close 改写为 false，这里只是透传）
        "shutdown": ShutdownState(),
        **shutdown_settings(cfg),
    }


# --- 0046：Laya 生命周期判定（纯逻辑，无 I/O，方便单测） ----------------

ACTION_USE = "use"          # /health 正常 → 直接复用
ACTION_SPAWN = "spawn"      # 端口没人听、也没有残留进程 → 拉起
ACTION_WAIT = "wait"        # 已有实例在冷加载（端口没开、进程在）→ 只等待
ACTION_RECYCLE = "recycle"  # 僵死实例（端口被占但 /health 死）或多实例 → 清理后重拉

ACTION_LABELS = {
    ACTION_USE: "直接复用已有实例",
    ACTION_SPAWN: "拉起新实例",
    ACTION_WAIT: "等待已有实例就绪（不重复拉起）",
    ACTION_RECYCLE: "清理残留进程后重拉",
}


def decide_laya_action(
    *,
    port_listening: bool,
    health_ok: bool,
    laya_pids: Sequence[int] | None,
    force_restart: bool = False,
) -> str:
    """0046 判定表：输入探测结果，输出该做的动作（use/spawn/wait/recycle）。

    健康实例优先复用（此时不清理多余进程，避免误伤正在服务的实例）；
    端口被占但 /health 不应答 = 僵死实例；多实例无法可靠判定谁是端口
    持有者，全清后重拉一个干净的。
    """
    pids = list(laya_pids or ())
    if force_restart:
        return ACTION_RECYCLE
    if health_ok:
        return ACTION_USE
    if port_listening:
        # 端口在听但 health 失败 = 僵死（现场 4 个残留进程的根源）
        return ACTION_RECYCLE
    if len(pids) >= 2:
        return ACTION_RECYCLE  # 收敛到一个
    if len(pids) == 1:
        return ACTION_WAIT  # 冷加载中（约 66s），再 spawn 只会攒出第二个实例
    return ACTION_SPAWN


def _port_listening(host: str, port: int, *, timeout: float = 1.0) -> bool:
    """True iff a TCP connection to host:port succeeds (0046)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout)
            return sock.connect_ex((host, port)) == 0
    except OSError:
        return False


def _find_laya_processes() -> list[int]:
    """Find processes running this service, using the native OS process list."""
    pids: list[int] = []
    if os.name == "nt":
        script = 'Get-CimInstance Win32_Process | ForEach-Object { "$($_.ProcessId)`t$($_.CommandLine)" }'
        try:
            completed = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                capture_output=True, text=True, errors="replace", timeout=30,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except (OSError, subprocess.SubprocessError) as exc:
            _log(f"枚举 laya_service 进程失败（按无残留处理）：{exc}")
            return []
        for line in completed.stdout.splitlines():
            if "laya_service" in line:
                head = line.split("\t", 1)[0].strip()
                if head.isdigit():
                    pids.append(int(head))
        return pids

    proc_root = Path("/proc")
    try:
        entries = list(proc_root.iterdir())
    except OSError as exc:
        _log(f"枚举 /proc 进程失败（按无残留处理）：{exc}")
        return []
    for entry in entries:
        if not entry.name.isdigit():
            continue
        try:
            command = (entry / "cmdline").read_bytes().replace(b"\0", b" ").decode(
                "utf-8", errors="replace"
            )
        except OSError:
            continue  # 进程退出或系统禁止读取其命令行
        if "laya_service" in command:
            pids.append(int(entry.name))
    return pids


def _kill_laya_processes(pids: list[int], *, log_fn: Callable[[str], None]) -> bool:
    """End stale service processes; return True when all are gone."""
    ok = True
    for pid in pids:
        try:
            if os.name == "nt":
                completed = subprocess.run(
                    ["taskkill", "/T", "/F", "/PID", str(pid)],
                    capture_output=True, text=True, errors="replace", timeout=15,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                killed = completed.returncode == 0
            else:
                os.kill(pid, signal.SIGTERM)
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline:
                    try:
                        os.kill(pid, 0)
                    except ProcessLookupError:
                        break
                    time.sleep(0.05)
                else:
                    os.kill(pid, signal.SIGKILL)
                killed = True
        except ProcessLookupError:
            killed = True
        except (OSError, subprocess.SubprocessError) as exc:
            log_fn(f"  结束 laya_service(pid={pid}) 出错：{exc}")
            killed = False
        if killed:
            log_fn(f"  已结束 laya_service 进程 pid={pid}")
        else:
            log_fn(f"  结束 laya_service 进程 pid={pid} 失败（可能需要管理员权限）")
            ok = False
    return ok


def _wait_laya_healthy(
    client: Any,
    proc: Any,
    *,
    timeout_s: float,
    poll_s: float,
    progress_s: float,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
    log_fn: Callable[[str], None],
) -> tuple[bool, str]:
    """轮询 /health 直到就绪 / 进程退出 / 超时（0046）。

    每 progress_s 秒打一条进度日志（已等待秒数 + 最近一次 health 错误）；
    超时消息里给可操作的建议。
    """
    started_at = clock()
    deadline = started_at + timeout_s
    last_error = ""
    last_progress = started_at
    while clock() < deadline:
        try:
            client.health()
            waited = clock() - started_at
            who = f"pid={proc.pid}，" if proc is not None else ""
            return True, f"Laya 就绪（{who}等待 {waited:.0f}s）"
        except LayaError as exc:
            last_error = f"{type(exc).__name__}: {exc}"
        if proc is not None and proc.poll() is not None:
            return False, f"Laya 进程提前退出（code={proc.returncode}）"
        now = clock()
        if now - last_progress >= progress_s:
            log_fn(f"  Laya: 已等待 {now - started_at:.0f}s，最近一次 health 错误：{last_error or '无'}")
            last_progress = now
        sleep(poll_s)
    advice = (f"等待 Laya health 超时（{timeout_s:.0f}s，最近错误：{last_error or '无'}）；"
              "请检查端口是否被僵死进程占用：可用 --restart-laya 强制重启")
    log_fn(f"  Laya: {advice}")
    return False, advice


def ensure_laya_service(
    config: Mapping[str, Any] | None = None,
    *,
    spawn: bool = True,
    force_restart: bool = False,
    clock: Callable[[], float] | None = None,
    sleep: Callable[[float], None] | None = None,
    log_fn: Callable[[str], None] | None = None,
) -> dict:
    """Make sure the resident Laya service (§2) answers /health.

    0046："已在运行"只认 /health（端口接受连接却不应答 = 僵死实例）。
    判定表见 :func:`decide_laya_action`；recycle 会结束残留进程后重拉
    干净实例，清理失败立即报错返回（不再傻等）。
    等待期间每 10s 打进度日志，超时上限默认 180s（laya.health_timeout_s
    可覆盖）。``force_restart``（--restart-laya）跳过探测、强制清理重拉。

    clock/sleep/log_fn 可注入，测试用假时钟即可断言进度日志，不需要真进程。
    """
    cfg = config if isinstance(config, Mapping) else {}
    laya_cfg = cfg.get("laya") or {}
    base_url = str(laya_cfg.get("base_url") or DEFAULT_LAYA_BASE_URL)
    timeout = float(laya_cfg.get("timeout") or 10.0)
    timeout_s = float(laya_cfg.get("health_timeout_s") or HEALTH_TIMEOUT_S)
    poll_s = float(laya_cfg.get("health_poll_interval_s") or HEALTH_POLL_INTERVAL_S)
    progress_s = float(laya_cfg.get("health_progress_interval_s") or HEALTH_PROGRESS_INTERVAL_S)
    clock = clock or time.monotonic
    sleep = sleep or time.sleep
    log_fn = log_fn or _log
    client = LayaClient(base_url=base_url, timeout=timeout)

    down_reason = ""
    if not force_restart:
        try:
            client.health()
            return {"ok": True, "started": False, "detail": "Laya 已在运行（幂等：不再重复拉起）"}
        except LayaError as exc:
            down_reason = f"{type(exc).__name__}: {exc}"
    if not spawn:
        reason = down_reason or "强制重启模式与 spawn=False 冲突"
        return {"ok": False, "started": False, "detail": f"Laya 未运行且未启用自动拉起：{reason}"}

    parsed = urlparse(base_url)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or DEFAULT_LAYA_PORT
    port_up = _port_listening(host, port)
    pids = _find_laya_processes()
    action = decide_laya_action(port_listening=port_up, health_ok=False,
                                laya_pids=pids, force_restart=force_restart)
    log_fn(f"Laya 未就绪（{down_reason or '强制重启'}）；端口 {port} 在听={port_up}，"
           f"laya_service 进程={pids or '无'} → {ACTION_LABELS[action]}")

    if action == ACTION_WAIT:
        log_fn(f"已有 laya_service 进程 {pids}（疑似冷加载中，约 66s），只等待、不重复拉起...")
        ok, detail = _wait_laya_healthy(client, None, timeout_s=timeout_s, poll_s=poll_s,
                                        progress_s=progress_s, clock=clock, sleep=sleep,
                                        log_fn=log_fn)
        return {"ok": ok, "started": False, "detail": detail}

    if action == ACTION_RECYCLE:
        log_fn(f"开始清理僵死/多余的 laya_service 进程：{pids or '（命令行匹配未找到，端口可能被其它程序占用）'}")
        if not _kill_laya_processes(pids, log_fn=log_fn):
            detail = ("清理僵死 laya_service 进程失败：不继续等待。"
                      "请手动结束相关进程后重试")
            log_fn(detail)
            return {"ok": False, "started": False, "detail": detail}
        if port_up:
            sleep(0.5)  # 给端口释放留一点时间
            if _port_listening(host, port):
                detail = (f"清理后端口 {port} 仍被占用（持有者不是 laya_service？）；"
                          "不继续等待，请手动排查占用进程后重试")
                log_fn(detail)
                return {"ok": False, "started": False, "detail": detail}
        log_fn("清理完成，重新拉起干净实例...")

    robot_cfg = cfg.get("robot") or {}
    here = Path(__file__).resolve().parent
    project_root = here.parents[1]
    candidates = (
        here / ".venv" / "bin" / "python",
        project_root / ".venv" / "bin" / "python",
        project_root.parent / "laya" / ".venv" / "bin" / "python",
    ) if os.name != "nt" else ()
    default_python = next((str(path) for path in candidates if path.is_file()), sys.executable)
    python_exe = str(robot_cfg.get("laya_python") or os.environ.get("LAYA_PYTHON") or default_python)
    script = str(here / "laya_service.py")
    env = dict(os.environ)
    changed_proxy_variables = configure_direct_network_env(env)
    if changed_proxy_variables:
        log_fn("  Laya 子进程已设为直连；环境变量名: " + ", ".join(changed_proxy_variables))
    env.setdefault("HF_ENDPOINT", "https://hf-mirror.com")
    env.setdefault("HF_HOME", str(robot_cfg.get("laya_hf_home") or DEFAULT_LAYA_HF_HOME))
    env.setdefault("PYTHONUTF8", "1")
    if os.name != "nt":
        # PyTorch 2.14's Triton native JIT requires a host C compiler on first
        # inference. Use the equivalent stock kernels on Linux installations
        # that do not have a compiler toolchain.
        env.setdefault("TORCH_DISABLE_NATIVE_JIT", "1")
    try:
        proc = subprocess.Popen(
            [python_exe, script, "--warmup", "--port", str(port)],
            cwd=str(here),
            env=env,
        )
    except OSError as exc:
        return {"ok": False, "started": False, "detail": f"启动 Laya 失败：{exc}"}
    log_fn(f"Laya 服务已拉起（pid={proc.pid}），等待 health 就绪（最长 {timeout_s:.0f}s，冷加载约 69s）...")
    ok, detail = _wait_laya_healthy(client, proc, timeout_s=timeout_s, poll_s=poll_s,
                                    progress_s=progress_s, clock=clock, sleep=sleep,
                                    log_fn=log_fn)
    return {"ok": ok, "started": True, "detail": detail}


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="小D 机器人一键总装启动（设计 §2/§10）")
    parser.add_argument("--port", type=int, default=None, help="UI 端口覆盖（0=随机；默认 config ui.port=8080）")
    parser.add_argument("--no-laya", action="store_true", help="跳过 Laya 服务自动拉起")
    parser.add_argument("--restart-laya", action="store_true",
                        help="启动前强制清理所有 laya_service 进程并重新拉起（僵死实例一键恢复，0046）")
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
    changed_proxy_variables = configure_direct_network_env()
    if changed_proxy_variables:
        _log("上位机已设为直连；环境变量名: " + ", ".join(changed_proxy_variables))
    args = parse_args(argv)

    config_path = os.path.abspath(args.config)
    try:
        cfg = _read_config(config_path)
    except (OSError, ValueError) as exc:
        _log(f"配置加载失败：{exc}")
        return 2
    apply_auto_shutdown_override(cfg, disabled=args.no_auto_shutdown)
    _log("step 1/5 配置就绪")

    ui_cfg = cfg.get("ui") or {}
    host = str(ui_cfg.get("host") or "127.0.0.1")
    port_cfg = ui_cfg.get("port")
    port = args.port if args.port is not None else (int(port_cfg) if port_cfg is not None else 8080)
    browser_config_enabled = str(ui_cfg.get("open_browser", True)).lower() in ("1", "true", "yes")
    if port != 0:
        occupied, state = probe_existing_spheribot(host, port)
        if state is not None:
            report_reused_server(
                normalize_browser_url(host, port), state,
                open_enabled=browser_config_enabled and not args.no_browser,
                log=_log,
            )
            return 0
        if occupied:
            explain_occupied_port(port, log=_log)
            return 2

    if args.no_laya:
        _log("step 2/5 跳过 Laya 自动启动（--no-laya）")
    else:
        if args.restart_laya:
            _log("step 2/5 --restart-laya：强制清理 laya_service 残留进程并重新拉起...")
        else:
            _log("step 2/5 检查/启动 Laya 服务（首次冷加载模型约 69s）...")
        laya_result = ensure_laya_service(cfg, force_restart=args.restart_laya)
        _log(f"  Laya: {laya_result['detail']}")
        if not laya_result["ok"]:
            _log("  Laya 不可用：路由将按 unavailable_policy 降级，应用继续启动")

    ctx: dict[str, Any] | None = None
    runtime: AppRuntime | None = None
    server: Any = None
    device_link: Any = None
    device_camera: Any = None
    idle_coordinator: IdleCoordinator | None = None
    runtime_stopped = False
    try:
        _log("step 3/5 装配处理管线（记忆库/路由/回复/agent）...")
        ctx = build_context(cfg, config_path=config_path)
        runtime = AppRuntime(ctx["pipeline"])
        ctx["runtime"] = runtime
        device_link = attach_device_link(ctx)
        from device_camera import DeviceCamera
        device_camera = DeviceCamera(device_link, voice=ctx.get("device_voice"), runtime=runtime)
        ctx["device_camera"] = device_camera
        idle_coordinator = IdleCoordinator(runtime, ctx["pipeline"], ctx["store"],
                                            link=device_link, voice=ctx.get("device_voice"), config=cfg)
        ctx["idle_coordinator"] = idle_coordinator
        idle_coordinator.start()

        server = make_server(host, port, ctx)
        actual_port = server.server_address[1]
        browser_url = normalize_browser_url(host, actual_port)
        _log("step 4/5 Web UI 已启动")
        if ctx.get("auto_shutdown_on_close"):
            _log("关闭网页将自动退出服务（刷新有宽限；调试/自动化可加 --no-auto-shutdown）")
        else:
            _log("自动关闭已禁用")

        _log("step 5/5 对话轮数整理协调器已启用（无定时触发）")

        schedule_browser_open(
            browser_url,
            enabled=browser_config_enabled and not args.no_browser,
            log=_log,
        )

        try:
            server.serve_forever()
        except KeyboardInterrupt:
            _log("收到 Ctrl+C，正在优雅退出...")
    finally:
        if device_camera is not None:
            try: device_camera.close()
            except Exception as exc: _log(f"设备摄像头关闭失败：{type(exc).__name__}")
        if device_link is not None:
            try: device_link.close()
            except Exception as exc: _log(f"设备链路关闭失败：{type(exc).__name__}")
        if server is not None:
            try:
                server.server_close()
            except Exception as exc:  # noqa: BLE001 - preserve the triggering exception
                _log(f"Web server 关闭失败：{type(exc).__name__}")
        if runtime is not None:
            try:
                runtime.close()
                runtime_stopped = True
            except Exception as exc:  # noqa: BLE001 - DB must stay open on timeout/failure
                _log(f"运行时未能安全退出，保留数据库连接：{type(exc).__name__}")
        else:
            # No worker runtime was constructed, so an assembled store is safe to close.
            runtime_stopped = True
        idle_stopped = True
        if idle_coordinator is not None:
            try:
                idle_coordinator.close()
            except Exception as exc:  # noqa: BLE001 - store must remain open if coordinator did not drain
                idle_stopped = False
                _log(f"空闲整理协调器未能安全退出，保留数据库连接：{type(exc).__name__}")
        store = ctx.get("store") if ctx is not None else None
        if runtime_stopped and idle_stopped and isinstance(store, MemoryStore):
            try:
                store.close()
            except Exception as exc:  # noqa: BLE001 - don't mask the original failure
                _log(f"记忆库关闭失败：{type(exc).__name__}")
        _log("已退出")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
