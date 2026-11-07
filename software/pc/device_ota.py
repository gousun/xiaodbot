"""Private ESP OTA upload coordinator and status model."""
from __future__ import annotations

import hashlib
import http.client
import ipaddress
import json
import tempfile
import threading
import time
from typing import Any, BinaryIO

MAX_FIRMWARE_SIZE = 3 * 1024 * 1024
class OtaError(Exception):
    pass


class DeviceOta:
    """One serialized upload at a time; transport credentials stay private."""

    def __init__(self, device_link: Any) -> None:
        self.device_link = device_link
        self._lock = threading.RLock()
        self._upload_lock = threading.Lock()
        self._state: dict[str, Any] = {
            "ok": True, "phase": "idle", "supported": False, "connected": False,
            "received_bytes": 0, "total_bytes": 0, "sent_bytes": 0,
            "message": "", "device_info": None, "error": None,
        }

    def status(self) -> dict[str, Any]:
        with self._lock:
            result = dict(self._state)
            info = result.get("device_info")
            result["device_info"] = dict(info) if isinstance(info, dict) else None
        connection = self.device_link.ota_connection()
        result["connected"] = bool(connection)
        result["supported"] = "ota" in (self.device_link.status().get("device", {}).get("capabilities") or [])
        result.pop("ok", None)
        return {"ok": True, **result}

    def check(self) -> tuple[int, dict[str, Any]]:
        """Read authenticated device metadata without starting maintenance."""
        try:
            connection=self.device_link.ota_connection()
            if not connection:return 409,{'ok':False,'error':'device_not_connected'}
            info=self._get_info(connection)
            self._set(device_info=info)
            return 200,self.status()
        except Exception:return 502,{'ok':False,'error':'ota_info_unavailable'}

    def _set(self, **changes: Any) -> None:
        with self._lock:
            self._state.update(changes)

    @staticmethod
    def _safe_name(name: str | None) -> str:
        if not isinstance(name, str):
            return "firmware.bin"
        base = name.replace("\\", "/").rsplit("/", 1)[-1]
        clean = "".join(char for char in base if char.isprintable() and char not in "\r\n\x00")[:120]
        return clean or "firmware.bin"

    @staticmethod
    def _request(connection: dict, method: str, path: str, *, body: BinaryIO | bytes | None = None,
                 length: int | None = None, headers: dict[str, str] | None = None,
                 timeout: float = 8.0, on_sent: Any = None) -> tuple[int, dict[str, Any] | None]:
        ip, token = connection.get("ip"), connection.get("token")
        if not isinstance(ip, str) or not isinstance(token, str):
            raise OtaError("device OTA connection is unavailable")
        try:
            parsed_ip = ipaddress.IPv4Address(ip)
        except ipaddress.AddressValueError as exc:
            raise OtaError("device OTA address is not a valid IPv4 address") from exc
        if (not parsed_ip.is_private or parsed_ip.is_loopback or parsed_ip.is_multicast or
                parsed_ip.is_unspecified):
            raise OtaError("device OTA address must be a private IPv4 address")
        ip = str(parsed_ip)
        # HTTPConnection talks to the supplied numeric device IP directly and
        # never consults HTTP_PROXY/HTTPS_PROXY/SOCKS settings.
        conn = http.client.HTTPConnection(ip, 80, timeout=timeout)
        request_headers = {"X-OTA-Token": token, "Connection": "close"}
        if headers:
            request_headers.update(headers)
        if isinstance(body, bytes):
            length = len(body)
        if length is not None:
            request_headers["Content-Length"] = str(length)
        try:
            conn.putrequest(method, path)
            for key, value in request_headers.items():
                conn.putheader(key, value)
            conn.endheaders()
            if body is not None:
                if isinstance(body, bytes):
                    conn.send(body)
                    if callable(on_sent): on_sent(len(body))
                else:
                    remaining = length
                    sent_bytes = 0
                    while remaining:
                        chunk = body.read(min(65536, remaining))
                        if not chunk:
                            raise OtaError("temporary firmware file ended early")
                        conn.send(chunk)
                        remaining -= len(chunk)
                        sent_bytes += len(chunk)
                        if callable(on_sent): on_sent(sent_bytes)
            response = conn.getresponse()
            raw = response.read(8192)
            try:
                decoded = json.loads(raw.decode("utf-8")) if raw else None
            except (UnicodeDecodeError, json.JSONDecodeError):
                decoded = None
            return response.status, decoded if isinstance(decoded, dict) else None
        finally:
            conn.close()

    @classmethod
    def _get_info(cls, connection: dict) -> dict[str, Any]:
        status, body = cls._request(connection, "GET", "/ota/info")
        if status != 200 or not isinstance(body, dict) or body.get("ok") is not True:
            raise OtaError("device OTA info request failed")
        return body

    def upload(self, source: BinaryIO, content_length: int, firmware_name: str | None = None) -> tuple[int, dict[str, Any]]:
        if isinstance(content_length, bool) or not isinstance(content_length, int) or not 1 <= content_length <= MAX_FIRMWARE_SIZE:
            return 413, {"ok": False, "error": "firmware size must be 1..3145728 bytes (3 MiB)"}
        if not self._upload_lock.acquire(blocking=False):
            return 409, {"ok": False, "error": "an OTA upload is already in progress"}
        name = self._safe_name(firmware_name)
        self._set(phase="receiving", received_bytes=0, total_bytes=content_length, sent_bytes=0,
                  message=f"Receiving {name}", device_info=None, error=None)
        try:
            with self.device_link.ota_maintenance_guard():
                connection = self.device_link.ota_connection()
                if not connection:
                    raise OtaError("device is not connected or has no OTA session")
                if "ota" not in (self.device_link.status().get("device", {}).get("capabilities") or []):
                    raise OtaError("device does not advertise OTA support")
                boot_before = connection.get("boot_id")
                if not isinstance(boot_before, str) or not boot_before:
                    raise OtaError("device boot ID is unavailable; cannot verify OTA reconnect")
                start_info = self._get_info(connection)
                if start_info.get("ota_supported") is not True:
                    raise OtaError("device OTA is unavailable")
                device_max_size = start_info.get("max_size")
                if (isinstance(device_max_size, bool) or not isinstance(device_max_size, int) or
                        device_max_size <= 0):
                    raise OtaError("device OTA maximum image size is unavailable")
                if content_length > device_max_size:
                    raise OtaError(f"firmware exceeds this device's OTA limit ({device_max_size} bytes)")
                self._set(device_info=start_info)
                hasher = hashlib.sha256()
                received = 0
                with tempfile.NamedTemporaryFile(prefix="spheribot-ota-", suffix=".bin", delete=True) as tmp:
                    deadline = time.monotonic() + 90.0
                    while received < content_length:
                        if time.monotonic() >= deadline:
                            raise OtaError("firmware receive timed out")
                        chunk = source.read(min(65536, content_length - received))
                        if not chunk:
                            raise OtaError("firmware upload ended before Content-Length")
                        received += len(chunk)
                        if received > content_length:
                            raise OtaError("firmware upload exceeded Content-Length")
                        if received == len(chunk) and chunk[0] != 0xE9:
                            raise OtaError("file is not an ESP firmware image")
                        tmp.write(chunk)
                        hasher.update(chunk)
                        self._set(received_bytes=received)
                    tmp.flush()
                    digest = hasher.hexdigest()
                    tmp.seek(0)
                    self._set(phase="uploading", message="Sending firmware to device")
                    try:
                        status, body = self._request(connection, "POST", "/ota/update", body=tmp,
                            length=content_length, headers={"Content-Type": "application/octet-stream",
                            "X-Firmware-SHA256": digest}, timeout=30.0,
                            on_sent=lambda amount: self._set(sent_bytes=amount))
                        self._set(sent_bytes=content_length)
                        if (status != 200 or not isinstance(body, dict) or body.get("ok") is not True or
                                body.get("sha256") != digest):
                            raise OtaError("device rejected the firmware upload")
                        target_partition = body.get("partition")
                        if not isinstance(target_partition, str):
                            raise OtaError("device did not report the target partition")
                    except (OSError, http.client.HTTPException, TimeoutError) as exc:
                        # A lost response is recoverable only after observing a
                        # fresh boot and the exact image hash in running metadata.
                        target_partition = None
                    self._set(phase="rebooting", message="Waiting for device reboot and new session")
                deadline = time.monotonic() + 180.0
                new_connection = None
                info = None
                while time.monotonic() < deadline:
                    current = self.device_link.ota_connection()
                    if (current and current.get("token") != connection.get("token") and
                            current.get("boot_id") and current.get("boot_id") != boot_before):
                        try:
                            candidate = self._get_info(current)
                        except (OSError, http.client.HTTPException, TimeoutError, OtaError):
                            time.sleep(0.4)
                            continue
                        if candidate.get("running_upload_sha256") == digest:
                            new_connection, info = current, candidate
                            break
                    time.sleep(0.25)
                if new_connection is None or info is None:
                    raise OtaError("device did not reconnect with the uploaded firmware hash")
                running_partition = info.get("running_partition")
                if (not isinstance(running_partition, str) or running_partition == start_info.get("running_partition") or
                        not running_partition.startswith("ota_") or
                        (target_partition is not None and running_partition != target_partition)):
                    raise OtaError("reconnected device is running an unexpected OTA partition")
                self._set(phase="verifying", message="Verifying firmware and confirming boot", device_info=info)
                expected_boot_id = new_connection.get("boot_id")
                verify_deadline = time.monotonic() + 20.0
                final_info = None
                while time.monotonic() < verify_deadline:
                    candidate_connection = self.device_link.ota_connection()
                    if (not candidate_connection or candidate_connection.get("boot_id") != expected_boot_id):
                        time.sleep(0.25)
                        continue
                    try:
                        current_info = self._get_info(candidate_connection)
                    except (OSError, http.client.HTTPException, TimeoutError, OtaError):
                        time.sleep(0.25)
                        continue
                    if (current_info.get("running_upload_sha256") != digest or
                            current_info.get("running_partition") != running_partition):
                        time.sleep(0.25)
                        continue
                    new_connection = candidate_connection
                    self._set(device_info=current_info)
                    if current_info.get("pending_verify") is False:
                        final_info = current_info
                        break
                    if current_info.get("pending_verify") is not True:
                        time.sleep(0.25)
                        continue
                    try:
                        confirm_status, confirm_body = self._request(new_connection, "POST", "/ota/confirm",
                            body=json.dumps({"sha256": digest}, separators=(",", ":")).encode("utf-8"),
                            headers={"Content-Type": "application/json"}, timeout=5.0)
                        if (confirm_status == 200 and isinstance(confirm_body, dict) and
                                confirm_body.get("confirmed") is True):
                            # Do not trust the acknowledgement alone; the next
                            # iteration reads pending_verify from fresh info.
                            pass
                    except (OSError, http.client.HTTPException, TimeoutError):
                        # Readback on a current session decides whether the
                        # confirmation committed despite a lost response.
                        pass
                    time.sleep(0.25)
                if final_info is None:
                    raise OtaError("device did not report the matching firmware as confirmed")
                self._set(phase="done", message=f"Firmware {name} confirmed", device_info=final_info,
                          sent_bytes=content_length, error=None)
                return 200, {"ok": True, "phase": "done", "sha256": digest,
                             "partition": running_partition, "device_info": final_info}
        except Exception as exc:
            message = str(exc) if isinstance(exc, OtaError) else f"OTA failed: {type(exc).__name__}"
            self._set(phase="error", message=message, error=message)
            return 502, {"ok": False, "phase": "error", "error": message}
        finally:
            self._upload_lock.release()
