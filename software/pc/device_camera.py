"""On-demand, RAM-only low-rate camera preview from the ESP device."""
from __future__ import annotations
from camera_audio_policy import supports_concurrent, voice_allows_camera

import hashlib
import http.client
import ipaddress
import json
import logging
import re
import threading
import time
from dataclasses import dataclass, replace
from typing import Any, Callable

CAMERA_START_PATH = "/camera/start"
CAMERA_STOP_PATH = "/camera/stop"
CAMERA_STATUS_PATH = "/camera/status"
CAMERA_FRAME_PATH = "/camera/frame"
CAMERA_INTERVAL_SEC = 0.5
STANDBY_STATUS_INTERVAL_SEC = 2.5
HTTP_TIMEOUT_SEC = 2.0
MAX_STATUS_BYTES = 4096
MAX_FRAME_BYTES = 128 * 1024
MAX_FRAME_AGE_MS = 3000
MAX_TRANSIENT_GET_RETRIES = 3
EXPECTED_WIDTH = 640
EXPECTED_HEIGHT = 480

_REMOTE_STATES = {"stopped", "starting", "running", "paused", "stopping", "error",
                  "warm_standby"}
_SAFE_REASONS = {"disconnected", "unsupported", "manual", "maintenance",
                 "provisioning", "voice", "device_paused", "device_error",
                 "camera_error", "frame_not_ready", "connection_changed", "network_retry",
                 "wake_required", "standalone"}


def _device_run_mode(link: Any) -> str | None:
    """读设备当前运行模式。读不到就返回 None，让调用方按“不知道”处理。"""
    try:
        device = (link.status() or {}).get("device") or {}
        mode = device.get("run_mode")
        return mode if isinstance(mode, str) else None
    except Exception:
        return None
_CAMERA_PROTOCOL_CODES = {
    "camera_start_rejected", "camera_stop_rejected", "device_address_invalid",
    "frame_checksum_header_invalid", "frame_checksum_mismatch", "frame_content_type_invalid",
    "frame_dimensions_invalid", "frame_header_invalid", "frame_header_out_of_range",
    "frame_length_header_mismatch", "frame_length_invalid", "frame_stale",
    "frame_status_mismatch", "jpeg_dimensions_mismatch", "jpeg_marker_invalid",
    "jpeg_rotation_failed", "jpeg_rotation_output_too_large",
    "request_deadline_exceeded", "request_deadline_or_socket_error",
    "response_length_missing", "response_too_large", "response_truncated", "status_empty",
    "status_error_invalid", "status_frame_ready_invalid", "status_invalid",
    "status_numeric_invalid", "status_rejected", "status_state_invalid",
}
_DIAGNOSTIC_CODES = _CAMERA_PROTOCOL_CODES | {
    "device_reported_error", "device_status_error", "transport_error", "protocol_error",
    "network_deadline", "network_socket_error", "network_response_truncated",
    "network_timeout", "network_os_error", "network_http_exception",
}
_ESP_ERROR_RE = re.compile(r"(?:ESP_OK|ESP_FAIL|ESP_ERR_[A-Z0-9_]{1,56})\Z")
_CAMERA_INIT_STAGES = {"idle", "sccb", "init", "capture", "validate", "copy", "cleanup", "ready"}
_CAMERA_HEAP_FIELDS = (
    "internal_free_before_init", "internal_largest_before_init",
    "dma_free_before_init", "dma_largest_before_init",
)
_RTC_DIAG_STAGES = {"idle", "init", "peer_open", "new_connection", "send_offer",
                    "mainloop", "message", "channel_open", "send_data"}
_RTC_DIAG_BOOL_FIELDS = {"available", "peer_running", "peer_connected", "channel_open",
                         "conversation_lease_active"}
_RTC_DIAG_COUNT_FIELDS = {"frames_sent", "packets_sent", "send_failures", "internal_free",
                          "internal_largest", "dma_free", "dma_largest",
                          "internal_free_before_worker", "internal_largest_before_worker"}
_CAMERA_LIFECYCLE_BOOL_FIELDS = {"driver_initialized", "warm_standby", "held_frame",
                                 "capture_active"}
_log = logging.getLogger(__name__)


@dataclass(frozen=True)
class CameraFrame:
    """Immutable latest JPEG snapshot held only in process memory."""

    jpeg: bytes
    width: int
    height: int
    sequence: int
    frame_age_ms: int
    fetched_at: float
    connection_identity: tuple[Any, ...]
    transport: str = "http_legacy"
    wake_epoch: int | None = None


class CameraProtocolError(RuntimeError):
    def __init__(self, code: str) -> None:
        self.code = code if code in _CAMERA_PROTOCOL_CODES else "protocol_error"
        super().__init__(self.code)


