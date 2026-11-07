"""Shared browser URL and existing Spheribot UI detection helpers."""
from __future__ import annotations

import http.client
import ipaddress
import json
import socket
import threading
import webbrowser
from typing import Any


def normalize_browser_url(host: str, port: int) -> str:
    """Return a directly usable local URL for a server bind address."""
    name = str(host or "127.0.0.1").strip()
    if name.startswith("[") and name.endswith("]"):
        name = name[1:-1]
    try:
        address = ipaddress.ip_address(name.split("%", 1)[0])
        if address.is_unspecified:
            name = "::1" if address.version == 6 else "127.0.0.1"
        if address.version == 6 or ":" in name:
            name = f"[{name}]"
    except ValueError:
        if name in ("", "0.0.0.0"):
            name = "127.0.0.1"
        elif name == "::":
            name = "[::1]"
    return f"http://{name}:{int(port)}/"


def open_browser(url: str, *, enabled: bool, log=print) -> None:
    """Report the URL and optionally ask the desktop to open it."""
    log(f"Web UI 地址：{url}")
    if not enabled:
        log("浏览器自动打开已禁用；可手动访问上方地址。")
        return
    try:
        opened = webbrowser.open(url)
    except Exception as exc:  # headless systems still keep the service available
        log(f"浏览器未能自动打开（{type(exc).__name__}）；服务继续运行，请手动访问：{url}")
        return
    if not opened:
        log(f"浏览器未能自动打开；服务继续运行，请手动访问：{url}")


def schedule_browser_open(url: str, *, enabled: bool, log=print) -> None:
    """Open shortly after serve_forever starts accepting requests."""
    timer = threading.Timer(0.2, open_browser, kwargs={"url": url, "enabled": enabled, "log": log})
    timer.daemon = True
    timer.start()


def _probe_host(host: str) -> str:
    name = str(host or "127.0.0.1").strip()
    if name.startswith("[") and name.endswith("]"):
        name = name[1:-1]
    if name in ("", "0.0.0.0"):
        return "127.0.0.1"
    if name == "::":
        return "::1"
    return name


def probe_existing_spheribot(host: str, port: int) -> tuple[bool, dict[str, Any] | None]:
    """Check a nonzero port for a recognizable local Spheribot /api/state.

    Uses a direct HTTPConnection, so HTTP(S)_PROXY environment settings are
    ignored. The connect and response each have bounded timeouts under 1s.
    """
    port = int(port)
    if port == 0:
        return False, None
    address = _probe_host(host)
    # First determine whether anything listens; this also lets callers explain
    # a subsequent bind error without classifying arbitrary HTTP as Spheribot.
    try:
        with socket.create_connection((address, port), timeout=0.25):
            occupied = True
    except OSError:
        return False, None

    try:
        conn = http.client.HTTPConnection(address, port, timeout=0.65)
        try:
            conn.request("GET", "/api/state", headers={"Connection": "close", "Accept": "application/json"})
            response = conn.getresponse()
            if response.status != 200:
                return occupied, None
            raw = response.read(64 * 1024 + 1)
            if len(raw) > 64 * 1024:
                return occupied, None
        finally:
            conn.close()
        payload = json.loads(raw.decode("utf-8"))
    except (OSError, http.client.HTTPException, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return occupied, None

    if not isinstance(payload, dict):
        return occupied, None
    if (payload.get("ok") is not True
            or not isinstance(payload.get("runtime"), dict)
            or not isinstance(payload.get("counts"), dict)
            or not isinstance(payload.get("device_console"), bool)):
        return occupied, None
    return occupied, payload


def report_reused_server(url: str, state: dict[str, Any], *, open_enabled: bool, log=print) -> None:
    mode = "手动设备控制台" if state.get("device_console") else "完整机器人"
    log(f"检测到同端口已有小D{mode}（/api/state 验证通过）；复用现有页面，不切换运行模式。")
    open_browser(url, enabled=open_enabled, log=log)


def explain_occupied_port(port: int, *, log=print) -> None:
    log(f"端口 {port} 已被占用，但服务未通过小D /api/state 验证；请检查占用进程或选择其他端口。")
