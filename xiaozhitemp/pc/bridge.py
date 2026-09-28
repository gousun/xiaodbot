"""PC bridge entrypoint (S2.7).

Loads ``config.json``, starts the WebSocket server on ``0.0.0.0:8765``
(configurable), prints the LAN IP, and accepts console text injection
(one line = one ASR result, fed straight into the LLM pipeline).

Run from the ``pc/`` directory::

    python bridge.py [config.json]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import socket
import sys
from pathlib import Path
from typing import Any

try:
    from websockets.asyncio.server import serve as _ws_serve
except ImportError:  # pragma: no cover - websockets < 13
    try:
        from websockets.server import serve as _ws_serve  # type: ignore
    except ImportError as exc:  # pragma: no cover
        raise SystemExit(
            "websockets is required to run the bridge. "
            "Install it with: pip install websockets"
        ) from exc

import protocol
from asr_local import LocalWhisperAsr
from llm_cloud import CloudLLM
from session import DeviceSession
from tts_cloud import build_tts

log = logging.getLogger("xiaozhi.bridge")


def _boost_timer_resolution() -> None:
    """Windows 默认 sleep 粒度 ~15.6ms 会让 64ms 节流慢 20%+，设备播放队列
    周期性欠载导致声音卡顿。把定时器精度提到 1ms（仅 Windows，失败无害）。"""
    try:
        import ctypes

        if hasattr(ctypes, "windll"):
            ctypes.windll.winmm.timeBeginPeriod(1)
    except Exception:  # noqa: BLE001
        pass


def get_lan_ip() -> str:
    """Best-effort local LAN address (no packets are actually sent)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except OSError:
        return socket.gethostbyname(socket.gethostname())
    finally:
        s.close()


def load_config(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as fh:
        cfg = json.load(fh)
    if not isinstance(cfg, dict):
        raise ValueError(f"{path}: config root must be a JSON object")
    return cfg


class Bridge:
    def __init__(
        self, config: dict[str, Any], on_event: Any = None
    ) -> None:
        self.config = config
        self.on_event = on_event  # (name: str, data: dict) -> None, UI hooks
        self.tts_volume = float((config.get("tts") or {}).get("ui_volume", 100)) / 100.0
        llm_cfg = config.get("llm") or {}
        asr_cfg = config.get("asr") or {}
        tts_cfg = config.get("tts") or {}
        server_cfg = config.get("server") or {}

        self.host = server_cfg.get("host") or "0.0.0.0"
        self.port = int(server_cfg.get("port") or 8765)

        asr_provider = (asr_cfg.get("provider") or "whisper").lower()
        if asr_provider == "mimo":
            from mimo_api import build_mimo_asr

            self.asr = build_mimo_asr(asr_cfg)
        else:
            self.asr = LocalWhisperAsr(
                model_size=asr_cfg.get("model_size") or "small",
                language=asr_cfg.get("language") or "zh",
                device=asr_cfg.get("device") or "auto",
                compute_type=asr_cfg.get("compute_type"),
            )
        self.llm = CloudLLM(
            base_url=llm_cfg.get("base_url") or "https://api.openai.com/v1",
            api_key=llm_cfg.get("api_key") or "",
            model=llm_cfg.get("model") or "gpt-4o-mini",
            temperature=float(llm_cfg.get("temperature") or 0.7),
            max_tokens=llm_cfg.get("max_tokens"),
            system_prompt=llm_cfg.get("system_prompt"),
            thinking=llm_cfg.get("thinking"),
        )
        self.tts = build_tts(tts_cfg)
        self.sessions: set[DeviceSession] = set()

    def _emit(self, name: str, data: dict | None = None) -> None:
        if self.on_event is None:
            return
        try:
            self.on_event(name, data or {})
        except Exception:  # noqa: BLE001 - UI hooks must not break the bridge
            log.exception("on_event hook failed: %s", name)

    # ------------------------------------------------------------- ws handler
    async def _handler(self, websocket: Any, *args: Any) -> None:
        async def send_text(data: str) -> None:
            await websocket.send(data)

        async def send_binary(data: bytes) -> None:
            # 下行二进制只有 TTS PCM：按软件音量缩放（UI 滑条实时可调）
            gain = self.tts_volume
            if gain < 0.999:
                from audio_util import pcm16_scale

                data = pcm16_scale(data, gain)
            await websocket.send(data)

        session = DeviceSession(
            send_text=send_text,
            send_binary=send_binary,
            asr=self.asr,
            llm=self.llm,
            tts=self.tts,
            on_event=self.on_event,
        )
        self.sessions.add(session)
        peer = getattr(websocket, "remote_address", None)
        log.info("device connected: %s", peer)
        self._emit("device_connected", {"peer": str(peer)})
        try:
            async for message in websocket:
                if isinstance(message, (bytes, bytearray)):
                    await session.on_binary(bytes(message))
                else:
                    await session.on_text(message)
        except Exception as exc:  # noqa: BLE001
            log.info("connection closed (%s): %s", peer, exc)
        finally:
            self.sessions.discard(session)
            log.info("device disconnected: %s", peer)
            self._emit("device_disconnected", {"peer": str(peer)})

    async def inject_line(self, text: str) -> None:
        targets = list(self.sessions)
        if not targets:
            log.warning("text injection ignored (no connected device)")
            return
        for session in targets:
            try:
                await session.inject_text(text)
            except Exception as exc:  # noqa: BLE001
                log.exception("text injection failed: %s", exc)

    async def _stdin_loop(self) -> None:
        loop = asyncio.get_running_loop()
        log.info("type a line and press Enter to inject text (Ctrl+D/Z to quit input)")
        while True:
            try:
                line = await loop.run_in_executor(None, sys.stdin.readline)
            except Exception:  # noqa: BLE001
                break
            if line == "":
                break  # EOF
            text = line.strip()
            if text:
                await self.inject_line(text)

    async def run(self, stdin: bool = True) -> None:
        _boost_timer_resolution()
        ip = get_lan_ip()
        print(f"[bridge] listening on ws://{ip}:{self.port}  (bind {self.host}:{self.port})")
        print(f"[bridge] set PC_HOST={ip} in device/main/board_config.h before flashing")
        self._emit("server_started", {"ip": ip, "port": self.port, "bind": self.host})
        async with _ws_serve(self._handler, self.host, self.port):
            stdin_task = asyncio.create_task(self._stdin_loop()) if stdin else None
            try:
                await asyncio.Future()  # run forever
            finally:
                if stdin_task is not None:
                    stdin_task.cancel()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Xiaozhi local-voice PC bridge")
    parser.add_argument(
        "config",
        nargs="?",
        default="config.json",
        help="path to config JSON (default: config.json)",
    )
    parser.add_argument(
        "-v", "--verbose", action="store_true", help="debug logging"
    )
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    config_path = Path(args.config)
    if not config_path.is_file():
        example = Path(__file__).with_name("config.example.json")
        print(
            f"config file not found: {config_path}\n"
            f"Copy {example} to {config_path} and fill in your keys.",
            file=sys.stderr,
        )
        return 1

    try:
        config = load_config(config_path)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"failed to load config: {exc}", file=sys.stderr)
        return 1

    bridge = Bridge(config)
    try:
        asyncio.run(bridge.run())
    except KeyboardInterrupt:
        print("\n[bridge] bye")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
