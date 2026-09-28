"""小智本地桥接 — 图形界面（一键启动入口）。

在后台线程运行 :class:`bridge.Bridge`（WS 服务），事件经线程安全队列
刷新到 Tkinter 界面：状态、连接日志、对话文本注入。

从 ``pc/`` 目录运行::

    python ui.py [config.json]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import queue
import shutil
import sys
import threading
import time
from pathlib import Path
from typing import Any, Optional

import tkinter as tk
from tkinter import messagebox, scrolledtext

from bridge import Bridge, load_config

POLL_MS = 100

LOG_COLORS = {
    "user": "#1a6fb5",
    "assistant": "#1f7a1f",
    "error": "#c0392b",
    "status": "#666666",
    "info": "#222222",
}


class QueueLogHandler(logging.Handler):
    """Forward log records into the UI queue (bridge thread → Tk main)."""

    def __init__(self, q: "queue.Queue[tuple[str, dict[str, Any]]]") -> None:
        super().__init__()
        self._q = q

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = self.format(record)
            self._q.put(
                ("log", {"level": record.levelno, "text": f"{record.name}: {msg}"})
            )
        except Exception:  # noqa: BLE001 - never break logging
            self.handleError(record)


class BridgeUI:
    def __init__(self, config_path: Path) -> None:
        self.config_path = config_path
        self.events: "queue.Queue[tuple[str, dict[str, Any]]]" = queue.Queue()
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self.bridge: Optional[Bridge] = None
        self.task: Optional[asyncio.Task] = None
        self.thread: Optional[threading.Thread] = None
        self.running = False
        self.initial_volume = self._load_volume()

        self.root = tk.Tk()
        self.root.title("小智本地桥接")
        self.root.geometry("780x600")
        self.root.minsize(640, 460)
        self._build()
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)

    def _load_volume(self) -> int:
        try:
            cfg = json.loads(self.config_path.read_text(encoding="utf-8-sig"))
            v = int((cfg.get("tts") or {}).get("ui_volume", 100))
            return max(5, min(100, v))
        except Exception:  # noqa: BLE001
            return 100

    def _save_volume(self, value: int) -> None:
        try:
            cfg = json.loads(self.config_path.read_text(encoding="utf-8-sig"))
            cfg.setdefault("tts", {})["ui_volume"] = int(value)
            self.config_path.write_bytes(
                json.dumps(cfg, ensure_ascii=False, indent=2).encode("utf-8")
            )
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------------ layout
    def _build(self) -> None:
        top = tk.Frame(self.root)
        top.pack(fill=tk.X, padx=10, pady=(10, 4))

        tk.Label(top, text="小智本地桥接", font=("Microsoft YaHei UI", 13, "bold")).pack(
            side=tk.LEFT
        )

        self.btn_toggle = tk.Button(top, text="停止服务", command=self.toggle_server)
        self.btn_toggle.pack(side=tk.RIGHT, padx=(6, 0))
        tk.Button(top, text="打开配置", command=self.open_config).pack(side=tk.RIGHT)

        status = tk.Frame(self.root)
        status.pack(fill=tk.X, padx=10, pady=2)

        self.lbl_server = tk.Label(
            status, text="服务: 启动中…", anchor="w", fg="#666666"
        )
        self.lbl_server.pack(side=tk.LEFT)
        self.lbl_device = tk.Label(
            status, text="设备: 未连接", anchor="w", fg="#666666"
        )
        self.lbl_device.pack(side=tk.RIGHT)

        # 醒目的 ASR 识别结果（S2.5 行2 的 PC 版）
        stt_row = tk.Frame(self.root)
        stt_row.pack(fill=tk.X, padx=10, pady=(4, 0))
        tk.Label(stt_row, text="识别", font=("Microsoft YaHei UI", 9), fg="#888888",
                 width=4, anchor="w").pack(side=tk.LEFT)
        self.lbl_stt = tk.Label(
            stt_row,
            text="",
            font=("Microsoft YaHei UI", 14, "bold"),
            fg="#1a6fb5",
            anchor="w",
            justify=tk.LEFT,
            wraplength=700,
        )
        self.lbl_stt.pack(side=tk.LEFT, fill=tk.X, expand=True)

        self.log = scrolledtext.ScrolledText(
            self.root, wrap=tk.WORD, state=tk.DISABLED, font=("Consolas", 10)
        )
        self.log.pack(fill=tk.BOTH, expand=True, padx=10, pady=6)
        for tag, color in LOG_COLORS.items():
            self.log.tag_configure(tag, foreground=color)

        bottom = tk.Frame(self.root)
        bottom.pack(fill=tk.X, padx=10, pady=(0, 10))

        tk.Label(bottom, text="音量", font=("Microsoft YaHei UI", 9), fg="#666666").pack(
            side=tk.LEFT
        )
        self.vol_scale = tk.Scale(
            bottom,
            from_=5,
            to=100,
            orient=tk.HORIZONTAL,
            length=140,
            resolution=5,
            showvalue=True,
            font=("Microsoft YaHei UI", 9),
            command=self._on_volume,
        )
        self.vol_scale.set(self.initial_volume)
        self.vol_scale.pack(side=tk.LEFT, padx=(2, 10))

        self.entry = tk.Entry(bottom, font=("Microsoft YaHei UI", 10))
        self.entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 6))
        self.entry.bind("<Return>", lambda _e: self.inject())
        tk.Button(bottom, text="发送", command=self.inject).pack(side=tk.LEFT)

        self._append(
            "提示: 输入文字回车即可让设备播报（相当于一次识别结果）", "status"
        )

    # ------------------------------------------------------------------- config
    def _ensure_config(self) -> bool:
        if self.config_path.is_file():
            return True
        example = Path(__file__).with_name("config.example.json")
        if not example.is_file():
            messagebox.showerror("缺少配置", f"未找到 {self.config_path} 与 {example}")
            return False
        shutil.copyfile(example, self.config_path)
        self._append(f"已从模板创建 {self.config_path.name}，请填写 API Key 后重启服务", "status")
        return True

    # ------------------------------------------------------------------- bridge
    def start_server(self) -> None:
        if self.running:
            return
        if not self._ensure_config():
            return
        try:
            config = load_config(self.config_path)
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("配置错误", str(exc))
            return

        api_key = str((config.get("llm") or {}).get("api_key") or "")
        if "REPLACE_ME" in api_key:
            self._append("警告: config.json 中 api_key 仍是占位符，LLM/TTS 会失败", "error")

        self.running = True
        self.btn_toggle.config(text="停止服务")
        self.thread = threading.Thread(
            target=self._bridge_main, args=(config,), daemon=True, name="bridge"
        )
        self.thread.start()

    def _on_volume(self, value: str) -> None:
        v = int(float(value))
        if self.bridge is not None:
            self.bridge.tts_volume = v / 100.0
        self._save_volume(v)

    def _bridge_main(self, config: dict[str, Any]) -> None:
        async def runner() -> None:
            self.loop = asyncio.get_running_loop()
            # 注意: queue.put 的第二参数是 block —— 必须显式打包 (name, data)
            self.bridge = Bridge(
                config,
                on_event=lambda name, data=None: self.events.put(
                    (name, data or {})
                ),
            )
            self.bridge.tts_volume = float(self.vol_scale.get()) / 100.0
            self.task = asyncio.current_task()
            try:
                await self.bridge.run(stdin=False)
            except asyncio.CancelledError:
                pass
            finally:
                self.events.put(("server_stopped", {}))

        try:
            asyncio.run(runner())
        except OSError as exc:
            self.events.put(("server_error", {"message": str(exc)}))
        except Exception as exc:  # noqa: BLE001
            self.events.put(("server_error", {"message": f"bridge crashed: {exc}"}))

    def stop_server(self) -> None:
        loop, task = self.loop, self.task
        if loop is not None and task is not None and not task.done():
            loop.call_soon_threadsafe(task.cancel)

    def toggle_server(self) -> None:
        if self.running and self.loop is None:
            # 尚未起来（极端窗口期），直接清状态
            self.running = False
            self.btn_toggle.config(text="启动服务")
            return
        if self.running:
            self.stop_server()
            self.btn_toggle.config(text="启动中…")
        else:
            self.start_server()

    def inject(self) -> None:
        text = self.entry.get().strip()
        if not text:
            return
        if not self.running or self.loop is None or self.bridge is None:
            self._append("服务未运行，无法发送", "error")
            return
        self.entry.delete(0, tk.END)
        asyncio.run_coroutine_threadsafe(self.bridge.inject_line(text), self.loop)
        self._append(f"注入 → {text}", "user")

    def open_config(self) -> None:
        self._ensure_config()
        try:
            import os

            os.startfile(str(self.config_path.resolve()))  # noqa: S606
        except OSError:
            messagebox.showinfo("配置文件", f"请手动编辑: {self.config_path.resolve()}")

    # -------------------------------------------------------------------- events
    def _append(self, text: str, tag: str = "info") -> None:
        stamp = time.strftime("%H:%M:%S")
        self.log.config(state=tk.NORMAL)
        self.log.insert(tk.END, f"[{stamp}] {text}\n", tag)
        self.log.see(tk.END)
        self.log.config(state=tk.DISABLED)

    def _handle_event(self, name: str, data: dict[str, Any]) -> None:
        if name == "server_started":
            ip, port = data.get("ip"), data.get("port")
            self.lbl_server.config(
                text=f"服务: ws://{ip}:{port}", fg="#1f7a1f"
            )
            self._append(f"服务已启动 ws://{ip}:{port}", "status")
        elif name == "server_stopped":
            self.running = False
            self.loop = None
            self.task = None
            self.btn_toggle.config(text="启动服务")
            self.lbl_server.config(text="服务: 已停止", fg="#666666")
            self._append("服务已停止", "status")
        elif name == "server_error":
            self.running = False
            self.loop = None
            self.btn_toggle.config(text="启动服务")
            self.lbl_server.config(text="服务: 出错", fg="#c0392b")
            msg = str(data.get("message") or "")
            self._append(f"服务出错: {msg}", "error")
            if "10048" in msg or "already in use" in msg.lower():
                self._append(
                    "端口 8765 已被占用——已有 UI 实例在运行，查看已打开的窗口即可，"
                    "不要重复启动。", "error",
                )
        elif name == "device_connected":
            self.lbl_device.config(text=f"设备: 已连接 {data.get('peer', '')}", fg="#1f7a1f")
            self._append(f"设备接入 {data.get('peer', '')}", "status")
        elif name == "device_disconnected":
            self.lbl_device.config(text="设备: 未连接", fg="#666666")
            self._append("设备断开", "status")
        elif name == "ready":
            self._append(f"设备就绪 ({data.get('device_id', '')})", "status")
        elif name == "listen_start":
            self._append("设备开始录音", "status")
        elif name == "listen_stop":
            self._append(
                f"设备停止录音 ({data.get('reason')}, {data.get('bytes')} bytes)",
                "status",
            )
        elif name == "stt":
            text = str(data.get("text") or "")
            self.lbl_stt.config(text=text if text else "（空）",
                                fg="#1a6fb5" if text else "#999999")
            self._append(f"我说: {text}", "user")
        elif name == "llm_done":
            self._append(f"小智: {data.get('text', '')}", "assistant")
        elif name == "tts_start":
            self._append("回复语音开始播放", "status")
        elif name == "tts_end":
            self._append("回复语音播放完毕", "status")
        elif name == "error":
            self._append(
                f"错误 [{data.get('code')}]: {data.get('message')}", "error"
            )
        elif name == "log":
            level = int(data.get("level", logging.INFO))
            tag = "error" if level >= logging.ERROR else "status"
            self._append(data.get("text", ""), tag)

    def _poll(self) -> None:
        try:
            while True:
                item = self.events.get_nowait()
                if isinstance(item, tuple) and len(item) == 2:
                    self._handle_event(item[0], item[1])
                else:
                    self._handle_event(str(item), {})
        except queue.Empty:
            pass
        except Exception as exc:  # noqa: BLE001 - 单个事件异常不能杀死轮询链
            try:
                self._append(f"[poll] 事件处理异常: {exc!r}", "error")
            except Exception:  # noqa: BLE001
                pass
        finally:
            try:
                self.root.after(POLL_MS, self._poll)
            except Exception:  # noqa: BLE001 - 窗口已销毁
                pass

    # ---------------------------------------------------------------- lifecycle
    def on_close(self) -> None:
        self.stop_server()
        self.root.destroy()

    def run(self) -> None:
        self.root.after(POLL_MS, self._poll)
        self.root.after(200, self.start_server)
        self.root.mainloop()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="小智本地桥接 UI")
    parser.add_argument(
        "config",
        nargs="?",
        default="config.json",
        help="配置文件路径（默认 config.json）",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    # 每个 HTTP 请求的 INFO 刷屏，只保留 WARNING 以上
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)

    config_path = Path(args.config)
    ui = BridgeUI(config_path)
    handler = QueueLogHandler(ui.events)
    handler.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
    logging.getLogger().addHandler(handler)

    ui.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
