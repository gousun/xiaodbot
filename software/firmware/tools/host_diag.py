#!/usr/bin/env python3
"""Run the ESP bring-up command protocol and optionally save verified WAV/JPEG data."""

from __future__ import annotations

import argparse
import glob
import re
import shlex
import sys
import time
import wave
from pathlib import Path
from typing import BinaryIO


FNV_OFFSET = 2166136261
FNV_PRIME = 16777619
EXPECTED_PCM_BYTES = 16000 * 3 * 2 * 2
MAX_LINE_BYTES = 8192
MAX_CAMERA_JPEG_BYTES = 16 * 1024
COMMANDS = {"status", "i2c", "tone", "sound", "record", "loop", "codecprobe", "selfloop", "adcprobe", "adcreset", "play", "dump", "led", "breathe", "screen", "camera", "stop"}
DONE_RE = re.compile(
    r"^CMD_DONE cmd=([a-z][a-z0-9]*) rc=(\S+) stop_rc=(\S+) cancelled=([01])$"
)
BEGIN_RE = re.compile(
    r"^AUDIO_BEGIN rate=(\d+) channels=(\d+) bits=(\d+) bytes=(\d+) fnv1a=([0-9a-fA-F]{8})$"
)
DATA_RE = re.compile(r"^AUDIO_DATA offset=(\d+) ([0-9a-fA-F]+)$")
END_RE = re.compile(r"^AUDIO_END bytes=(\d+) fnv1a=([0-9a-fA-F]{8})$")
CAMERA_BEGIN_RE = re.compile(
    r"^CAMERA_BEGIN width=(\d+) height=(\d+) format=JPEG bytes=(\d+) fnv1a=([0-9a-fA-F]{8})$"
)
CAMERA_DATA_RE = re.compile(r"^CAMERA_DATA offset=(\d+) ([0-9a-fA-F]+)$")
CAMERA_END_RE = re.compile(r"^CAMERA_END bytes=(\d+) fnv1a=([0-9a-fA-F]{8})$")


class HostDiagError(Exception):
    pass


def fnv1a(data: bytes) -> int:
    value = FNV_OFFSET
    for byte in data:
        value = ((value ^ byte) * FNV_PRIME) & 0xFFFFFFFF
    return value


def normalize_command(value: str) -> tuple[str, str]:
    try:
        words = shlex.split(value)
    except ValueError as exc:
        raise HostDiagError(f"invalid --command {value!r}: {exc}") from exc
    if not words:
        raise HostDiagError("--command cannot be empty")

    name = words[0]
    if name in COMMANDS and len(words) == 1:
        return " ".join(words), name
    if name == "screen" and len(words) == 2 and words[1] in {"test", "info", "clear", "white", "compat", "status"}:
        return f"screen {words[1]}", name
    if name == "camera" and len(words) == 2 and words[1] in {"probe", "info", "capture", "dump", "off"}:
        return f"camera {words[1]}", name
    if words == ["stop", "motion"]:
        return "stop motion", "stop"
    if name == "servo" and len(words) == 2 and words[1] in {str(n) for n in range(6)}:
        return f"servo {words[1]}", name
    if name == "servo" and len(words) == 3 and words[1] == "sweep" and words[2] in {str(n) for n in range(6)}:
        return f"servo sweep {words[2]}", name
    if name == "motor" and len(words) == 2 and words[1] in {"1", "2"}:
        return f"motor {words[1]}", name
    if name == "hold" and len(words) == 2 and words[1] in {"1", "2", "both"}:
        return f"hold {words[1]}", name
    raise HostDiagError(
        f"unsupported command {value!r}; use i2c, status, tone, sound, record, loop, selfloop, "
        "codecprobe, adcprobe, adcreset, play, dump, led, breathe, screen [test|info|clear|white|compat|status], camera [probe|info|capture|dump|off], servo 0..5, servo sweep 0..5, motor 1..2, hold 1|2|both, stop, or stop motion"
    )


def find_default_port() -> str:
    by_id_dir = Path("/dev/serial/by-id")
    candidates = sorted(glob.glob(str(by_id_dir / "*")))
    preferred = [
        path for path in candidates
        if "espressif" in Path(path).name.lower() or "usb_jtag" in Path(path).name.lower()
    ]
    if len(preferred) == 1:
        return preferred[0]
    if not preferred and len(candidates) == 1:
        return candidates[0]
    if not candidates:
        raise HostDiagError(
            "no stable USB serial path found under /dev/serial/by-id; pass --port explicitly"
        )
    raise HostDiagError(
        "multiple or ambiguous /dev/serial/by-id devices found; pass the ESP path with --port"
    )