class DeviceCamera:
    """One process-wide worker and one latest-frame slot; nothing is persisted."""

    def __init__(self, device_link: Any, voice: Any = None, runtime: Any = None, *,
                 http_connection_factory: Callable[..., Any] = http.client.HTTPConnection,
                 interval_sec: float = CAMERA_INTERVAL_SEC,
                 timeout_sec: float = HTTP_TIMEOUT_SEC,
                 accepted_dimensions: tuple[tuple[int, int], ...] = ((EXPECTED_WIDTH, EXPECTED_HEIGHT),),
                 on_frame: Callable[[CameraFrame], None] | None = None,
                 require_wake_session: bool = False,
                 jpeg_rotation_deg: int = 0) -> None:
        self.device_link = device_link
        self.voice = voice
        self.runtime = runtime
        self._http_connection_factory = http_connection_factory
        self._interval_sec = max(0.25, min(float(interval_sec), 5.0))
        self._timeout_sec = max(0.05, min(float(timeout_sec), 2.0))
        self._standby_status_interval = STANDBY_STATUS_INTERVAL_SEC
        self._accepted_dimensions = tuple((int(w), int(h)) for w, h in accepted_dimensions
                                          if int(w) > 0 and int(h) > 0)
        if not self._accepted_dimensions:
            raise ValueError("accepted_dimensions must contain at least one positive size")
        if isinstance(jpeg_rotation_deg, bool) or jpeg_rotation_deg not in (0, 180):
            raise ValueError("jpeg_rotation_deg must be 0 or 180")
        self._jpeg_rotation_deg = int(jpeg_rotation_deg)
        self._pillow_image = None
        if self._jpeg_rotation_deg == 180:
            try:
                from PIL import Image
                if not hasattr(Image, "Transpose") or not hasattr(Image.Transpose, "ROTATE_180"):
                    raise ImportError("Pillow lacks JPEG transpose support")
                self._pillow_image = Image
            except ImportError as exc:
                raise RuntimeError("jpeg_rotation_dependency_missing") from exc
        self._on_frame = on_frame
        self._require_wake_session = bool(require_wake_session)
        self._lock = threading.RLock()
        # Serialize remote start/stop control requests without holding the
        # state lock across network I/O.
        self._control_lock = threading.RLock()
        self._wake = threading.Event()
        self._closed = False
        self._desired = False
        self._activation_generation = 0
        self._rtc_only = False
        self._error_latched = False
        self._stop_origin: str | None = None
        self._phase = "stopped"
        self._reason: str | None = None
        self._error: str | None = None
        self._diagnostic: str | None = None
        self._device_error_code: str | None = None
        self._camera_init_stage: str | None = None
        self._camera_heap_snapshot: dict[str, int | None] = {key: None for key in _CAMERA_HEAP_FIELDS}
        self._rtc_diagnostic: dict[str, Any] | None = None
        self._camera_lifecycle: dict[str, bool | None] = {
            key: None for key in _CAMERA_LIFECYCLE_BOOL_FIELDS
        }
        self._diagnostic_identity: tuple[Any, ...] | None = None
        self._diagnostic_sampled_at: float | None = None
        self._frame: CameraFrame | None = None
        self._identity: tuple[Any, ...] | None = None
        self._last_remote_state = "stopped"
        self._remote_active = False
        self._remote_may_be_active = False
        self._remote_stopping = False
        self._pause_stop_sent = False
        self._last_sequence: int | None = None
        self._network_retry_count = 0
        self._worker = threading.Thread(target=self._run, name="device-camera", daemon=True)
        self._worker.start()

    @staticmethod
    def _connection_identity(connection: dict[str, Any]) -> tuple[Any, ...] | None:
        ip, token = connection.get("ip"), connection.get("token")
        boot_id = connection.get("boot_id")
        generation = connection.get("connection_generation")
        try:
            address = ipaddress.IPv4Address(ip)
        except (ipaddress.AddressValueError, TypeError):
            return None
        if (not address.is_private or address.is_loopback or address.is_multicast or
                address.is_unspecified or not isinstance(token, str) or not token or
                not isinstance(boot_id, str) or not boot_id or
                isinstance(generation, bool) or not isinstance(generation, int) or generation < 0):
            return None
        # Keep only a one-way fingerprint in the frame slot; raw credentials
        # stay local to a single HTTP transaction and are never returned/logged.
        token_fingerprint = hashlib.sha256(token.encode("utf-8")).digest()
        return str(address), boot_id, generation, token_fingerprint

    def _link_snapshot(self) -> dict[str, Any]:
        try:
            result = self.device_link.camera_snapshot()
            return result if isinstance(result, dict) else {"allowed": False, "reason": "disconnected"}
        except Exception:
            return {"allowed": False, "reason": "disconnected"}

    def _effective_interval(self):
        return max(self._interval_sec, .5)

    def _gate(self, snapshot: dict[str, Any] | None = None) -> tuple[bool, str | None, dict[str, Any] | None,
                                                                       tuple[Any, ...] | None]:
        snapshot = snapshot if snapshot is not None else self._link_snapshot()
        reason = snapshot.get("reason")
        connection = snapshot.get("connection")
        if not isinstance(connection, dict):
            return False, reason if reason in _SAFE_REASONS else "disconnected", None, None
        identity = self._connection_identity(connection)
        if identity is None:
            return False, "disconnected", None, None
        if not snapshot.get("allowed"):
            return False, reason if reason in _SAFE_REASONS else "disconnected", connection, identity
        # 独立模式下摄像头归设备自己：它每轮对话都要抓一帧传给云端。
        # PC 再插进来会把 owner 抢走，实测两边都抓不到（设备报 VISION_BUSY）。
        if _device_run_mode(self.device_link) == "standalone":
            return False, "standalone", connection, identity
        if self.runtime is not None:
            try:
                if bool(getattr(self.runtime, "manual_mode", False)):
                    return False, "manual", connection, identity
            except Exception:
                return False, "manual", connection, identity
        if self.voice is not None:
            try:
                voice = self.voice.status()
                voice = voice.get("voice") if isinstance(voice, dict) else None
                session = voice.get("session") if isinstance(voice, dict) else None
                if not isinstance(voice, dict):
                    return False, "voice", connection, identity
                if self._require_wake_session and (not isinstance(session, dict) or
                                                   session.get("active") is not True):
                    return False, "wake_required", connection, identity
                phase = voice.get("phase")
                if not voice_allows_camera(voice, self._require_wake_session and supports_concurrent(self.device_link)):
                    return False, "voice", connection, identity
                if not self._require_wake_session and (
                        voice.get("busy") or voice.get("worker_active") or
                        (isinstance(session, dict) and session.get("active"))):
                    return False, "voice", connection, identity
            except Exception:
                return False, "voice", connection, identity
        return True, None, connection, identity

    def start(self, *, rtc_only: bool = False) -> tuple[int, dict[str, Any]]:
        """Request preview asynchronously; repeated tabs share the same worker."""
        allowed, reason, _connection, identity = self._gate()
        if not allowed:
            return 409, {"ok": False, "state": "paused" if reason in ("manual", "maintenance", "provisioning", "voice", "standalone") else "stopped",
                         "reason": reason}
        with self._lock:
            if self._closed:
                return 503, {"ok": False, "state": "stopped", "reason": "camera_error"}
            if self._desired:
                if self._rtc_only != bool(rtc_only):
                    return 409, {"ok": False, "state": self._phase,
                                 "reason": "transport_already_active"}
                return 200, self._public_status_locked()
            self._desired = True
            self._activation_generation += 1
            self._rtc_only = bool(rtc_only)
            self._error_latched = False
            self._network_retry_count = 0
            self._stop_origin = None
            self._identity = identity
            self._phase = "starting"
            self._reason = None
            self._error = None
            self._diagnostic = None
            self._device_error_code = None
            self._camera_init_stage = "idle"
            self._camera_heap_snapshot = {key: None for key in _CAMERA_HEAP_FIELDS}
            self._remote_active = False
            self._remote_may_be_active = False
            self._remote_stopping = False
            self._pause_stop_sent = False
            self._clear_frame_locked()
            self._wake.set()
            return 200, self._public_status_locked()

    def stop(self) -> tuple[int, dict[str, Any]]:
        """Stop is local/nonblocking; the worker releases the ESP camera."""
        with self._lock:
            _log.warning("camera transition: explicit_stop_requested")
            if (not self._desired and self._phase == "stopped" and
                    not self._remote_may_be_active and not self._error_latched):
                return 200, self._public_status_locked()
            self._desired = False
            self._activation_generation += 1
            self._rtc_only = False
            self._error_latched = False
            self._network_retry_count = 0
            self._stop_origin = "explicit_stop"
            self._phase = ("stopping" if self._remote_may_be_active or self._remote_active or
                           self._remote_stopping or self._phase == "starting" else "stopped")
            self._reason = None
            self._error = None
            self._diagnostic = None
            self._device_error_code = None
            self._camera_init_stage = "idle"
            self._camera_heap_snapshot = {key: None for key in _CAMERA_HEAP_FIELDS}
            self._clear_frame_locked()
            self._wake.set()
            return 200, self._public_status_locked()

    def status(self) -> dict[str, Any]:
        with self._lock:
            read_generation = self._activation_generation
        snapshot = self._link_snapshot()
        allowed, reason, _connection, identity = self._gate(snapshot)
        with self._lock:
            if self._activation_generation != read_generation:
                status = self._public_status_locked()
                status["supported"] = None
                status["reason"] = "connection_changed"
                if self._require_wake_session:
                    status["activation_policy"] = "wake_session_only"
                return status
            if self._diagnostic_identity is not None and self._diagnostic_identity != identity:
                self._clear_remote_diagnostics_locked()
            if self._identity is not None and identity is None:
                self._invalidate_session_locked("disconnected")
            elif self._identity is not None and identity != self._identity:
                self._invalidate_session_locked("connection_changed")
            elif self._desired and not allowed and reason in (
                    "manual", "maintenance", "provisioning", "voice", "wake_required"):
                self._pause_locked(reason)
            self._expire_frame_locked()
            status = self._public_status_locked()
            status["supported"] = bool(snapshot.get("supported"))
            if self._require_wake_session:
                status["activation_policy"] = "wake_session_only"
                if reason == "wake_required" and not self._desired:
                    status["reason"] = "wake_required"
            return status

    def frame_snapshot(self) -> tuple[int, CameraFrame | None, dict[str, Any]]:
        """Return a same-session fresh frame, or a safe JSON error description."""
        with self._lock:
            read_generation = self._activation_generation
        allowed, reason, _connection, identity = self._gate()
        wake_epoch = self._current_wake_epoch() if self._require_wake_session else None
        with self._lock:
            if self._activation_generation != read_generation:
                return 409, None, {"ok": False, "state": self._phase,
                                   "reason": "session_moved"}
            if self._identity is not None and identity is None:
                self._invalidate_session_locked("disconnected")
            elif self._identity is not None and identity != self._identity:
                self._invalidate_session_locked("connection_changed")
            if self._desired and not allowed and reason in (
                    "manual", "maintenance", "provisioning", "voice", "wake_required"):
                self._pause_locked(reason)
            self._expire_frame_locked()
            if self._phase in ("stopped", "stopping", "paused", "error"):
                return 409, None, {"ok": False, "state": self._phase, "reason": self._reason or self._error or "stopped"}
            if self._frame is None:
                return 503, None, {"ok": False, "state": self._phase, "reason": "frame_not_ready"}
            if (self._require_wake_session and
                    (not isinstance(wake_epoch, int) or isinstance(wake_epoch, bool) or
                     self._frame.wake_epoch != wake_epoch)):
                return 409, None, {"ok": False, "state": self._phase,
                                   "reason": "stale_wake"}
            return 200, self._frame, {"ok": True}

    def close(self, timeout: float = 4.5) -> None:
        with self._lock:
            if self._closed:
                return
            _log.warning("camera transition: process_close")
            self._closed = True
            self._desired = False
            self._activation_generation += 1
            self._stop_origin = "process_close"
            self._clear_frame_locked()
            self._phase = "stopping" if self._remote_active or self._remote_stopping else "stopped"
            self._wake.set()
        if self._worker.is_alive():
            self._worker.join(timeout=max(0.1, min(float(timeout), 5.0)))

    def _run(self) -> None:
        while True:
            with self._lock:
                desired = self._desired
                stopping = self._remote_stopping or self._remote_may_be_active
            idle_status = self._require_wake_session and not desired and not stopping
            timeout = (0.0 if desired else self._interval_sec if stopping else
                       self._standby_status_interval if idle_status else None)
            self._wake.wait(timeout=timeout)
            self._wake.clear()
            with self._lock:
                closed = self._closed
                desired = self._desired
            if closed:
                self._shutdown_remote_stop()
                return
            if not desired:
                self._stop_remote_if_needed()
                if self._require_wake_session:
                    self._refresh_standby_status()
                continue
            cycle_started = time.monotonic()
            self._cycle()
            remaining = self._effective_interval() - (time.monotonic() - cycle_started)
            if remaining > 0:
                self._wake.wait(remaining)
                self._wake.clear()

    def _cycle(self) -> None:
        with self._lock:
            activation_generation = self._activation_generation
            if not self._desired or self._closed:
                return
        allowed, reason, connection, identity = self._gate()
        with self._lock:
            if (activation_generation != self._activation_generation or
                    not self._desired or self._closed):
                return
            if identity is None:
                self._invalidate_session_locked(reason or "disconnected")
                return
            if self._identity is not None and identity != self._identity:
                old_identity = self._identity
                self._invalidate_session_locked("connection_changed")
            else:
                old_identity = None
            current_identity = self._identity
        if old_identity is not None:
            self._stop_with_connection(connection if identity == old_identity else None,
                                       origin="session_invalidated",
                                       expected_generation=activation_generation)
            return
        if not allowed:
            self._pause(reason or "disconnected", connection, identity,
                        expected_generation=activation_generation)
            return
        if connection is None or identity is None:
            self._invalidate_session("disconnected")
            return

        remote: dict[str, Any] | None = None
        request_stage = "status"
        try:
            if self._remote_stopping:
                remote = self._get_remote_status(connection)
                if not self._activation_current(activation_generation):
                    return
                if remote["state"] == "stopping":
                    self._set_remote_state("stopping", active=False, stopping=True,
                                           expected_generation=activation_generation)
                    return
                self._set_remote_state(remote["state"], active=remote["state"] == "running",
                                       stopping=False, expected_generation=activation_generation)
            if not self._remote_active:
                request_stage = "start"
                with self._control_lock:
                    with self._lock:
                        if (activation_generation != self._activation_generation or
                                not self._desired or self._closed):
                            return
                        # A timed-out POST may already have reached the ESP.
                        self._remote_may_be_active = True
                    status, payload = self._request_json(connection, "POST", CAMERA_START_PATH)
                if not self._activation_current(activation_generation):
                    return
                if status != 200 or payload.get("ok") is not True or payload.get("state") not in ("starting", "running", "paused"):
                    raise CameraProtocolError("camera_start_rejected")
                self._set_remote_state(payload["state"], active=True, stopping=False,
                                       expected_generation=activation_generation)
                request_stage = "status"
                with self._lock:
                    if not self._desired or self._closed:
                        return

            remote = self._get_remote_status(connection)
            if not self._activation_current(activation_generation):
                return
            with self._lock:
                if not self._desired or self._closed:
                    return
            self._validate_status(remote)
            if remote["state"] == "error":
                self._fail("device_error", identity=identity,
                           diagnostic="device_reported_error",
                           device_error_code=_safe_esp_error(remote.get("last_error")),
                           expected_generation=activation_generation)
                return
            if remote["state"] in ("stopped", "stopping"):
                self._set_remote_state(remote["state"], active=False,
                                       stopping=remote["state"] == "stopping",
                                       expected_generation=activation_generation)
                return
            if remote["state"] == "paused":
                self._set_phase("paused", reason="device_paused", clear_frame=True,
                                expected_generation=activation_generation)
                return
            if self._rtc_only:
                if remote["state"] == "starting":
                    self._set_remote_state(remote["state"], active=True, stopping=False,
                                           expected_generation=activation_generation)
                    self._set_phase("starting", clear_frame=True,
                                    expected_generation=activation_generation)
                    return
                self._set_remote_state(remote["state"], active=True, stopping=False,
                                       expected_generation=activation_generation)
                with self._lock:
                    if (activation_generation == self._activation_generation and
                            self._desired and not self._closed and self._identity == identity):
                        self._phase = "running"
                        self._reason = None
                        self._error = None
                        self._diagnostic = None
                        self._last_remote_state = "running"
                        self._remote_active = True
                        self._remote_stopping = False
                return
            if remote["state"] == "starting" or not remote["frame_ready"]:
                self._set_remote_state(remote["state"], active=True, stopping=False,
                                       expected_generation=activation_generation)
                self._set_phase("starting", clear_frame=True,
                                expected_generation=activation_generation)
                return
            request_stage = "frame"
            wake_epoch = self._current_wake_epoch() if self._require_wake_session else None
            if (self._require_wake_session and
                    (not isinstance(wake_epoch, int) or isinstance(wake_epoch, bool))):
                return
            status, jpeg, headers = self._request_frame(connection)
            if not self._activation_current(activation_generation):
                return
            raw_received_at = time.monotonic()
            if status != 200 or jpeg is None:
                self._set_phase("starting", reason="frame_not_ready", clear_frame=True,
                                expected_generation=activation_generation)
                return
            self._validate_frame(remote, jpeg, headers, self._accepted_dimensions)
            jpeg = self._normalize_jpeg(jpeg, headers["width"], headers["height"])
            if (headers["frame_age_ms"] + max(0.0, time.monotonic() - raw_received_at) * 1000 >
                    MAX_FRAME_AGE_MS):
                raise CameraProtocolError("frame_stale")
            allowed_after, reason_after, _conn_after, identity_after = self._gate()
            if not self._activation_current(activation_generation):
                return
            if self._require_wake_session and self._current_wake_epoch() != wake_epoch:
                return
            if not allowed_after or identity_after != identity:
                with self._lock:
                    if (activation_generation != self._activation_generation or
                            not self._desired or self._closed):
                        return
                    if identity_after is None or identity_after != identity:
                        self._invalidate_session_locked("connection_changed" if identity_after else "disconnected")
                    else:
                        self._pause_locked(reason_after or "voice")
                return
            frame = CameraFrame(jpeg=jpeg, width=headers["width"], height=headers["height"],
                                sequence=headers["sequence"], frame_age_ms=headers["frame_age_ms"],
                                fetched_at=raw_received_at, connection_identity=identity,
                                wake_epoch=wake_epoch)
            with self._lock:
                if (activation_generation != self._activation_generation or
                        not self._desired or self._closed or self._identity != identity):
                    return
                self._frame = frame
                self._last_sequence = frame.sequence
                self._network_retry_count = 0
                self._phase = "running"
                self._reason = None
                self._error = None
                self._diagnostic = None
                self._last_remote_state = "running"
                self._remote_active = True
                self._remote_stopping = False
            if self._on_frame is not None:
                try:
                    self._on_frame(frame)
                except Exception:
                    _log.warning("camera frame callback failed")
        except Exception as exc:
            if not self._activation_current(activation_generation):
                return
            # Error text and remote response payloads can contain credentials.
            is_protocol_error = isinstance(exc, CameraProtocolError)
            retry_code = _recoverable_get_error_code(exc, request_stage)
            if retry_code is not None and self._retry_transient_get(
                    identity, request_stage, retry_code,
                    expected_generation=activation_generation):
                return
            self._fail("device_error" if is_protocol_error else "camera_error",
                       identity=identity,
                       diagnostic=(retry_code or (exc.code if is_protocol_error else "transport_error")),
                       device_error_code=(remote.get("last_error") if remote else None),
                       expected_generation=activation_generation)

    def _activation_current(self, generation: int) -> bool:
        with self._lock:
            return (generation == self._activation_generation and
                    self._desired and not self._closed)

    def _current_wake_epoch(self) -> int | None:
        voice = self.voice
        if voice is None:
            return None
        try:
            result = voice.status()
            state = result.get("voice") if isinstance(result, dict) else None
            session = state.get("session") if isinstance(state, dict) else None
            if not isinstance(session, dict) or session.get("active") is not True:
                return None
            epoch = session.get("epoch")
            return epoch if isinstance(epoch, int) and not isinstance(epoch, bool) else None
        except Exception:
            return None

    def accept_rtc_frame(self, frame: CameraFrame) -> bool:
        """Accept one already-validated WebRTC JPEG for the current camera session."""
        if not isinstance(frame, CameraFrame):
            return False
        allowed, reason, _connection, identity = self._gate()
        if not allowed or identity is None or identity != frame.connection_identity:
            return False
        if ((frame.width, frame.height) not in self._accepted_dimensions or
                not frame.jpeg or len(frame.jpeg) > MAX_FRAME_BYTES or
                frame.frame_age_ms + max(0.0, time.monotonic() - frame.fetched_at) * 1000 > MAX_FRAME_AGE_MS):
            return False
        try:
            normalized_jpeg = self._normalize_jpeg(frame.jpeg, frame.width, frame.height)
        except CameraProtocolError:
            return False
        if frame.frame_age_ms + max(0.0, time.monotonic() - frame.fetched_at) * 1000 > MAX_FRAME_AGE_MS:
            return False
        allowed_after, _reason_after, _connection_after, identity_after = self._gate()
        if not allowed_after or identity_after != identity:
            return False
        if normalized_jpeg is not frame.jpeg:
            frame = replace(frame, jpeg=normalized_jpeg)
        with self._lock:
            if (not self._desired or not self._rtc_only or self._closed or
                    self._identity != identity):
                return False
            if self._last_sequence is not None:
                delta = (frame.sequence - self._last_sequence) & 0xFFFFFFFF
                if delta == 0 or delta >= 0x80000000:
                    return False
            self._frame = frame
            self._last_sequence = frame.sequence
            self._phase = "running"
            self._reason = None
            self._error = None
            self._diagnostic = None
            self._last_remote_state = "running"
        if self._on_frame is not None:
            try:
                self._on_frame(frame)
            except Exception:
                _log.warning("camera frame callback failed")
        return True

    def _normalize_jpeg(self, jpeg: bytes, width: int, height: int) -> bytes:
        if self._jpeg_rotation_deg == 0:
            return jpeg
        image_module = self._pillow_image
        if image_module is None:
            raise CameraProtocolError("jpeg_rotation_failed")
        try:
            from io import BytesIO
            with image_module.open(BytesIO(jpeg), formats=("JPEG",)) as source:
                if source.size != (width, height):
                    raise CameraProtocolError("jpeg_dimensions_mismatch")
                source.load()
                rotated = source.transpose(image_module.Transpose.ROTATE_180).convert("RGB")
                for quality in (90, 85, 80, 75, 70, 65, 60):
                    output = BytesIO()
                    rotated.save(output, format="JPEG", quality=quality, optimize=False,
                                 subsampling=0)
                    normalized = output.getvalue()
                    if len(normalized) <= MAX_FRAME_BYTES:
                        if (not normalized.startswith(b"\xff\xd8") or
                                not normalized.endswith(b"\xff\xd9") or
                                _jpeg_dimensions(normalized) != (width, height)):
                            raise CameraProtocolError("jpeg_rotation_failed")
                        return normalized
        except CameraProtocolError:
            raise
        except Exception:
            raise CameraProtocolError("jpeg_rotation_failed") from None
        raise CameraProtocolError("jpeg_rotation_output_too_large")

    def _retry_transient_get(self, identity: tuple[Any, ...] | None,
                             stage: str, diagnostic: str, *,
                             expected_generation: int | None = None) -> bool:
        """Retry only an explicitly transient GET failure on the same session."""
        allowed, reason, connection, current_identity = self._gate()
        if identity is None or current_identity != identity:
            with self._lock:
                if (expected_generation is not None and
                        self._activation_generation != expected_generation):
                    return True
                if self._desired and not self._closed:
                    self._invalidate_session_locked(
                        "connection_changed" if current_identity is not None else "disconnected")
            _log.warning("camera retry_cancelled stage=%s class=%s count=session_changed",
                         stage, diagnostic)
            return True
        if not allowed:
            self._pause(reason or "voice", connection, current_identity,
                        expected_generation=expected_generation)
            return True
        with self._lock:
            if (expected_generation is not None and
                    self._activation_generation != expected_generation):
                return True
            if not self._desired or self._closed or self._identity != identity:
                return True
            self._network_retry_count += 1
            count = self._network_retry_count
            self._clear_frame_locked()
            if count <= MAX_TRANSIENT_GET_RETRIES:
                self._phase = "starting"
                self._reason = "network_retry"
                self._error = None
                self._diagnostic = diagnostic
                self._device_error_code = None
                _log.warning("camera retry stage=%s class=%s count=%d/%d",
                             stage, diagnostic, count, MAX_TRANSIENT_GET_RETRIES)
                return True
        _log.warning("camera retry_exhausted stage=%s class=%s count=%d/%d",
                     stage, diagnostic, count, MAX_TRANSIENT_GET_RETRIES)
        return False

    def _pause(self, reason: str, connection: dict[str, Any] | None,
               identity: tuple[Any, ...] | None, *,
               expected_generation: int | None = None) -> None:
        with self._lock:
            if (expected_generation is not None and
                    self._activation_generation != expected_generation):
                return
            if self._identity is not None and identity != self._identity:
                self._invalidate_session_locked("connection_changed" if identity else "disconnected")
                return
            self._pause_locked(reason)
            # Concurrent firmware pauses capture itself while playback owns I/O.
            # Do not synchronously park the camera on the same HTTP server that
            # is receiving PCM chunks. Keep remote ownership for automatic resume.
            if reason == "voice" and supports_concurrent(self.device_link):
                return
            should_stop = (not self._pause_stop_sent and not self._remote_stopping and
                           (self._remote_active or self._remote_may_be_active))
            self._pause_stop_sent = True
        if should_stop and connection is not None:
            self._stop_with_connection(connection, preserve_pause=True, origin="pause_gate",
                                       expected_generation=expected_generation)
        elif self._remote_stopping:
            try:
                if connection is not None:
                    remote = self._get_remote_status(connection)
                    if remote.get("state") != "stopping":
                        self._set_remote_state(remote.get("state", "stopped"),
                                               active=False, stopping=False,
                                               expected_generation=expected_generation)
            except Exception:
                pass

    def _stop_remote_if_needed(self) -> None:
        with self._lock:
            expected_generation = self._activation_generation
            remote_stopping = self._remote_stopping
            if not (self._remote_active or self._remote_may_be_active or remote_stopping):
                if not self._error_latched and self._phase != "error":
                    self._phase = "stopped"
                    if self._stop_origin != "session_invalidated":
                        self._reason = None
                return
        snapshot = self._link_snapshot()
        connection = snapshot.get("connection") if isinstance(snapshot, dict) else None
        if not isinstance(connection, dict):
            with self._lock:
                if self._activation_generation != expected_generation:
                    return
                self._remote_active = False
                self._remote_may_be_active = False
                self._remote_stopping = False
                if not self._closed and not self._error_latched and self._phase != "error":
                    self._phase = "stopped"
                    self._reason = None
            return
        if remote_stopping:
            try:
                remote = self._get_remote_status(connection)
                if remote["state"] != "stopping":
                    with self._lock:
                        if self._activation_generation != expected_generation:
                            return
                        self._remote_active = remote["state"] == "running"
                        self._remote_may_be_active = remote["state"] not in (
                            "stopped", "warm_standby", "paused")
                        self._remote_stopping = False
                        origin = self._stop_origin or "worker_cleanup"
                        _log.warning("camera transition: remote_cleanup_complete origin=%s state=%s",
                                     origin, remote["state"])
                        if not self._closed and not self._error_latched and self._phase != "error":
                            self._phase = "stopped"
                            self._reason = None
            except Exception:
                # The local stop remains final even if firmware status cannot
                # be read; never repeat a stop request in a tight loop.
                with self._lock:
                    if self._activation_generation != expected_generation:
                        return
                    self._remote_active = False
                    self._remote_stopping = False
                    _log.warning("camera transition: remote_cleanup_poll_failed")
                    if not self._closed and not self._error_latched:
                        self._phase = "error"
                        self._reason = "camera_error"
            return
        if isinstance(connection, dict):
            with self._lock:
                if self._activation_generation != expected_generation:
                    return
                origin = self._stop_origin or "worker_cleanup"
            self._stop_with_connection(connection, origin=origin,
                                       expected_generation=expected_generation)

    def _shutdown_remote_stop(self) -> None:
        with self._lock:
            active = self._remote_active or self._remote_may_be_active or self._remote_stopping
        if active:
            self._stop_remote_if_needed()

    def _stop_with_connection(self, connection: dict[str, Any] | None,
                              *, preserve_pause: bool = False,
                              preserve_error: bool = False,
                              origin: str = "worker_cleanup",
                              expected_generation: int | None = None) -> None:
        with self._control_lock:
            with self._lock:
                if (expected_generation is not None and
                        self._activation_generation != expected_generation):
                    return
            self._stop_with_connection_controlled(
                connection, preserve_pause=preserve_pause,
                preserve_error=preserve_error, origin=origin,
                expected_generation=expected_generation)

    def _stop_with_connection_controlled(self, connection: dict[str, Any] | None,
                                         *, preserve_pause: bool,
                                         preserve_error: bool, origin: str,
                                         expected_generation: int | None) -> None:
        if connection is None:
            with self._lock:
                if (expected_generation is not None and
                        self._activation_generation != expected_generation):
                    return
                self._remote_active = False
                self._remote_may_be_active = False
                self._remote_stopping = False
            return
        try:
            status, payload = self._request_json(connection, "POST", CAMERA_STOP_PATH)
            if status != 200 or payload.get("ok") is not True or payload.get("state") not in (
                    "stopped", "stopping", "warm_standby"):
                raise CameraProtocolError("camera_stop_rejected")
            stopping = payload["state"] == "stopping"
            _log.warning("camera transition: remote_stop origin=%s state=%s", origin,
                         payload["state"])
            with self._lock:
                if (expected_generation is not None and
                        self._activation_generation != expected_generation):
                    return
                self._set_remote_state(payload["state"], active=False, stopping=stopping,
                                       expected_generation=expected_generation)
                if (not preserve_pause and not preserve_error and not self._error_latched and
                        not self._closed):
                    self._phase = "stopping" if stopping else "stopped"
                    self._reason = None
        except Exception:
            with self._lock:
                if (expected_generation is not None and
                        self._activation_generation != expected_generation):
                    return
                _log.warning("camera transition: remote_stop_failed origin=%s", origin)
                self._remote_active = False
                self._remote_may_be_active = True
                self._remote_stopping = True
                if preserve_pause and not self._closed:
                    self._desired = False
                    self._phase = "error"
                    self._reason = "camera_error"
                    self._error = "camera_error"
                elif (not preserve_pause and not preserve_error and not self._error_latched and
                      not self._closed):
                    self._phase = "error"
                    self._reason = "camera_error"
                    self._error = "camera_error"

    def _request_json(self, connection: dict[str, Any], method: str, path: str) -> tuple[int, dict[str, Any]]:
        deadline = time.monotonic() + self._timeout_sec
        response, conn = self._open_request(connection, method, path, deadline)
        try:
            status = int(response.status)
            raw = _read_bounded_response(response, conn, MAX_STATUS_BYTES, deadline)
            if not raw:
                raise CameraProtocolError("status_empty")
            try:
                payload = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                raise CameraProtocolError("status_invalid") from None
            if not isinstance(payload, dict):
                raise CameraProtocolError("status_invalid")
            return status, payload
        finally:
            conn.close()

    def _get_remote_status(self, connection: dict[str, Any]) -> dict[str, Any]:
        status, payload = self._request_json(connection, "GET", CAMERA_STATUS_PATH)
        if status != 200 or payload.get("ok") is not True:
            raise CameraProtocolError("status_rejected")
        self._validate_status(payload)
        self._record_remote_diagnostics(payload, self._connection_identity(connection))
        return payload

    def _refresh_standby_status(self) -> None:
        """Poll only the authenticated status endpoint while idle in wake-only mode."""
        if self.voice is not None:
            try:
                if (self.voice.status().get("voice") or {}).get("phase") == "playing":
                    return
            except Exception:
                return
        snapshot = self._link_snapshot()
        connection = snapshot.get("connection") if isinstance(snapshot, dict) else None
        if not isinstance(connection, dict) or snapshot.get("allowed") is not True:
            return
        identity = self._connection_identity(connection)
        if identity is None:
            return
        try:
            remote = self._get_remote_status(connection)
        except Exception:
            return
        current = self._link_snapshot()
        current_connection = current.get("connection") if isinstance(current, dict) else None
        if (current.get("allowed") is not True or not isinstance(current_connection, dict) or
                self._connection_identity(current_connection) != identity):
            return
        with self._lock:
            if self._closed or self._desired or self._diagnostic_identity != identity:
                return
            self._last_remote_state = remote["state"]

    def wait_for_rtc_lease(self, timeout_sec: float = 2.0) -> bool:
        deadline = time.monotonic() + max(0.0, min(float(timeout_sec), 2.0))
        while time.monotonic() <= deadline:
            allowed, _reason, connection, identity = self._gate()
            if not allowed or connection is None or identity is None:
                return False
            try:
                remote = self._get_remote_status(connection)
                rtc = remote.get("rtc")
                if isinstance(rtc, dict) and rtc.get("conversation_lease_active") is True:
                    return True
            except Exception:
                pass
            time.sleep(0.05)
        return False

    def _record_remote_diagnostics(self, remote: dict[str, Any],
                                   identity: tuple[Any, ...] | None = None) -> None:
        stage = remote.get("camera_init_stage")
        safe_stage = stage if isinstance(stage, str) and stage in _CAMERA_INIT_STAGES else None
        heap: dict[str, int | None] = {}
        for key in _CAMERA_HEAP_FIELDS:
            value = remote.get(key)
            heap[key] = (value if isinstance(value, int) and not isinstance(value, bool) and
                         0 <= value <= 0xFFFFFFFF else None)
        raw_rtc = remote.get("rtc")
        rtc: dict[str, Any] | None = None
        if isinstance(raw_rtc, dict):
            stage = raw_rtc.get("stage")
            if isinstance(stage, str) and stage in _RTC_DIAG_STAGES:
                rtc = {"stage": stage}
                for key in _RTC_DIAG_BOOL_FIELDS:
                    value = raw_rtc.get(key)
                    if isinstance(value, bool):
                        rtc[key] = value
                for key in _RTC_DIAG_COUNT_FIELDS:
                    value = raw_rtc.get(key)
                    if isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= 0xFFFFFFFF:
                        rtc[key] = value
                rc = raw_rtc.get("last_rc")
                if isinstance(rc, int) and not isinstance(rc, bool) and -(1 << 31) <= rc < (1 << 31):
                    rtc["last_rc"] = rc
                state = raw_rtc.get("last_state")
                if isinstance(state, int) and not isinstance(state, bool) and -1 <= state <= 32767:
                    rtc["last_state"] = state
        lifecycle = {
            key: remote.get(key) if isinstance(remote.get(key), bool) else None
            for key in _CAMERA_LIFECYCLE_BOOL_FIELDS
        }
        with self._lock:
            if self._error_latched:
                return
            self._camera_init_stage = safe_stage
            self._camera_heap_snapshot = heap
            self._rtc_diagnostic = rtc
            self._camera_lifecycle = lifecycle
            self._diagnostic_identity = identity
            self._diagnostic_sampled_at = time.monotonic()

    def _clear_remote_diagnostics_locked(self) -> None:
        self._camera_init_stage = None
        self._camera_heap_snapshot = {key: None for key in _CAMERA_HEAP_FIELDS}
        self._rtc_diagnostic = None
        self._camera_lifecycle = {key: None for key in _CAMERA_LIFECYCLE_BOOL_FIELDS}
        self._diagnostic_identity = None
        self._diagnostic_sampled_at = None

    def _request_frame(self, connection: dict[str, Any]) -> tuple[int, bytes | None, dict[str, Any]]:
        deadline = time.monotonic() + self._timeout_sec
        response, conn = self._open_request(connection, "GET", CAMERA_FRAME_PATH, deadline)
        try:
            status = int(response.status)
            if status != 200:
                # ESP error bodies are deliberately discarded, never surfaced/logged.
                _read_bounded_response(response, conn, MAX_STATUS_BYTES, deadline)
                return status, None, {}
            if (response.getheader("Content-Type") or "").split(";", 1)[0].strip().lower() != "image/jpeg":
                raise CameraProtocolError("frame_content_type_invalid")
            content_length = _integer_header(response, "Content-Length", 1, MAX_FRAME_BYTES)
            jpeg_length = _integer_header(response, "X-JPEG-Length", 1, MAX_FRAME_BYTES)
            width = _integer_header(response, "X-Image-Width", 1, 65535)
            height = _integer_header(response, "X-Image-Height", 1, 65535)
            sequence = _integer_header(response, "X-JPEG-Sequence", 0, 0xFFFFFFFF)
            frame_age_ms = _integer_header(response, "X-Frame-Age-Ms", 0, 0xFFFFFFFF)
            fnv = response.getheader("X-JPEG-FNV1A")
            if not isinstance(fnv, str) or re.fullmatch(r"[0-9a-f]{8}", fnv) is None:
                raise CameraProtocolError("frame_checksum_header_invalid")
            if content_length != jpeg_length:
                raise CameraProtocolError("frame_length_header_mismatch")
            raw = _read_bounded_response(response, conn, MAX_FRAME_BYTES, deadline)
            if len(raw) != content_length:
                raise CameraProtocolError("frame_length_invalid")
            return status, raw, {"content_length": content_length, "width": width,
                                 "height": height, "sequence": sequence,
                                 "frame_age_ms": frame_age_ms, "fnv1a": fnv}
        finally:
            conn.close()

    def _open_request(self, connection: dict[str, Any], method: str, path: str,
                      deadline: float) -> tuple[Any, Any]:
        identity = self._connection_identity(connection)
        if identity is None:
            raise CameraProtocolError("device_address_invalid")
        ip, token = connection["ip"], connection["token"]
        conn = self._http_connection_factory(ip, 80, timeout=_deadline_remaining(deadline))
        try:
            # Fixed literal paths: no query string, redirect, proxy, or browser URL.
            _set_connection_timeout(conn, deadline)
            conn.putrequest(method, path, skip_accept_encoding=True)
            conn.putheader("X-OTA-Token", token)
            conn.putheader("Connection", "close")
            if method == "POST":
                conn.putheader("Content-Length", "0")
            _set_connection_timeout(conn, deadline)
            conn.endheaders()
            _set_connection_timeout(conn, deadline)
            response = conn.getresponse()
            return response, conn
        except Exception:
            conn.close()
            raise

    @staticmethod
    def _validate_status(status: dict[str, Any]) -> None:
        state = status.get("state")
        if state not in _REMOTE_STATES:
            raise CameraProtocolError("status_state_invalid")
        if not isinstance(status.get("frame_ready"), bool):
            raise CameraProtocolError("status_frame_ready_invalid")
        for key in _CAMERA_LIFECYCLE_BOOL_FIELDS:
            if key in status and not isinstance(status[key], bool):
                raise CameraProtocolError("status_invalid")
        for key, high in (("sequence", 0xFFFFFFFF), ("width", 0xFFFF),
                          ("height", 0xFFFF), ("frame_bytes", MAX_FRAME_BYTES),
                          ("frame_age_ms", 0xFFFFFFFF), ("dropped_frames", 0xFFFFFFFF)):
            value = status.get(key)
            if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= high:
                raise CameraProtocolError("status_numeric_invalid")
        last_error = status.get("last_error", "")
        if not isinstance(last_error, str) or len(last_error) > 160:
            raise CameraProtocolError("status_error_invalid")

    @staticmethod
    def _validate_frame(remote: dict[str, Any], jpeg: bytes, headers: dict[str, Any],
                        accepted_dimensions: tuple[tuple[int, int], ...] = ((EXPECTED_WIDTH, EXPECTED_HEIGHT),)) -> None:
        if not jpeg.startswith(b"\xff\xd8") or not jpeg.endswith(b"\xff\xd9"):
            raise CameraProtocolError("jpeg_marker_invalid")
        if (headers["width"], headers["height"]) not in accepted_dimensions:
            raise CameraProtocolError("frame_dimensions_invalid")
        # A new 2 FPS frame may be published after /status and before /frame.
        # Accept forward progress with uint32 wraparound; the frame endpoint is
        # authoritative for the returned snapshot. For an unchanged sequence,
        # the size must match the status snapshot exactly.
        sequence_delta = (headers["sequence"] - remote["sequence"]) & 0xFFFFFFFF
        if (remote["width"] != headers["width"] or remote["height"] != headers["height"] or
                sequence_delta >= 0x80000000 or
                (sequence_delta == 0 and remote["frame_bytes"] != len(jpeg)) or
                not remote["frame_ready"]):
            raise CameraProtocolError("frame_status_mismatch")
        jpeg_dimensions = _jpeg_dimensions(jpeg)
        if jpeg_dimensions != (headers["width"], headers["height"]):
            raise CameraProtocolError("jpeg_dimensions_mismatch")
        if (headers["frame_age_ms"] > MAX_FRAME_AGE_MS or
                (sequence_delta == 0 and remote["frame_age_ms"] > MAX_FRAME_AGE_MS)):
            raise CameraProtocolError("frame_stale")
        if _fnv1a_hex(jpeg) != headers["fnv1a"]:
            raise CameraProtocolError("frame_checksum_mismatch")

    def _set_remote_state(self, state: str, *, active: bool, stopping: bool,
                          expected_generation: int | None = None) -> None:
        with self._lock:
            if (expected_generation is not None and
                    self._activation_generation != expected_generation):
                return
            self._last_remote_state = state if state in _REMOTE_STATES else "error"
            self._remote_active = bool(active)
            self._remote_may_be_active = bool(active or stopping)
            self._remote_stopping = bool(stopping)

    def _pause_locked(self, reason: str) -> None:
        safe_reason = reason if reason in _SAFE_REASONS else "voice"
        self._error_latched = False
        self._phase = "paused"
        self._reason = safe_reason
        self._error = None
        self._diagnostic = None
        self._device_error_code = None
        self._network_retry_count = 0
        self._clear_frame_locked()

    def _invalidate_session(self, reason: str) -> None:
        with self._lock:
            self._invalidate_session_locked(reason)

    def _invalidate_session_locked(self, reason: str) -> None:
        safe_reason = reason if reason in ("connection_changed", "disconnected") else "disconnected"
        _log.warning("camera transition: session_invalidated reason=%s", safe_reason)
        self._desired = False
        self._error_latched = False
        self._stop_origin = "session_invalidated"
        self._phase = "stopped"
        self._reason = safe_reason
        self._error = None
        self._diagnostic = None
        self._device_error_code = None
        self._identity = None
        self._remote_active = False
        self._remote_may_be_active = False
        self._remote_stopping = False
        self._pause_stop_sent = False
        self._network_retry_count = 0
        self._clear_frame_locked()

    def _fail(self, reason: str, *, identity: tuple[Any, ...] | None = None,
              diagnostic: str | None = None, device_error_code: str | None = None,
              expected_generation: int | None = None) -> None:
        with self._lock:
            if (expected_generation is not None and
                    self._activation_generation != expected_generation):
                return
            failure_generation = self._activation_generation
            _log.warning("camera transition: failure diagnostic=%s esp=%s",
                         diagnostic if diagnostic in _DIAGNOSTIC_CODES else "protocol_error",
                         _safe_esp_error(device_error_code))
            may_be_active = self._remote_may_be_active or self._remote_active
            failing_identity = self._identity
            self._desired = False
            self._stop_origin = "failure_cleanup"
            self._error_latched = True
            self._phase = "error"
            self._reason = reason if reason in _SAFE_REASONS else "camera_error"
            self._error = self._reason
            self._diagnostic = diagnostic if diagnostic in _DIAGNOSTIC_CODES else "protocol_error"
            self._device_error_code = _safe_esp_error(device_error_code)
            self._clear_frame_locked()
            self._remote_active = False
            self._remote_stopping = False
        if not may_be_active or identity is None or identity != failing_identity:
            return
        current = self._link_snapshot()
        connection = current.get("connection") if isinstance(current, dict) else None
        if (not isinstance(connection, dict) or
                self._connection_identity(connection) != identity):
            return
        # Best-effort cleanup is pinned to the failing boot/session. A newly
        # connected device is never used to stop a prior session's camera.
        self._stop_with_connection(connection, preserve_error=True, origin="failure_cleanup",
                                   expected_generation=failure_generation)

    def _set_phase(self, phase: str, *, reason: str | None = None,
                   clear_frame: bool = False,
                   expected_generation: int | None = None) -> None:
        with self._lock:
            if (expected_generation is not None and
                    self._activation_generation != expected_generation):
                return
            if not self._desired:
                return
            self._phase = phase
            self._reason = reason if reason in _SAFE_REASONS else None
            self._diagnostic = None
            self._device_error_code = None
            if clear_frame:
                self._clear_frame_locked()

    def _clear_frame_locked(self) -> None:
        self._frame = None
        self._last_sequence = None

    def _expire_frame_locked(self) -> None:
        if self._frame is not None:
            local_age = max(0.0, time.monotonic() - self._frame.fetched_at)
            if self._frame.frame_age_ms + local_age * 1000 > MAX_FRAME_AGE_MS:
                self._clear_frame_locked()

    def _public_status_locked(self) -> dict[str, Any]:
        frame = self._frame
        frame_age_ms = None
        if frame is not None:
            frame_age_ms = frame.frame_age_ms + int((time.monotonic() - frame.fetched_at) * 1000)
        diagnostics_age_ms = (None if self._diagnostic_sampled_at is None else
                              max(0, min(0xFFFFFFFF, int((time.monotonic() -
                                                         self._diagnostic_sampled_at) * 1000))))
        return {"ok": True, "phase": self._phase, "active": self._desired,
                "reason": self._reason, "error": self._error,
                "diagnostic": self._diagnostic,
                "device_error_code": self._device_error_code,
                "camera_init_stage": self._camera_init_stage,
                **self._camera_lifecycle,
                "diagnostics_age_ms": diagnostics_age_ms,
                **self._camera_heap_snapshot,
                "rtc_diagnostics": (dict(self._rtc_diagnostic)
                                    if self._rtc_diagnostic is not None else None),
                "stop_available": bool(self._desired or self._remote_may_be_active or
                                        self._phase == "stopping" or self._error_latched),
                "frame_ready": frame is not None,
                "sequence": frame.sequence if frame is not None else None,
                "width": frame.width if frame is not None else None,
                "height": frame.height if frame is not None else None,
                "frame_age_ms": frame_age_ms,
                "fps": round(1.0 / self._effective_interval(), 2),
                "audio_concurrent": supports_concurrent(self.device_link),
                "jpeg_rotation_deg": self._jpeg_rotation_deg,
                "network_retry_count": self._network_retry_count}


