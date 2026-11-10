"""录音链路验收：让设备录一段音，同时用 PC 扬声器把 wav 放给它听。

没有嘴的人怎么测 ASR：把一段已知文本的 16kHz 单声道 wav 从笔记本扬声器放出来，
设备麦克风录进去，再看转写结果对不对。播放必须和录音窗口重叠，所以用一个
后台线程在延迟后开播，主线程只管读串口。

    python tools/device_asr_probe.py --wav /path/to/audio.wav --ms 7500
"""

from __future__ import annotations

import argparse
import re
import sys
import threading
import time

import serial

KEY = re.compile(r"(CLOUD_ASR|ASR_[A-Z_]+|CLOUD_NET|MEM )")


def play_after(path: str, delay: float, result: dict) -> None:
    time.sleep(delay)
    try:
        import winsound
        result["started"] = time.time()
        winsound.PlaySound(path, winsound.SND_FILENAME)
        result["done"] = time.time()
    except Exception as exc:  # noqa: BLE001 - 播放失败要如实报出来
        result["error"] = str(exc)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", default="COM40")
    parser.add_argument("--baud", type=int, default=115200)
    parser.add_argument("--wav", required=True)
    parser.add_argument("--ms", type=int, default=7500, help="录音时长")
    parser.add_argument("--delay", type=float, default=1.0, help="发命令后多久开始播放")
    parser.add_argument("--seconds", type=float, default=30.0)
    args = parser.parse_args()

    ser = serial.Serial(args.port, args.baud, timeout=0.05)
    ser.reset_input_buffer()

    play_state: dict = {}
    threading.Thread(target=play_after, args=(args.wav, args.delay, play_state),
                     daemon=True).start()

    stamp = f"[0.0s] >>> cloud asr {args.ms}"
    print(stamp, flush=True)
    ser.write(f"cloud asr {args.ms}\r\n".encode())

    started = time.time()
    buffer = ""
    try:
        while time.time() - started < args.seconds:
            chunk = ser.read(4096)
            if not chunk:
                continue
            buffer += chunk.decode("utf-8", errors="replace")
            while "\n" in buffer:
                line, _, buffer = buffer.partition("\n")
                line = line.rstrip("\r")
                now = time.time() - started
                if KEY.search(line):
                    print(f"[{now:5.1f}s] {line}", flush=True)
                if "CLOUD_ASR ok=" in line:
                    print(f"--- 播放结束于 {play_state.get('done', 0) - started:.1f}s "
                          f"error={play_state.get('error')}", flush=True)
                    return 0
    finally:
        ser.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