class DumpCapture:
    def __init__(self) -> None:
        self.begin: tuple[int, int, int, int, int] | None = None
        self.end: tuple[int, int] | None = None
        self.data = bytearray()
        self.error: str | None = None

    def _fail(self, message: str) -> None:
        if self.error is None:
            self.error = message

    def feed(self, line: str) -> bool:
        """Consume an audio protocol line; return True for hidden hex data lines."""
        if line.startswith("AUDIO_DATA"):
            match = DATA_RE.fullmatch(line)
            if not match:
                self._fail("malformed AUDIO_DATA line")
                return True
            if self.begin is None or self.end is not None:
                self._fail("AUDIO_DATA outside AUDIO_BEGIN/AUDIO_END")
                return True
            offset = int(match.group(1))
            encoded = match.group(2)
            if len(encoded) % 2:
                self._fail("AUDIO_DATA has an odd number of hex digits")
                return True
            try:
                chunk = bytes.fromhex(encoded)
            except ValueError:
                self._fail("AUDIO_DATA contains invalid hexadecimal data")
                return True
            if not chunk or len(chunk) > 128:
                self._fail("AUDIO_DATA chunk size is outside 1..128 bytes")
                return True
            if offset != len(self.data):
                self._fail(f"AUDIO_DATA offset {offset} does not match {len(self.data)}")
                return True
            self.data.extend(chunk)
            if self.begin is not None and len(self.data) > self.begin[3]:
                self._fail("AUDIO_DATA exceeds declared byte count")
            return True

        if line.startswith("AUDIO_BEGIN"):
            match = BEGIN_RE.fullmatch(line)
            if not match:
                self._fail("malformed AUDIO_BEGIN line")
            elif self.begin is not None or self.end is not None:
                self._fail("duplicate AUDIO_BEGIN line")
            else:
                self.begin = (
                    int(match.group(1)), int(match.group(2)), int(match.group(3)),
                    int(match.group(4)), int(match.group(5), 16),
                )
            return False

        if line.startswith("AUDIO_END"):
            match = END_RE.fullmatch(line)
            if not match:
                self._fail("malformed AUDIO_END line")
            elif self.begin is None or self.end is not None:
                self._fail("unexpected or duplicate AUDIO_END line")
            else:
                self.end = (int(match.group(1)), int(match.group(2), 16))
            return False

        if line.startswith("AUDIO_DUMP status=ERROR"):
            self._fail(f"firmware reported {line}")
            return False

        return line.startswith("AUDIO_DATA")

    def validated(self) -> bytes:
        if self.error:
            raise HostDiagError(self.error)
        if self.begin is None:
            raise HostDiagError("dump did not contain AUDIO_BEGIN")
        if self.end is None:
            raise HostDiagError("dump did not contain AUDIO_END")

        rate, channels, bits, declared_bytes, begin_hash = self.begin
        end_bytes, end_hash = self.end
        actual_hash = fnv1a(bytes(self.data))
        if (rate, channels, bits) != (16000, 2, 16):
            raise HostDiagError(
                f"unexpected PCM format: rate={rate} channels={channels} bits={bits}"
            )
        if declared_bytes != len(self.data) or end_bytes != len(self.data):
            raise HostDiagError(
                f"byte count mismatch: begin={declared_bytes} end={end_bytes} actual={len(self.data)}"
            )
        if declared_bytes != EXPECTED_PCM_BYTES:
            raise HostDiagError(
                f"unexpected recording size: expected={EXPECTED_PCM_BYTES} actual={declared_bytes}"
            )
        if begin_hash != actual_hash or end_hash != actual_hash:
            raise HostDiagError(
                f"FNV-1a mismatch: begin={begin_hash:08x} end={end_hash:08x} actual={actual_hash:08x}"
            )
        if len(self.data) % (channels * (bits // 8)) != 0:
            raise HostDiagError("PCM byte count is not aligned to a complete audio frame")
        return bytes(self.data)


class CameraDumpCapture:
    def __init__(self) -> None:
        self.begin: tuple[int, int, int, int] | None = None
        self.end: tuple[int, int] | None = None
        self.data = bytearray()
        self.error: str | None = None

    def _fail(self, message: str) -> None:
        if self.error is None:
            self.error = message

    def feed(self, line: str) -> bool:
        if line.startswith("CAMERA_DATA"):
            match = CAMERA_DATA_RE.fullmatch(line)
            if not match:
                self._fail("malformed CAMERA_DATA line")
                return True
            if self.begin is None or self.end is not None:
                self._fail("CAMERA_DATA outside CAMERA_BEGIN/CAMERA_END")
                return True
            offset = int(match.group(1))
            encoded = match.group(2)
            if len(encoded) % 2:
                self._fail("CAMERA_DATA has an odd number of hex digits")
                return True
            try:
                chunk = bytes.fromhex(encoded)
            except ValueError:
                self._fail("CAMERA_DATA contains invalid hexadecimal data")
                return True
            if not chunk or len(chunk) > 48:
                self._fail("CAMERA_DATA chunk size is outside 1..48 bytes")
                return True
            if offset != len(self.data):
                self._fail(f"CAMERA_DATA offset {offset} does not match {len(self.data)}")
                return True
            self.data.extend(chunk)
            if len(self.data) > MAX_CAMERA_JPEG_BYTES:
                self._fail("CAMERA_DATA exceeds the JPEG size limit")
            if self.begin is not None and len(self.data) > self.begin[2]:
                self._fail("CAMERA_DATA exceeds declared byte count")
            return True

        if line.startswith("CAMERA_BEGIN"):
            match = CAMERA_BEGIN_RE.fullmatch(line)
            if not match:
                self._fail("malformed CAMERA_BEGIN line")
            elif self.begin is not None or self.end is not None:
                self._fail("duplicate CAMERA_BEGIN line")
            else:
                self.begin = (
                    int(match.group(1)), int(match.group(2)), int(match.group(3)),
                    int(match.group(4), 16),
                )
                if self.begin[2] <= 0 or self.begin[2] > MAX_CAMERA_JPEG_BYTES:
                    self._fail("declared JPEG byte count is outside 1..16384")
            return False

        if line.startswith("CAMERA_END"):
            match = CAMERA_END_RE.fullmatch(line)
            if not match:
                self._fail("malformed CAMERA_END line")
            elif self.begin is None or self.end is not None:
                self._fail("unexpected or duplicate CAMERA_END line")
            else:
                self.end = (int(match.group(1)), int(match.group(2), 16))
            return False

        if line.startswith("CAMERA_DUMP status=ERROR"):
            self._fail(f"firmware reported {line}")
            return False
        return False

    def validated(self) -> bytes:
        if self.error:
            raise HostDiagError(self.error)
        if self.begin is None:
            raise HostDiagError("camera dump did not contain CAMERA_BEGIN")
        if self.end is None:
            raise HostDiagError("camera dump did not contain CAMERA_END")
        width, height, declared_bytes, begin_hash = self.begin
        end_bytes, end_hash = self.end
        actual_hash = fnv1a(bytes(self.data))
        if (width, height) != (160, 120):
            raise HostDiagError(f"unexpected JPEG dimensions: {width}x{height}")
        if declared_bytes != len(self.data) or end_bytes != len(self.data):
            raise HostDiagError(
                f"JPEG byte count mismatch: begin={declared_bytes} end={end_bytes} actual={len(self.data)}"
            )
        if declared_bytes > MAX_CAMERA_JPEG_BYTES:
            raise HostDiagError(f"JPEG exceeds {MAX_CAMERA_JPEG_BYTES}-byte limit")
        if begin_hash != actual_hash or end_hash != actual_hash:
            raise HostDiagError(
                f"JPEG FNV-1a mismatch: begin={begin_hash:08x} end={end_hash:08x} actual={actual_hash:08x}"
            )
        if len(self.data) < 4 or self.data[:2] != b"\xff\xd8" or self.data[-2:] != b"\xff\xd9":
            raise HostDiagError("JPEG is missing a valid SOI or EOI marker")
        return bytes(self.data)


class SerialSession:
    def __init__(self, serial_port, log_file: BinaryIO | None) -> None:
        self.port = serial_port
        self.log_file = log_file
        self.buffer = bytearray()

    def write_command(self, command: str) -> None:
        payload = (command + "\n").encode("ascii")
        self.port.write(payload)
        self.port.flush()
        print(f"[host] {command}")

    def read_line(self, deadline: float) -> str | None:
        while time.monotonic() < deadline:
            newline = self.buffer.find(b"\n")
            if newline >= 0:
                raw_line = bytes(self.buffer[:newline])
                del self.buffer[:newline + 1]
                return raw_line.rstrip(b"\r").decode("utf-8", errors="replace")

            chunk = self.port.read(4096)
            if chunk:
                if self.log_file is not None:
                    self.log_file.write(chunk)
                    self.log_file.flush()
                self.buffer.extend(chunk)
                if len(self.buffer) > MAX_LINE_BYTES and b"\n" not in self.buffer:
                    raise HostDiagError("serial line exceeded the 8192-byte protocol limit")
        return None

    @staticmethod
    def show_device_line(line: str) -> None:
        if not line.startswith(("AUDIO_DATA", "CAMERA_DATA")):
            print(line)

    def wait_command(
        self, command: str, command_name: str, deadline: float
    ) -> tuple[str, int, DumpCapture | CameraDumpCapture | None, str]:
        saw_begin = False
        capture: DumpCapture | CameraDumpCapture | None
        if command_name == "dump":
            capture = DumpCapture()
        elif command == "camera dump":
            capture = CameraDumpCapture()
        else:
            capture = None

        while time.monotonic() < deadline:
            line = self.read_line(deadline)
            if line is None:
                break
            if capture is not None:
                hide_line = capture.feed(line)
            else:
                hide_line = line.startswith(("AUDIO_DATA", "CAMERA_DATA"))
            if not hide_line:
                self.show_device_line(line)

            if line.startswith("CMD_BEGIN cmd="):
                saw_begin = line == f"CMD_BEGIN cmd={command_name}"
            if line.startswith("CMD_REJECTED"):
                raise HostDiagError(f"firmware rejected {command!r}: {line}")

            match = DONE_RE.fullmatch(line)
            if match:
                done_name, rc, stop_rc, cancelled = match.groups()
                if done_name != command_name:
                    raise HostDiagError(
                        f"received CMD_DONE for {done_name!r} while waiting for {command_name!r}"
                    )
                if not saw_begin:
                    raise HostDiagError(f"CMD_DONE for {command_name!r} arrived without CMD_BEGIN")
                return rc, int(cancelled), capture, stop_rc

        raise HostDiagError(f"timed out waiting for CMD_DONE cmd={command_name}")


def write_wav(path: Path, pcm: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wav_file:
        wav_file.setnchannels(2)
        wav_file.setsampwidth(2)
        wav_file.setframerate(16000)
        wav_file.writeframes(pcm)


def write_jpeg(path: Path, jpeg: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    try:
        with temporary.open("wb") as jpeg_file:
            jpeg_file.write(jpeg)
            jpeg_file.flush()
        temporary.replace(path)
    except Exception:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def send_final_stop(session: SerialSession, command: str) -> None:
    try:
        session.write_command(command)
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            line = session.read_line(deadline)
            if line is None:
                break
            SerialSession.show_device_line(line)
            match = DONE_RE.fullmatch(line)
            if match:
                cmd, rc, stop_rc, cancelled = match.groups()
                print(f"[host] final {command} observed CMD_DONE cmd={cmd} rc={rc} stop_rc={stop_rc} cancelled={cancelled}")
                return
    except Exception as exc:  # best effort during cleanup
        print(f"[host] final stop attempt failed: {exc}", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", help="serial device; default selects one stable /dev/serial/by-id path")
    parser.add_argument(
        "--command", action="append", dest="commands",
        help="firmware command to run (repeatable; quote arguments, e.g. --command 'servo 0')",
    )
    parser.add_argument(
        "--timeout", type=float, default=180.0,
        help="overall command-sequence timeout in seconds (default: 180)",
    )
    parser.add_argument("--log", type=Path, help="save raw received serial bytes to this file")
    parser.add_argument("--wav", type=Path, help="write one verified dump command as stereo PCM WAV")
    parser.add_argument("--jpeg", type=Path, help="write one verified camera dump as JPEG")
    args = parser.parse_args(argv)

    try:
        commands = [normalize_command(value) for value in args.commands] if args.commands else [("status", "status")]
        if args.timeout <= 0:
            raise HostDiagError("--timeout must be positive")
        heavy_commands = sum(name in {"record", "loop", "codecprobe", "selfloop", "adcprobe", "adcreset", "dump"} for _, name in commands)
        sound_commands = sum(name == "sound" for _, name in commands)
        hold_commands = sum(name == "hold" for _, name in commands)
        servo_sweep_commands = sum(command.startswith("servo sweep ") for command, _ in commands)
        camera_init_commands = sum(
            command in {"camera", "camera info", "camera capture"}
            for command, _ in commands
        )
        camera_probe_commands = sum(command == "camera probe" for command, _ in commands)
        camera_dump_commands = sum(command == "camera dump" for command, _ in commands)
        camera_off_commands = sum(command == "camera off" for command, _ in commands)
        minimum_timeout = (20 * heavy_commands + 15 * sound_commands + 120 * hold_commands
                           + 15 * servo_sweep_commands
                           + 30 * camera_init_commands + 20 * camera_dump_commands
                           + 20 * camera_probe_commands + 5 * camera_off_commands)
        if args.timeout < minimum_timeout:
            raise HostDiagError(
                "--timeout must reserve 20 seconds per audio capture/dump, 15 seconds per sound, "
                "15 seconds per servo sweep, 120 seconds per hold, 30 seconds per camera info/capture, 20 seconds per camera dump, "
                "20 seconds per camera probe, and 5 seconds per camera off"
            )
        dump_count = sum(name == "dump" for _, name in commands)
        if args.wav and dump_count != 1:
            raise HostDiagError("--wav requires exactly one --command dump")
        camera_dump_indexes = [i for i, (command, _) in enumerate(commands) if command == "camera dump"]
        if args.jpeg:
            if args.wav:
                raise HostDiagError("--wav and --jpeg cannot be used together")
            if len(camera_dump_indexes) != 1:
                raise HostDiagError("--jpeg requires exactly one --command 'camera dump'")
            dump_index = camera_dump_indexes[0]
            if not any(command in {"camera", "camera capture"} for command, _ in commands[:dump_index]):
                raise HostDiagError("--jpeg requires a preceding --command 'camera capture'")

        port = args.port or find_default_port()
        try:
            import serial  # type: ignore[import-not-found]
        except ImportError as exc:
            raise HostDiagError("pyserial is required; install it with: python3 -m pip install pyserial") from exc

        log_file: BinaryIO | None = None
        if args.log:
            args.log.parent.mkdir(parents=True, exist_ok=True)
            log_file = args.log.open("wb")

        try:
            serial_port = serial.Serial(
                port=None,
                baudrate=115200,
                timeout=0.1,
                write_timeout=2.0,
                dsrdtr=False,
                exclusive=True,
            )
            serial_port.dtr = False
            serial_port.rts = False
            serial_port.port = port
        except Exception:
            if log_file is not None:
                log_file.close()
            raise
        session: SerialSession | None = None
        final_stop_command = "stop"
        try:
            serial_port.open()
            print(f"[host] opened {port} at 115200 baud (DTR=0 RTS=0)")
            session = SerialSession(serial_port, log_file)
            deadline = time.monotonic() + args.timeout
            session.write_command("help")
            ready_deadline = min(deadline, time.monotonic() + 30.0)
            ready = False
            while time.monotonic() < ready_deadline:
                line = session.read_line(ready_deadline)
                if line is None:
                    break
                SerialSession.show_device_line(line)
                if line.startswith("COMMANDS:"):
                    ready = True
                    break
            if not ready:
                raise HostDiagError("timed out waiting for firmware COMMANDS: ready banner")

            for command, command_name in commands:
                if time.monotonic() >= deadline:
                    raise HostDiagError("overall timeout expired before the next command")
                session.write_command(command)
                rc, cancelled, capture, stop_rc = session.wait_command(command, command_name, deadline)
                if rc != "ESP_OK" or stop_rc != "ESP_OK":
                    raise HostDiagError(
                        f"command {command!r} failed: rc={rc} stop_rc={stop_rc} cancelled={cancelled}"
                    )
                if cancelled and command_name != "stop":
                    raise HostDiagError(f"command {command!r} was cancelled")

                if command_name == "dump":
                    assert capture is not None
                    pcm = capture.validated()
                    checksum = fnv1a(pcm)
                    print(f"DUMP_SUMMARY bytes={len(pcm)} fnv1a={checksum:08x}")
                    if args.wav:
                        write_wav(args.wav, pcm)
                        print(f"WAV_WRITTEN path={args.wav} rate=16000 channels=2 bits=16 frames={len(pcm) // 4}")
                elif command == "camera dump":
                    assert isinstance(capture, CameraDumpCapture)
                    jpeg = capture.validated()
                    checksum = fnv1a(jpeg)
                    print(f"CAMERA_DUMP_SUMMARY bytes={len(jpeg)} fnv1a={checksum:08x}")
                    if args.jpeg:
                        write_jpeg(args.jpeg, jpeg)
                        print(f"JPEG_WRITTEN path={args.jpeg} bytes={len(jpeg)} fnv1a={checksum:08x}")
                print(f"COMMAND_OK cmd={command_name}")
            final_stop_command = "stop motion"
            return 0
        finally:
            if session is not None:
                send_final_stop(session, final_stop_command)
            if serial_port.is_open:
                serial_port.close()
            if log_file is not None:
                log_file.close()
    except HostDiagError as exc:
        print(f"host_diag: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("host_diag: interrupted", file=sys.stderr)
        return 130
    except Exception as exc:
        print(f"host_diag: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