def _integer_header(response: Any, name: str, low: int, high: int) -> int:
    value = response.getheader(name)
    if not isinstance(value, str) or not value.isascii() or not value.isdigit():
        raise CameraProtocolError("frame_header_invalid")
    number = int(value)
    if not low <= number <= high:
        raise CameraProtocolError("frame_header_out_of_range")
    return number


def _safe_esp_error(value: Any) -> str:
    if isinstance(value, str) and _ESP_ERROR_RE.fullmatch(value):
        return value
    return "ESP_ERR_UNRECOGNIZED"


def _recoverable_get_error_code(exc: Exception, stage: str) -> str | None:
    """Return a fixed diagnostic only for retryable preview GET failures."""
    if stage not in ("status", "frame"):
        return None
    if isinstance(exc, CameraProtocolError):
        return {
            "request_deadline_exceeded": "network_deadline",
            "request_deadline_or_socket_error": "network_socket_error",
            "response_truncated": "network_response_truncated",
        }.get(exc.code)
    if isinstance(exc, http.client.HTTPException):
        return "network_http_exception"
    if isinstance(exc, TimeoutError):
        return "network_timeout"
    if isinstance(exc, OSError):
        return "network_os_error"
    return None


def _deadline_remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise CameraProtocolError("request_deadline_exceeded")
    return remaining


