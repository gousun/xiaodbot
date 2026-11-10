#!/usr/bin/env python3
"""设备串口控制台：抓日志、按计划下发命令、统计关键事件。

用于上板验收，不参与固件构建。

    # 只抓 30 秒启动日志
    python tools/device_console.py --reset --seconds 30

    # 按计划发命令（每行 "秒 | 命令"，秒是相对开始的偏移）
    python tools/device_console.py --reset --seconds 120 --plan plan.txt

    # 直接发一条并等结果
    python tools/device_console.py --send "cloud status" --seconds 8

为什么要复位序列而不是让用户按 RST：ESP32-S3 的 USB-Serial-JTAG
把 CDC 的 DTR/RTS 映射到了内部复位，拉开再合上就能重启，
这样日志从头开始，不会漏掉 init 阶段的输出。
"""

from __future__ import annotations

import argparse
import re
import sys
import time

try:
    import serial  # pyserial，IDF 的 python 环境里自带
except ImportError:
    sys.exit("需要 pyserial：用 IDF 的 python 环境运行，或 pip install pyserial")


# 日志里值得单独标出来的行。上板时最怕翻几百行去找一行失败。
INTERESTING = re.compile(
    r"(CLOUD_|ASR_|TTS_|LLM_|SESSION_|ACTION_|SHOT_|WAKE_|NETWORK_SERVICE_INIT|"
    r"WIFI_|STA_|ip=|error|Error|ERROR|FAIL|assert|abort|Guru|panic|rst:|boot:)",
    re.IGNORECASE,
)


def decode(raw: bytes) -> str:
    return raw.decode("utf-8", errors="replace")


def load_plan(path: str | None, inline: list[str]) -> list[tuple[float, str]]:
    entries: list[tuple[float, str]] = []
    if path:
        with open(path, encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                delay, _, command = line.partition("|")
                entries.append((float(delay.strip()), command.strip()))
    for offset, item in enumerate(inline):
        entries.append((float(offset), item))
    entries.sort(key=lambda pair: pair[0])
    return entries


def open_port(port: str, baud: int) -> "serial.Serial":
    ser = serial.Serial()
    ser.port = port
    ser.baudrate = baud
    ser.timeout = 0.05
    # DTR/RTS 保持放开：这块板的 USB-Serial-JTAG 把这两个信号接到内部复位上，
    # 打开端口时若被拉低就会顺手复位设备，日志从 boot 重来（而且会打断正在跑的一轮对话）。
    ser.dtr = False
    ser.rts = False
    ser.open()
    return ser


def reopen(port: str, baud: int, deadline_s: float = 30.0) -> "serial.Serial":
    """USB CDC 掉线后重开端口。插着的板子偶尔会因为枚举抖动丢句柄，
    一次异常就把整段抓取作废太亏——实测 23 秒时抛 ClearCommError。"""
    give_up = time.time() + deadline_s
    while time.time() < give_up:
        try:
            return open_port(port, baud)
        except (serial.SerialException, OSError):
            time.sleep(0.5)
    raise SystemExit(f"串口 {port} 在 {deadline_s:.0f}s 内没能重新打开")


def hard_reset(ser: "serial.Serial") -> None:
    """ESP32-S3 USB-Serial-JTAG 的复位：RTS 拉低 EN，再放开。"""
    ser.setDTR(False)
    ser.setRTS(True)
    time.sleep(0.15)
    ser.setRTS(False)
    time.sleep(0.05)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", default="COM40")
    parser.add_argument("--baud", type=int, default=115200)
    parser.add_argument("--seconds", type=float, default=30.0)
    parser.add_argument("--reset", action="store_true", help="先复位，从 boot 开始抓")
    parser.add_argument("--plan", help="命令计划文件")
    parser.add_argument("--send", action="append", default=[], help="立即要发的命令，可重复")
    parser.add_argument("--log", help="同时把原始日志写进这个文件")
    # 端口"假活"：句柄还在、read() 只返回空，pyserial 不报错，日志却再也来不了。
    # 这块板的 USB-Serial-JTAG 在持续 TLS + 音频负载下会这样，实测两次。
    # 默认给 40s：设备空闲时日志很稀疏（只有每 3 秒的呼吸灯心跳，呼吸停了就
    # 一条都没有），15s 会在完全正常的空闲期误判并重开端口，正好撞上一轮对话
    # 就会丢掉半截日志。真掉线时 40s 发现也完全够用。
    parser.add_argument("--stall", type=float, default=40.0,
                        help="连续多少秒收不到任何字节就判定链路已死并重开端口")
    args = parser.parse_args()

    plan = load_plan(args.plan, args.send)
    sink = open(args.log, "w", encoding="utf-8") if args.log else None

    ser = open_port(args.port, args.baud)

    if args.reset:
        hard_reset(ser)
        ser.reset_input_buffer()

    started = time.time()
    last_data = started
    pending = list(plan)
    echo_next = 0
    line_buffer = ""
    stats = {"lines": 0, "interesting": 0, "drops": 0}

    try:
        while True:
            now = time.time() - started
            if now >= args.seconds:
                break

            while pending and now >= pending[0][0]:
                delay, command = pending.pop(0)
                stamp = f"[{now:6.1f}s] >>> {command}"
                print(stamp, flush=True)
                if sink:
                    sink.write(stamp + "\n")
                    sink.flush()
                try:
                    ser.write((command + "\r\n").encode())
                except (serial.SerialException, OSError):
                    stats["drops"] += 1
                    print(f"[{now:6.1f}s] !!! 写命令时端口掉了，重开", flush=True)
                    ser.close()
                    ser = reopen(args.port, args.baud)
                    ser.write((command + "\r\n").encode())

            try:
                chunk = ser.read(4096)
            except (serial.SerialException, OSError) as error:
                stats["drops"] += 1
                print(f"[{now:6.1f}s] !!! 读串口失败（{error}），重开端口", flush=True)
                try:
                    ser.close()
                except Exception:
                    pass
                ser = reopen(args.port, args.baud)
                continue
            if not chunk:
                if time.time() - last_data > args.stall:
                    stats["drops"] += 1
                    print(f"[{now:6.1f}s] !!! 连续 {args.stall:.0f}s 没有任何字节，重开端口",
                          flush=True)
                    try:
                        ser.close()
                    except Exception:
                        pass
                    ser = reopen(args.port, args.baud)
                    last_data = time.time()
                continue
            last_data = time.time()
            text = decode(chunk)
            if sink:
                sink.write(text)
                sink.flush()
            line_buffer += text
            while "\n" in line_buffer:
                line, _, line_buffer = line_buffer.partition("\n")
                line = line.rstrip("\r")
                if not line:
                    continue
                stats["lines"] += 1
                if INTERESTING.search(line):
                    stats["interesting"] += 1
                    print(f"[{now:6.1f}s] {line}", flush=True)
                elif args.log is None:
                    print(f"[{now:6.1f}s] {line}", flush=True)
            echo_next += len(chunk)
    except KeyboardInterrupt:
        pass
    finally:
        ser.close()
        if sink:
            sink.close()

    print(
        f"--- 结束：{args.seconds:.0f}s，读到 {stats['lines']} 行，"
        f"其中关键行 {stats['interesting']}，端口掉线 {stats['drops']} 次",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
