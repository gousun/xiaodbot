"""Provision ESP network settings over USB serial without printing credentials."""
from __future__ import annotations
import argparse, base64, glob, json, os, time, threading
from contextlib import contextmanager
from urllib.parse import urlparse
from typing import Any


_SERIAL_LOCK = threading.Lock()
_PROVISION_LOCK_PATH = "/tmp/spheribot-device-provision.lock"


@contextmanager
def _exclusive_provision():
    """Serialize provisioning across threads and processes on Linux."""
    with _SERIAL_LOCK:
        lock_fd = None
        flock = None
        try:
            if os.name == "posix":
                import fcntl
                flock = fcntl
                lock_fd = os.open(_PROVISION_LOCK_PATH, os.O_CREAT | os.O_RDWR, 0o600)
                flock.flock(lock_fd, flock.LOCK_EX)
            yield
        finally:
            if lock_fd is not None:
                try:
                    flock.flock(lock_fd, flock.LOCK_UN)
                finally:
                    os.close(lock_fd)


def _serial_candidates() -> list[str]:
    paths = sorted(glob.glob("/dev/serial/by-id/*"))
    return [p for p in paths if any(tag in os.path.basename(p).lower() for tag in ("espressif", "esp32", "usb_jtag"))]


def _append_serial_response(buffer: bytearray, chunk: bytes, *, limit: int = 4096) -> None:
    """Keep only a bounded tail; serial output is never logged or returned."""
    if chunk:
        buffer.extend(chunk)
        if len(buffer) > limit:
            del buffer[:-limit]


def _wait_for_serial_token(ser: Any, response: bytearray, token: bytes,
                           deadline: float) -> bool:
    while time.monotonic() < deadline:
        chunk = ser.readline()
        _append_serial_response(response, chunk)
        if token in response:
            return True
    return False


def provision(config: dict[str, Any], serial_port: str | None = None, *, timeout: float = 15.0) -> dict:
    ssid, password, ws_url = config.get("ssid"), config.get("password"), config.get("ws_url")
    if not all(isinstance(v, str) and v for v in (ssid, password, ws_url)):
        raise ValueError("ssid, password and ws_url are required")
    parsed = urlparse(ws_url)
    if parsed.scheme != "ws" or not parsed.hostname:
        raise ValueError("ws_url must be a ws:// endpoint")
    if len(ssid.encode()) > 32 or len(password.encode()) > 63 or len(ws_url.encode()) > 256:
        raise ValueError("network settings exceed supported length")
    port = serial_port or config.get("serial_port")
    if not port:
        candidates = _serial_candidates()
        if len(candidates) != 1: raise RuntimeError("expected exactly one Espressif serial device")
        port = candidates[0]
    raw = json.dumps({"ssid": ssid, "password": password, "ws_url": ws_url}, separators=(",", ":")).encode()
    line = b"netcfg " + base64.b64encode(raw) + b"\n"
    if len(line) > 1024: raise ValueError("provisioning line exceeds 1024 bytes")
    try: import serial
    except ImportError as exc: raise RuntimeError("pyserial is required for provisioning") from exc
    try:
        with _exclusive_provision():
            serial_kwargs = {"timeout": 0.25, "write_timeout": 2}
            if os.name == "posix":
                serial_kwargs["exclusive"] = True
            with serial.Serial(port, 115200, **serial_kwargs) as ser:
                ser.reset_input_buffer()
                deadline = time.monotonic() + max(1.0, min(60.0, timeout))
                response = bytearray()
                # Synchronize with the firmware console before changing NVS.
                # A boot-time help can return BOOT_BUSY; the COMMANDS banner is
                # emitted only after initialization and is the ready signal.
                ser.write(b"help\n"); ser.flush()
                if not _wait_for_serial_token(ser, response, b"COMMANDS:", deadline):
                    raise TimeoutError("device console did not become ready")
                ser.write(b"net status\n"); ser.flush()
                if not _wait_for_serial_token(ser, response, b"NET_STATUS configured=", deadline):
                    raise TimeoutError("device did not return network status")

                # Start a fresh bounded ACK window so old startup/status text
                # can never be mistaken for the result of this netcfg command.
                response.clear()
                ser.write(line); ser.flush()
                while time.monotonic() < deadline:
                    _append_serial_response(response, ser.readline())
                    if b"NET_CONFIG_OK credentials_saved=1" in response:
                        return {"ok": True, "serial_port": str(port), "ws_url": ws_url, "ssid": ssid, "password_saved": True}
                    error_start = response.find(b"NET_CONFIG_ERROR error=")
                    error_done = response.find(b" credentials_omitted=1", error_start + 1) if error_start >= 0 else -1
                    if error_start >= 0 and error_done > error_start:
                        raise RuntimeError("device rejected network configuration")
    except RuntimeError: raise
    except Exception as exc: raise RuntimeError(f"serial provisioning failed ({type(exc).__name__})") from None
    raise TimeoutError("device did not acknowledge provisioning")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Provision ESP settings from a private JSON file")
    parser.add_argument("--config", required=True, help="private JSON file containing ssid/password/ws_url")
    parser.add_argument("--serial-port", default=None); parser.add_argument("--timeout", type=float, default=15.0)
    args = parser.parse_args(argv)
    try:
        with open(args.config, "r", encoding="utf-8") as fh: cfg = json.load(fh)
        result = provision(cfg, args.serial_port, timeout=args.timeout)
    except Exception as exc:
        print(f"provision failed: {type(exc).__name__}"); return 1
    print(json.dumps(result, ensure_ascii=False)); return 0

if __name__ == "__main__": raise SystemExit(main())