def _set_connection_timeout(connection: Any, deadline: float) -> None:
    remaining = _deadline_remaining(deadline)
    connection.timeout = remaining
    sock = getattr(connection, "sock", None)
    if sock is not None:
        sock.settimeout(remaining)


def _read_bounded_response(response: Any, connection: Any, max_bytes: int,
                           deadline: float) -> bytes:
    """Read a Content-Length body using an absolute deadline despite trickle data."""
    # ESP endpoints always send Content-Length. Reject close-delimited bodies so
    # EOF and partial reads cannot be confused with a valid empty body.
    expected = getattr(response, "length", None)
    if isinstance(expected, bool) or not isinstance(expected, int) or expected < 0:
        raise CameraProtocolError("response_length_missing")
    if expected > max_bytes:
        raise CameraProtocolError("response_too_large")
    chunks: list[bytes] = []
    received = 0
    try:
        while received < expected:
            remaining = _deadline_remaining(deadline)
            # HTTPResponse may close its socket as soon as a previous read
            # consumes Content-Length. Check before touching connection.sock.
            if response.isclosed():
                raise CameraProtocolError("response_truncated")
            _set_connection_timeout(connection, deadline)
            amount = min(4096, expected - received)
            reader = getattr(response, "read1", None)
            part = reader(amount) if callable(reader) else response.read(amount)
            if not part:
                raise CameraProtocolError("response_truncated")
            chunks.append(part)
            received += len(part)
            if received > max_bytes or received > expected:
                raise CameraProtocolError("response_too_large")
        if received != expected:
            raise CameraProtocolError("response_truncated")
        _deadline_remaining(deadline)
        return b"".join(chunks)
    except CameraProtocolError:
        raise
    except OSError:
        raise CameraProtocolError("request_deadline_or_socket_error") from None


def _fnv1a_hex(value: bytes) -> str:
    result = 0x811C9DC5
    for byte in value:
        result ^= byte
        result = (result * 0x01000193) & 0xFFFFFFFF
    return f"{result:08x}"


def _jpeg_dimensions(jpeg: bytes) -> tuple[int, int] | None:
    """Read the JPEG SOF dimensions without decoding or storing image data."""
    if not jpeg.startswith(b"\xff\xd8"):
        return None
    sof_markers = {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
                   0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}
    index = 2
    while index < len(jpeg):
        if jpeg[index] != 0xFF:
            return None
        while index < len(jpeg) and jpeg[index] == 0xFF:
            index += 1
        if index >= len(jpeg):
            return None
        marker = jpeg[index]
        index += 1
        if marker in (0xD8, 0xD9, 0x01) or 0xD0 <= marker <= 0xD7:
            if marker == 0xD9:
                break
            continue
        if index + 2 > len(jpeg):
            return None
        length = int.from_bytes(jpeg[index:index + 2], "big")
        if length < 2 or index + length > len(jpeg):
            return None
        if marker in sof_markers:
            if length < 7:
                return None
            height = int.from_bytes(jpeg[index + 3:index + 5], "big")
            width = int.from_bytes(jpeg[index + 5:index + 7], "big")
            return width, height
        if marker == 0xDA:  # Start of scan before a supported SOF is invalid here.
            return None
        index += length
    return None
