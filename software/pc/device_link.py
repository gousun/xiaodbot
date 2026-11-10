"""WebSocket device session and exclusive manual-control lease."""
from __future__ import annotations

import inspect
import json
import math
import queue
import re
import socket
import threading
import time
from eye_expressions import EYE_GROUPS
from voice_limits import MAX_SPEECH_TURN_SECONDS
import uuid
from collections import deque
from contextlib import contextmanager, nullcontext
from typing import Any

JOINTS = frozenset({"left_arm_lift", "left_arm_abduct", "right_arm_lift",
                    "right_arm_abduct", "head_yaw", "head_lift"})
AI_REVERSED_JOINTS = JOINTS
ACTION_BUSY_RETRY_WINDOW_SEC = 15.0
ACTION_VOICE_PLAYBACK_MAX_SEC = 120.0
# 与固件 cloud_prompt.h 的 CLOUD_PROMPT_PERSONA_MAX 保持一致。
# 改这里必须同时改那里，否则设备侧会静默截断，控制台却报告“已同步”。
DEVICE_PERSONA_MAX_BYTES = 3000
_U32_MAX = 0xFFFFFFFF
_WS_ERROR_KINDS = {
    "ConnectionClosedError": "connection_closed",
    "ConnectionClosedOK": "connection_closed_cleanly",
    "TimeoutError": "timeout",
    "OSError": "socket_error",
}
_WS_CLOSE_REASONS = {"keepalive_timeout", "abnormal_close", "close_frame", "transport_closed"}


def _accepts_keyword(method: Any, name: str) -> bool:
    """True when a bound callable can take ``name`` as a keyword argument."""
    try:
        parameters = inspect.signature(method).parameters
    except (TypeError, ValueError):
        return False
    if name in parameters:
        return True
    return any(parameter.kind is inspect.Parameter.VAR_KEYWORD
               for parameter in parameters.values())


def _coerce_bool_flag(value: Any) -> bool | None:
    """Firmware's optional cancel flag: only a real boolean is accepted."""
    return value if isinstance(value, bool) else None
_ESP_TRANSPORT_DIAG_FIELDS = (
    "wifi_drop_count", "wifi_reason", "ws_error_count", "ws_disconnect_count",
    "ws_closed_count", "ws_error_type", "ws_errno", "ws_close_code",
    "ws_send_fail_count", "ws_send_short_count", "max_send_text_us",
)
_ESP_TRANSPORT_DIAG_MAXIMA = (
    _U32_MAX, 0xFFFF, _U32_MAX, _U32_MAX, _U32_MAX, 4, _U32_MAX,
    0xFFFF, _U32_MAX, _U32_MAX, _U32_MAX,
)


def _bounded_uint(value: Any, maximum: int = _U32_MAX) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= maximum:
        return value
    return None


def _ws_exception_diagnostics(exc: BaseException) -> dict[str, Any]:
    """Extract only fixed classes, bounded close codes, and a reason enum."""
    mro_names = {cls.__name__ for cls in type(exc).__mro__}
    error_kind = next((_WS_ERROR_KINDS[name] for name in _WS_ERROR_KINDS
                       if name in mro_names), "other")
    codes: dict[str, int] = {}
    close_reasons: list[str] = []
    for attribute, output_key in (("rcvd", "received_close_code"),
                                  ("sent", "sent_close_code")):
        try:
            close = getattr(exc, attribute, None)
            code = _bounded_uint(getattr(close, "code", None), 0xFFFF) if close is not None else None
            if code is not None:
                codes[output_key] = code
            reason = getattr(close, "reason", None) if close is not None else None
            close_reasons.append(reason if isinstance(reason, str) else "")
        except Exception:
            close_reasons.append("")

    if ((codes.get("sent_close_code") == 1011 and "keepalive ping timeout" in close_reasons) or
            (codes.get("received_close_code") == 1011 and "keepalive ping timeout" in close_reasons)):
        close_reason = "keepalive_timeout"
    elif 1006 in codes.values():
        close_reason = "abnormal_close"
    elif codes:
        close_reason = "close_frame"
    else:
        close_reason = "transport_closed"
    return {"error_kind": error_kind, "close_reason": close_reason, **codes}


def _map_ai_action_angles(action: dict) -> dict:
    """Copy an AI action and map logical servo angles to reversed hardware angles."""
    mapped = dict(action)
    frames = action.get("keyframes")
    if isinstance(frames, list):
        mapped_frames = []
        for frame in frames:
            if not isinstance(frame, dict):
                mapped_frames.append(frame)
                continue
            mapped_frame = dict(frame)
            joints = frame.get("joints")
            if isinstance(joints, dict):
                mapped_joints = dict(joints)
                for name in AI_REVERSED_JOINTS.intersection(mapped_joints):
                    angle = mapped_joints[name]
                    if (isinstance(angle, (int, float)) and not isinstance(angle, bool) and
                            0 <= angle <= 180 and math.isfinite(angle)):
                        mapped_joints[name] = 180 - angle
                mapped_frame["joints"] = mapped_joints
            mapped_frames.append(mapped_frame)
        mapped["keyframes"] = mapped_frames
    return mapped


def _interrupt_ws(ws: Any) -> None:
    """Force a stalled sync-WebSocket sender to unwind without a state lock."""
    sock = getattr(ws, "socket", None) or getattr(ws, "_socket", None)
    if sock is not None:
        try: sock.shutdown(socket.SHUT_RDWR)
        except OSError: pass
        try: sock.close()
        except OSError: pass
        return
    try: ws.close(timeout=0.2)
    except Exception: pass


class DeviceLink:
    """Owns one ESP WebSocket session; HTTP callers only enqueue newest frames."""
    def __init__(self, runtime: Any = None, *, host: str = "0.0.0.0", port: int = 8765,
                 ws_url: str | None = None, lease_ms: int = 300, device_timeout_ms: int = 6000) -> None:
        self.runtime, self.host, self.port = runtime, host, int(port)
        advertised = ws_url or f"ws://127.0.0.1:{self.port}"
        self.lease_sec, self.device_timeout_sec = lease_ms / 1000, device_timeout_ms / 1000
        self._lock = threading.RLock()
        self._mode_lock = threading.RLock()
        self._clients: set[Any] = set()
        self._device: dict = {"connected": False, "device_id": None, "ws_url": advertised, "telemetry": None, "capabilities": ["manual", "action", "debug_display", "audio_pcm:false"]}
        self._manual = {"enabled": False, "armed": False, "estop": True, "reason": "disabled", "speed_limit": 1.0, "arm_pending": False, "error": None}
        self._lease_id: str | None = None
        self._lease_last = 0.0
        self._epoch = 0
        # One bounded, generation-bound arm readiness barrier at a time.
        self._arm_wait: dict[str, Any] | None = None
        self._armed_ack_at: float | None = None
        self._armed_ack_epoch: int | None = None
        self._armed_ack_seq: int | None = None
        self._seq = 0  # WS command sequence, reset only per session
        self._input_seq = 0  # HTTP browser sequence, reset only when issuing a new lease
        self._sent_actions: set[str] = set()
        # A single action explicitly rejected as not-yet-executed may wait for
        # diagnostics to release. It is bound to one session/epoch/generation.
        self._pending_voice_action: dict[str, Any] | None = None
        self._active_action_voice_playbacks: dict[str, dict[str, Any]] = {}
        self._action_voice_playback_outcomes: dict[str, dict[str, Any]] = {}
        self._action_handoff_results: deque[dict[str, Any]] = deque(maxlen=8)
        self._action_handoff_condition = threading.Condition(self._lock)
        self._last_action_seq: int | None = None
        self._last_action_turn_id: str | None = None
        self._sent_commands: dict[str, dict[str, Any]] = {}
        self._out: queue.Queue = queue.Queue(maxsize=64)
        self._diag_events: deque[dict[str, Any]] = deque(maxlen=32)
        self._diag_connection_generation = 0
        self._diag_ws_error_count = 0
        self._diag_ws_disconnect_count = 0
        self._diag_device_watchdog_count = 0
        self._diag_last_ws_error_kind: str | None = None
        self._diag_last_ws_close_reason: str | None = None
        self._diag_last_ws_received_close_code: int | None = None
        self._diag_last_ws_sent_close_code: int | None = None
        self._diag_http_last_at: float | None = None
        self._diag_http_segment_at: float | None = None
        self._diag_last_http_gap_ms: float | None = None
        self._diag_max_http_gap_ms: float | None = None
        self._diag_ws_manual_last_at: float | None = None
        self._diag_last_ws_manual_gap_ms: float | None = None
        self._diag_max_ws_manual_gap_ms: float | None = None
        self._diag_segment_active = False
        self._diag_last_ws_send_duration_ms: float | None = None
        self._diag_max_ws_send_duration_ms: float | None = None
        self._diag_last_enqueue_age_ms: float | None = None
        self._diag_max_enqueue_age_ms: float | None = None
        self._diag_expired_manual_count = 0
        self._diag_last_ack_at: float | None = None
        self._diag_last_status_at: float | None = None
        self._closed = threading.Event()
        self._provisioning = False
        self._ota_maintenance = False
        self._ota_ready_session: str | None = None
        self._voice_controller: Any = None
        self._rtc_camera_receiver: Any = None
        self._idle_coordinator: Any = None
        self._voice_request_ids: deque[str] = deque(maxlen=128)
        self._server: Any = None
        self._server_thread = threading.Thread(target=self._serve, name="device-websocket", daemon=True)
        self._watch_thread = threading.Thread(target=self._watchdog, name="device-watchdog", daemon=True)

    def start(self) -> None:
        self._server_thread.start(); self._watch_thread.start()

    def close(self) -> None:
        voice = self._voice_controller
        if voice is not None:
            try: voice.close()
            except Exception: pass
        self._closed.set()
        server = self._server
        with self._lock:
            clients = list(self._clients)
            self._clients.clear()
            self._manual.update(enabled=False, armed=False, estop=True, reason="shutdown")
            self._finish_pending_voice_action_locked("dropped")
        for client in clients:
            _interrupt_ws(client)
        with self._lock:
            self._arm_wait = None
        if server is not None:
            try: server.shutdown()
            except Exception: pass
        if self._server_thread.is_alive(): self._server_thread.join(timeout=2.0)
        if self._watch_thread.is_alive(): self._watch_thread.join(timeout=1.0)

    def status(self) -> dict:
        with self._lock:
            manual = dict(self._manual)
            if self._arm_wait is not None:
                manual["arm_stage"] = self._arm_wait.get("stage")
            device = {k: v for k, v in self._device.items() if k in ("connected", "device_id", "ws_url", "telemetry", "last_ack", "capabilities")}
            if isinstance(self._device.get("eyes"), dict):
                device["eyes"] = dict(self._device["eyes"])
            telemetry = device.get("telemetry") or {}
            device["ip"] = telemetry.get("ip")
            device["run_mode"] = telemetry.get("run_mode")
            device["cloud_ready"] = telemetry.get("cloud_ready")
            device["cloud_fingerprint"] = telemetry.get("cloud_fp")
            device["last_error"] = self._device.get("last_error") or telemetry.get("last_error")
            manual["last_ack"] = device.get("last_ack")
            now = time.monotonic()
            diagnostics = {
                "http_control_age_ms": self._age_ms(self._diag_http_last_at, now),
                "last_http_gap_ms": self._diag_last_http_gap_ms,
                "max_http_gap_ms": self._diag_max_http_gap_ms,
                "last_ws_manual_gap_ms": self._diag_last_ws_manual_gap_ms,
                "max_ws_manual_gap_ms": self._diag_max_ws_manual_gap_ms,
                "last_ws_send_duration_ms": self._diag_last_ws_send_duration_ms,
                "max_ws_send_duration_ms": self._diag_max_ws_send_duration_ms,
                "last_enqueue_age_ms": self._diag_last_enqueue_age_ms,
                "max_enqueue_age_ms": self._diag_max_enqueue_age_ms,
                "expired_manual_count": self._diag_expired_manual_count,
                "ws_error_count": self._diag_ws_error_count,
                "ws_disconnect_count": self._diag_ws_disconnect_count,
                "device_watchdog_count": self._diag_device_watchdog_count,
                "last_ws_error_kind": self._diag_last_ws_error_kind,
                "last_ws_close_reason": self._diag_last_ws_close_reason,
                "last_ws_received_close_code": self._diag_last_ws_received_close_code,
                "last_ws_sent_close_code": self._diag_last_ws_sent_close_code,
                "ack_age_ms": self._age_ms(self._diag_last_ack_at, now),
                "status_age_ms": self._age_ms(self._diag_last_status_at, now),
                "connection_generation": self._diag_connection_generation,
                "events": [dict(row) for row in self._diag_events],
            }
            return {"ok": True, "device": device, "manual": manual, "maintenance": {"active": self._ota_maintenance, "kind": "ota" if self._ota_maintenance else None}, "diagnostics": diagnostics}

    @staticmethod
    def _age_ms(timestamp: float | None, now: float | None = None) -> int | None:
        if timestamp is None:
            return None
        return max(0, int(((time.monotonic() if now is None else now) - timestamp) * 1000))

    def _diag_event_locked(self, event: str, *, seq: int | None = None,
                           epoch: int | None = None, error_class: str | None = None,
                           close_reason: str | None = None,
                           received_close_code: int | None = None,
                           sent_close_code: int | None = None) -> None:
        row: dict[str, Any] = {"monotonic": round(time.monotonic(), 3), "event": event}
        if isinstance(seq, int) and not isinstance(seq, bool): row["seq"] = seq
        if isinstance(epoch, int) and not isinstance(epoch, bool): row["epoch"] = epoch
        if error_class: row["error_class"] = error_class[:80]
        if close_reason in _WS_CLOSE_REASONS:
            row["close_reason"] = close_reason
        for key, value in (("received_close_code", received_close_code),
                           ("sent_close_code", sent_close_code)):
            safe_code = _bounded_uint(value, 0xFFFF)
            if safe_code is not None:
                row[key] = safe_code
        self._diag_events.append(row)

    def _reset_manual_diag_segment_locked(self) -> None:
        self._diag_segment_active = False
        self._diag_http_segment_at = None
        self._diag_ws_manual_last_at = None
        self._diag_last_http_gap_ms = None
        self._diag_last_ws_manual_gap_ms = None

    @contextmanager
    def _control_lock(self):
        started = time.monotonic()
        self._lock.acquire()
        try:
            waited_ms = (time.monotonic() - started) * 1000
            if waited_ms > 100:
                self._diag_event_locked("control_lock_wait", epoch=self._epoch, error_class="over_100ms")
            yield
        finally:
            self._lock.release()

    def _advance_epoch_locked(self, pending_result: str = "dropped") -> int:
        self._epoch += 1
        self._device.pop("eyes", None)
        self._arm_wait = None
        self._active_action_voice_playbacks.clear()
        self._action_voice_playback_outcomes.clear()
        self._finish_pending_voice_action_locked(pending_result)
        return self._epoch

    def _finish_pending_voice_action_locked(self, result: str) -> None:
        pending = self._pending_voice_action
        if pending is None:
            return
        self._action_handoff_results.append({
            "turn_id": pending.get("turn_id"),
            "connection_generation": pending.get("connection_generation"),
            "result": result,
        })
        self._pending_voice_action = None
        self._action_handoff_condition.notify_all()

    def _abandon_pending_voice_action_locked(self, result: str) -> None:
        """Drop one deferred attempt; fence it if it may already have left the outbox."""
        pending = self._pending_voice_action
        if pending is None:
            return
        attempt_seq = pending.get("attempt_seq")
        queued_removed = False
        if isinstance(attempt_seq, int):
            with self._out.mutex:
                kept = []
                for entry in self._out.queue:
                    matches = (entry.get("op") == "action" and entry.get("seq") == attempt_seq and
                               entry.get("epoch") == pending.get("epoch") and
                               (entry.get("payload") or {}).get("turn_id") == pending.get("turn_id"))
                    if matches:
                        queued_removed = True
                    else:
                        kept.append(entry)
                if queued_removed:
                    self._out.queue.clear()
                    self._out.queue.extend(kept)
                    self._out.not_full.notify_all()
        may_have_been_sent = isinstance(attempt_seq, int) and not queued_removed
        same_connection = (pending.get("session_id") == self._device.get("session_id") and
                           pending.get("connection_generation") == self._diag_connection_generation and
                           pending.get("epoch") == self._epoch and self._device.get("connected"))
        if may_have_been_sent and same_connection:
            # The ACK is unknown, so do not replay. Advance the epoch and send
            # the existing stop barrier to fence any command already in flight.
            self._advance_epoch_locked(pending_result=result)
            self._queue_command("stop", {"reason": "action_handoff_abandoned"})
        else:
            self._finish_pending_voice_action_locked(result)

    def _emit_action_detail(self, kind: str, turn_id: str, data: dict) -> None:
        emit = getattr(getattr(self, "runtime", None), "emit", None)
        if callable(emit):
            try:
                emit(kind, turn_id, data)
            except Exception:
                pass  # Diagnostics never change command admission or ACK handling.

    def begin_action_voice_playback(self, turn_id: str, owner_id: str,
                                    connection_generation: int) -> bool:
        """Bind one action turn to its bounded, currently-owned voice playback."""
        if not isinstance(turn_id, str) or not turn_id or not isinstance(owner_id, str) or not owner_id:
            return False
        now = time.monotonic()
        with self._action_handoff_condition:
            if (connection_generation != self._diag_connection_generation or
                    not self._device.get("connected") or not self._device.get("session_id")):
                return False
            for stale_owner_id, stale_owner in list(self._active_action_voice_playbacks.items()):
                same_context = (stale_owner.get("connection_generation") == self._diag_connection_generation and
                                stale_owner.get("session_id") == self._device.get("session_id") and
                                stale_owner.get("epoch") == self._epoch)
                if now >= stale_owner.get("deadline", 0) and same_context:
                    self._action_voice_playback_outcomes[stale_owner.get("turn_id")] = {
                        "turn_id": stale_owner.get("turn_id"),
                        "owner_id": stale_owner_id,
                        "session_id": stale_owner.get("session_id"),
                        "connection_generation": stale_owner.get("connection_generation"),
                        "epoch": stale_owner.get("epoch"),
                        "playback_complete": False,
                        "ended_at": now,
                        "handoff_deadline": None,
                    }
                    if len(self._action_voice_playback_outcomes) > 512:
                        self._action_voice_playback_outcomes.pop(next(iter(self._action_voice_playback_outcomes)))
                if (now >= stale_owner.get("deadline", 0) or not same_context):
                    self._active_action_voice_playbacks.pop(stale_owner_id, None)
            existing = self._active_action_voice_playbacks.get(owner_id)
            if existing is not None:
                return (existing.get("turn_id") == turn_id and
                        existing.get("connection_generation") == connection_generation)
            completed_owner = self._action_voice_playback_outcomes.get(turn_id)
            if (completed_owner is not None and
                    completed_owner.get("connection_generation") == connection_generation and
                    completed_owner.get("session_id") == self._device.get("session_id") and
                    completed_owner.get("epoch") == self._epoch):
                return False
            if len(self._active_action_voice_playbacks) >= 4:
                return False
            owner = {
                "turn_id": turn_id,
                "owner_id": owner_id,
                "session_id": self._device.get("session_id"),
                "connection_generation": connection_generation,
                "epoch": self._epoch,
                "started_at": now,
                "deadline": now + ACTION_VOICE_PLAYBACK_MAX_SEC,
            }
            self._active_action_voice_playbacks[owner_id] = owner
            pending = self._pending_voice_action
            if (pending is not None and pending.get("turn_id") == turn_id and
                    pending.get("connection_generation") == connection_generation and
                    pending.get("session_id") == owner["session_id"] and pending.get("epoch") == self._epoch):
                if now >= pending.get("deadline", 0):
                    self._abandon_pending_voice_action_locked("timeout")
                elif not pending.get("accepted") and not pending.get("voice_concurrent"):
                    # A retry that is still in the outbox has not left the host;
                    # hold it until this exact voice owner releases the handoff.
                    attempt_seq = pending.get("attempt_seq")
                    removed = False
                    if isinstance(attempt_seq, int):
                        with self._out.mutex:
                            kept = [entry for entry in self._out.queue if not (
                                entry.get("op") == "action" and entry.get("seq") == attempt_seq and
                                entry.get("epoch") == pending.get("epoch") and
                                (entry.get("payload") or {}).get("turn_id") == turn_id)]
                            removed = len(kept) != len(self._out.queue)
                            if removed:
                                self._out.queue.clear()
                                self._out.queue.extend(kept)
                                self._out.not_full.notify_all()
                    if removed:
                        pending["awaiting_ack"] = False
                        pending["attempt_seq"] = None
                    pending.update(phase="waiting_voice", voice_owner_id=owner_id,
                                   voice_deadline=owner["deadline"], deadline=owner["deadline"])
            self._action_handoff_condition.notify_all()
            return True

    def extend_action_voice_playback(self, turn_id: str, owner_id: str,
                                     connection_generation: int, timeout_sec: float) -> bool:
        """One bounded lease for a segmented reply; never renew a stale owner."""
        now = time.monotonic()
        if (isinstance(timeout_sec, bool) or not isinstance(timeout_sec, (int, float)) or
                not 0 < timeout_sec <= MAX_SPEECH_TURN_SECONDS):
            return False
        with self._action_handoff_condition:
            owner = self._active_action_voice_playbacks.get(owner_id)
            if (owner is None or owner.get("turn_id") != turn_id or
                    owner.get("connection_generation") != connection_generation or
                    connection_generation != self._diag_connection_generation or
                    owner.get("session_id") != self._device.get("session_id") or
                    owner.get("epoch") != self._epoch or not self._device.get("connected") or
                    now >= owner.get("deadline", 0)):
                return False
            # Anchor to original admission: repeated calls cannot prolong it.
            owner["deadline"] = max(owner["deadline"], owner["started_at"] + timeout_sec)
            pending = self._pending_voice_action
            if (pending and pending.get("voice_owner_id") == owner_id and
                    pending.get("phase") == "waiting_voice" and
                    pending.get("turn_id") == turn_id and
                    pending.get("connection_generation") == connection_generation and
                    pending.get("epoch") == self._epoch):
                pending.update(voice_deadline=owner["deadline"], deadline=owner["deadline"])
            self._action_handoff_condition.notify_all()
            return True

    def end_action_voice_playback(self, turn_id: str, owner_id: str,
                                  connection_generation: int,
                                  playback_complete: bool) -> bool:
        """Release a voice owner; only full playback opens a fresh 15s handoff."""
        now = time.monotonic()
        with self._action_handoff_condition:
            owner = self._active_action_voice_playbacks.get(owner_id)
            if (owner is None or owner.get("turn_id") != turn_id or
                    owner.get("connection_generation") != connection_generation):
                return False
            self._active_action_voice_playbacks.pop(owner_id, None)
            handoff_deadline = (now + ACTION_BUSY_RETRY_WINDOW_SEC
                                if playback_complete and now < owner.get("deadline", 0) else None)
            self._action_voice_playback_outcomes[turn_id] = {
                "turn_id": turn_id,
                "owner_id": owner_id,
                "session_id": owner.get("session_id"),
                "connection_generation": connection_generation,
                "epoch": owner.get("epoch"),
                "playback_complete": bool(playback_complete),
                "ended_at": now,
                "handoff_deadline": handoff_deadline,
            }
            if len(self._action_voice_playback_outcomes) > 512:
                self._action_voice_playback_outcomes.pop(next(iter(self._action_voice_playback_outcomes)))
            pending = self._pending_voice_action
            matching = bool(pending and pending.get("turn_id") == turn_id and
                            (pending.get("voice_owner_id") == owner_id or pending.get("voice_concurrent") is True) and
                            pending.get("connection_generation") == connection_generation and
                            pending.get("session_id") == owner.get("session_id") and
                            pending.get("epoch") == owner.get("epoch") == self._epoch and
                            connection_generation == self._diag_connection_generation and
                            self._device.get("connected") and
                            self._device.get("session_id") == owner.get("session_id"))
            if matching:
                if now >= owner.get("deadline", 0):
                    self._abandon_pending_voice_action_locked("timeout")
                elif not playback_complete:
                    self._abandon_pending_voice_action_locked("dropped")
                elif not pending.get("voice_concurrent"):
                    pending.update(phase="handoff", voice_owner_id=None,
                                   handoff_deadline=handoff_deadline,
                                   deadline=handoff_deadline,
                                   next_queue_at=now)
                    self._try_queue_pending_voice_action_locked(now)
            self._action_handoff_condition.notify_all()
            return True

    def wait_for_action_handoff(self, cancel_event: threading.Event | None,
                                connection_generation: int,
                                timeout: float = ACTION_BUSY_RETRY_WINDOW_SEC,
                                turn_id: str | None = None) -> str:
        """Wait for a confirmed busy-rejected action to settle before voice recaptures."""
        bounded_timeout = min(ACTION_BUSY_RETRY_WINDOW_SEC, max(0.0, float(timeout)))
        now = time.monotonic()
        with self._action_handoff_condition:
            requested_turn_id = turn_id
            pending = self._pending_voice_action
            if pending is None:
                if isinstance(requested_turn_id, str) and requested_turn_id:
                    for item in reversed(self._action_handoff_results):
                        if (item.get("turn_id") == requested_turn_id and
                                item.get("connection_generation") == connection_generation):
                            return item.get("result", "dropped")
                return "no_pending"
            turn_id = pending.get("turn_id")
            generation = pending.get("connection_generation")
            if generation != connection_generation:
                return "disconnected"
            if (isinstance(requested_turn_id, str) and requested_turn_id and
                    requested_turn_id != turn_id):
                return "no_pending"
            deadline = min(now + bounded_timeout, pending.get("deadline", now + bounded_timeout))
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    self._abandon_pending_voice_action_locked("cancelled")
                    return "cancelled"
                if self._diag_connection_generation != generation or not self._device.get("connected"):
                    self._abandon_pending_voice_action_locked("disconnected")
                    return "disconnected"
                for item in reversed(self._action_handoff_results):
                    if item.get("turn_id") == turn_id and item.get("connection_generation") == generation:
                        return item.get("result", "dropped")
                active = self._pending_voice_action
                if active is None or active.get("turn_id") != turn_id:
                    return "dropped"
                if (active.get("session_id") != self._device.get("session_id") or active.get("epoch") != self._epoch):
                    self._abandon_pending_voice_action_locked("disconnected")
                    return "disconnected"
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self._abandon_pending_voice_action_locked("timeout")
                    return "timeout"
                self._action_handoff_condition.wait(min(0.05, remaining))

    def _try_queue_pending_voice_action_locked(self, now: float | None = None) -> None:
        pending = self._pending_voice_action
        if pending is None:
            return
        current = time.monotonic() if now is None else now
        if current >= pending.get("deadline", 0):
            self._diag_event_locked("action_busy_expired", epoch=pending.get("epoch"))
            self._abandon_pending_voice_action_locked("timeout")
            return
        if pending.get("phase") == "waiting_voice":
            # Do not let a transient idle telemetry sample steal the audio
            # owner's handoff window. end(..., playback_complete=True) opens
            # the separate 15-second retry deadline.
            return
        if (pending.get("awaiting_ack") or pending.get("session_id") != self._device.get("session_id") or
                pending.get("connection_generation") != self._diag_connection_generation or
                pending.get("epoch") != self._epoch or not self._device.get("connected") or
                self._manual.get("enabled") or self._provisioning or self._ota_maintenance):
            if (pending.get("session_id") != self._device.get("session_id") or
                    pending.get("connection_generation") != self._diag_connection_generation or
                    pending.get("epoch") != self._epoch or not self._device.get("connected")):
                self._abandon_pending_voice_action_locked("disconnected")
            return
        if pending.get("next_queue_at", 0) > current:
            return
        telemetry = self._device.get("telemetry") or {}
        status_at = self._diag_last_status_at
        if (status_at is None or current - status_at > 0.5 or
                telemetry.get("epoch") != self._epoch or telemetry.get("control_busy") is not False or
                telemetry.get("action_active") is not False or pending.get("accepted")):
            return
        turn_id = pending.get("turn_id")
        if self.runtime is not None and self.runtime.turn_status(turn_id) == "cancelled":
            self._finish_pending_voice_action_locked("dropped")
            return
        if self._queue_command("action", pending["payload"]):
            pending["awaiting_ack"] = True
            pending["attempts"] = pending.get("attempts", 0) + 1
            pending["attempt_seq"] = self._seq
            pending["last_send_at"] = current
            self._diag_event_locked("action_busy_retry_queued", seq=self._seq, epoch=self._epoch)
            self._action_handoff_condition.notify_all()
        else:
            pending["next_queue_at"] = current + 0.25

    def provision_guard(self):
        """Reserve provisioning without holding the device lock across serial I/O."""
        link = self
        class Guard:
            def __enter__(self):
                voice = link._voice_controller
                if voice is not None and not voice.block_and_cancel():
                    voice.unblock()
                    raise ValueError("voice cancellation is still in progress")
                try:
                    with link._lock:
                        if link._provisioning or link._ota_maintenance:
                            raise ValueError("device maintenance is already in progress")
                        if link._manual.get("enabled") or link._manual.get("arm_pending") or link._manual.get("armed"):
                            raise ValueError("exit manual mode before provisioning")
                        link._provisioning = True
                        link._advance_epoch_locked()
                        link._queue_command("mode", {"manual": False, "armed": False, "voice_enabled": True})
                        link._send_stop_locked("provisioning")
                except BaseException:
                    if voice is not None: voice.unblock()
                    raise
                return self
            def __exit__(self, exc_type, exc, tb):
                try:
                    with link._lock:
                        link._provisioning = False
                finally:
                    if link._voice_controller is not None: link._voice_controller.unblock()
        return Guard()

    def ota_connection(self) -> dict | None:
        """Private OTA transport credentials; never include this in public status."""
        with self._lock:
            telemetry = self._device.get("telemetry") or {}
            session = self._device.get("session_id")
            ip = telemetry.get("ip")
            if (not self._device.get("connected") or not isinstance(session, str) or not session or
                    self._ota_ready_session != session):
                return None
            if not isinstance(ip, str) or not ip or len(ip) > 64:
                return None
            return {"ip": ip, "token": session, "boot_id": telemetry.get("boot_id"),
                    "connection_generation": self._diag_connection_generation}

    def camera_snapshot(self) -> dict[str, Any]:
        """Private camera gate and connection snapshot for the host camera worker.

        The credentials are for server-side HTTP only. Callers must never place
        ``connection`` in a public API response, page, or log message.
        """
        with self._lock:
            telemetry = self._device.get("telemetry") or {}
            session = self._device.get("session_id")
            ip = telemetry.get("ip")
            connection = None
            if (self._device.get("connected") and isinstance(session, str) and session and
                    self._ota_ready_session == session and isinstance(ip, str) and ip and len(ip) <= 64):
                connection = {
                    "ip": ip,
                    "token": session,
                    "boot_id": telemetry.get("boot_id"),
                    "connection_generation": self._diag_connection_generation,
                }
            supported = "camera" in (self._device.get("capabilities") or [])
            if not supported:
                return {"allowed": False, "supported": False, "reason": "unsupported", "connection": None}
            if connection is None:
                return {"allowed": False, "supported": True, "reason": "disconnected", "connection": None}
            if self._provisioning:
                return {"allowed": False, "supported": True, "reason": "provisioning", "connection": connection}
            if self._ota_maintenance:
                return {"allowed": False, "supported": True, "reason": "maintenance", "connection": connection}
            if (self._manual.get("enabled") or self._manual.get("arm_pending") or
                    self._manual.get("armed")):
                return {"allowed": False, "supported": True, "reason": "manual", "connection": connection}
            return {"allowed": True, "supported": True, "reason": None, "connection": connection}

    def rtc_camera_snapshot(self) -> dict[str, Any]:
        """Private RTC gate bound to the current authenticated WS session."""
        with self._lock:
            snapshot = self.camera_snapshot()
            capabilities = self._device.get("capabilities") or []
            rtc_supported = "camera_rtc" in capabilities
            session = self._device.get("session_id")
            generation = self._diag_connection_generation
            if not rtc_supported:
                return {"allowed": False, "supported": False, "reason": "unsupported",
                        "connection": snapshot.get("connection"),
                        "session_id": session, "connection_generation": generation}
            if not snapshot.get("allowed"):
                return {"allowed": False, "supported": True,
                        "reason": snapshot.get("reason") or "disconnected",
                        "connection": snapshot.get("connection"),
                        "session_id": session, "connection_generation": generation}
            return {"allowed": True, "supported": True, "reason": None,
                    "connection": snapshot.get("connection"),
                    "session_id": session, "connection_generation": generation}

    def bind_rtc_camera_receiver(self, receiver: Any) -> None:
        with self._lock:
            self._rtc_camera_receiver = receiver

    def send_camera_rtc_signal(self, session: str, generation: int,
                               signal: dict[str, Any], *, negotiation_id: str | None = None) -> bool:
        """Enqueue bounded RTC signalling on exactly the current authenticated session."""
        if not isinstance(signal, dict):
            return False
        kind = signal.get("type")
        if kind not in ("offer", "answer", "candidate", "close", "lease"):
            return False
        if (not isinstance(negotiation_id, str) or len(negotiation_id) != 32 or
                any(ch not in "0123456789abcdef" for ch in negotiation_id)):
            return False
        if kind in ("offer", "answer"):
            if not isinstance(signal.get("sdp"), str):
                return False
        elif kind == "candidate":
            if not isinstance(signal.get("candidate"), str):
                return False
        elif kind == "lease":
            lease_ms = signal.get("lease_ms")
            if isinstance(lease_ms, bool) or not isinstance(lease_ms, int) or not 1000 <= lease_ms <= 15000:
                return False
        try:
            wire_signal = {"type": kind}
            if kind in ("offer", "answer"):
                wire_signal["sdp"] = signal["sdp"]
            elif kind == "candidate":
                candidate = signal["candidate"]
                if len(candidate) > 1024:
                    return False
                wire_signal.update(candidate=candidate,
                                   sdpMid=signal.get("sdpMid"),
                                   sdpMLineIndex=signal.get("sdpMLineIndex"))
            elif kind == "lease":
                wire_signal["lease_ms"] = signal["lease_ms"]
            wire = {"type": "camera.rtc.signal", "proto": 1,
                    "session_id": session, "connection_generation": generation,
                    "negotiation_id": negotiation_id,
                    "epoch": 0, "seq": 0, "signal": wire_signal}
            if len(json.dumps(wire, separators=(",", ":")).encode("utf-8")) > 2047:
                return False
        except Exception:
            return False
        now = time.monotonic()
        with self._lock:
            current = self._device.get("session_id")
            if (not self._device.get("connected") or current != session or
                    generation != self._diag_connection_generation or
                    "camera_rtc" not in (self._device.get("capabilities") or []) or
                    self._manual.get("enabled") or self._manual.get("arm_pending") or
                    self._provisioning or self._ota_maintenance):
                return False
            self._seq += 1
            wire["epoch"] = self._epoch
            wire["seq"] = self._seq
            wire["_enqueued_mono"] = now
            try:
                self._out.put_nowait(wire)
            except queue.Full:
                return False
            return True

    def bind_iot_controller(self, controller):
        with self._lock:self._iot_controller = controller

    def send_iot_result(self, reply, identity):
        session,generation = identity
        with self._lock:
            if (not self._device.get("connected") or self._device.get("session_id") != session or
                    self._diag_connection_generation != generation or self._ota_maintenance or
                    self._provisioning or "ble_iot_v1" not in (self._device.get("capabilities") or [])):
                return False
            self._seq += 1
            wire={"type":"iot.result","proto":1,"session_id":session,"epoch":self._epoch,
                  "seq":self._seq,"reply":reply,"_enqueued_mono":time.monotonic()}
            if len(json.dumps(wire).encode())>2047:return False
            try:self._out.put_nowait(wire)
            except queue.Full:return False
            return True

    def bind_voice_controller(self, controller: Any) -> None:
        """Attach the private voice worker without publishing its session data."""
        with self._lock:
            self._voice_controller = controller

    def bind_idle_coordinator(self, coordinator: Any) -> None:
        with self._lock:
            self._idle_coordinator = coordinator

    def ota_maintenance_guard(self):
        """Stop hardware and freeze new AI/manual/provision work for one OTA attempt."""
        link = self
        class Guard:
            def __enter__(self):
                voice = link._voice_controller
                if voice is not None and not voice.block_and_cancel():
                    voice.unblock()
                    raise ValueError("voice cancellation is still in progress")
                try:
                    with link._mode_lock:
                        with link._lock:
                            if link._ota_maintenance or link._provisioning:
                                raise ValueError("device maintenance is already in progress")
                            link._ota_maintenance = True
                            link._manual.update(enabled=False, armed=False, arm_pending=False, estop=True,
                                                reason="ota_maintenance", error=None)
                            link._lease_id = None
                            link._lease_last = 0.0
                            link._armed_ack_at = None
                            link._reset_manual_diag_segment_locked()
                            link._advance_epoch_locked()
                            link._queue_command("mode", {"manual": False, "armed": False, "voice_enabled": False})
                            link._send_stop_locked("ota_maintenance")
                        try:
                            if link.runtime is not None:
                                link.runtime.enter_manual_mode()
                        except BaseException:
                            with link._lock:
                                link._manual.update(enabled=False, armed=False, arm_pending=False, estop=True,
                                                    reason="ota_guard_failed", error=None)
                                link._queue_command("mode", {"manual": False, "armed": False, "voice_enabled": False})
                                link._send_stop_locked("ota_guard_failed")
                                link._ota_maintenance = False
                            try:
                                if link.runtime is not None:
                                    link.runtime.exit_manual_mode()
                            except Exception:
                                pass
                            raise
                except BaseException:
                    if voice is not None: voice.unblock()
                    raise
                return self
            def __exit__(self, exc_type, exc, tb):
                try:
                    with link._mode_lock:
                        try:
                            if link.runtime is not None:
                                link.runtime.exit_manual_mode()
                        finally:
                            with link._lock:
                                link._manual.update(enabled=False, armed=False, arm_pending=False, estop=True,
                                                    reason="ota_complete", error=None)
                                link._lease_id = None
                                link._ota_maintenance = False
                                link._advance_epoch_locked()
                                link._queue_command("mode", {"manual": False, "armed": False, "voice_enabled": True})
                                link._send_stop_locked("ota_complete")
                finally:
                    if link._voice_controller is not None: link._voice_controller.unblock()
        return Guard()

    def enable_manual(self, speed_limit: Any = None) -> tuple[str, dict]:
        # Retain the optional argument for callers from older clients, but manual
        # drive is now full-scale and the value is intentionally ignored.
        voice = self._voice_controller
        if voice is not None and not voice.block_and_cancel():
            voice.unblock()
            raise ValueError("voice cancellation is still in progress")
        try:
            with self._mode_lock:
                with self._lock:
                    if self._provisioning or self._ota_maintenance:
                        raise ValueError("device maintenance is in progress")
                if self.runtime is not None:
                    self.runtime.enter_manual_mode()
                rejected = False
                with self._lock:
                    if self._provisioning:
                        rejected = True
                    else:
                        self._manual.update(enabled=True, armed=False, arm_pending=False, estop=False,
                                            reason="awaiting_neutral", error=None, speed_limit=1.0)
                        self._reset_manual_diag_segment_locked()
                        self._armed_ack_at = None
                        self._lease_id = uuid.uuid4().hex
                        self._input_seq = 0
                        self._lease_last = time.monotonic()
                        self._advance_epoch_locked()
                        self._queue_command("mode", {"manual": True, "armed": False, "voice_enabled": False})
                        self._send_stop_locked("manual_start")
                        lease = self._lease_id
                if rejected:
                    if self.runtime is not None:
                        self.runtime.exit_manual_mode()
                    raise ValueError("device provisioning is in progress")
                return lease, self.status()
        except BaseException:
            if voice is not None and not self.status().get("manual", {}).get("enabled"):
                voice.unblock()
            raise

    def set_run_mode(self, mode: str, *, cloud_config: dict | None = None,
                     cloud_fingerprint: str | None = None) -> dict:
        """Switch the device between PC-dependent and standalone operation.

        The device owns the mode; this only relays the intent and lets the
        status frame confirm it. Refused while a lease/OTA/provisioning holds
        the device, because either mode change would orphan queued work.

        Entering standalone also carries the cloud credentials when the device
        reports a different fingerprint than the console settings. Both travel
        in one command so the device cannot end up "switched over but still
        holding the old key"; the firmware persists credentials before it
        applies the mode.
        """
        if mode not in ("pc", "standalone"):
            raise ValueError("invalid run mode")
        cloud_synced = False
        cloud_unsupported = False
        with self._mode_lock:
            with self._lock:
                if self._provisioning or self._ota_maintenance:
                    raise RuntimeError("device maintenance is in progress")
                if not self._device.get("connected") or not self._device.get("session_id"):
                    raise RuntimeError("device is not connected")
                if self._manual.get("enabled") or self._manual.get("armed"):
                    raise RuntimeError("manual mode is active")
                payload: dict[str, Any] = {"mode": mode}
                if mode == "standalone" and cloud_config is not None:
                    # 旧固件不认识 cloud_config 命令，也不想让它悄悄忽略：
                    # 直接标记为不支持，由控制台提示升级，而不是假装同步成功。
                    if "cloud_config_v1" not in (self._device.get("capabilities") or []):
                        cloud_unsupported = True
                    else:
                        device_fp = (self._device.get("telemetry") or {}).get("cloud_fp")
                        # 设备不回传密钥原文，只能比指纹；拿不到指纹时按“不一致”处理，
                        # 宁可多写一次 NVS，也不带着旧凭据进独立模式。
                        if not cloud_fingerprint or device_fp != cloud_fingerprint:
                            payload["config"] = cloud_config
                            cloud_synced = True
                if not self._queue_command("run_mode", payload):
                    raise RuntimeError("command queue is unavailable")
        status = self.status()
        status["cloud_synced"] = cloud_synced
        status["cloud_unsupported"] = cloud_unsupported
        return status

    def push_cloud_config(self, config: dict) -> dict:
        """Send cloud credentials without touching the run mode.

        Used when the console saves new endpoints while the device is already
        running standalone: the mode does not change, only the key does.
        """
        if not isinstance(config, dict) or not config:
            raise ValueError("invalid cloud config")
        with self._mode_lock:
            with self._lock:
                if self._provisioning or self._ota_maintenance:
                    raise RuntimeError("device maintenance is in progress")
                if not self._device.get("connected") or not self._device.get("session_id"):
                    raise RuntimeError("device is not connected")
                if not self._queue_command("cloud_config", {"config": config}):
                    raise RuntimeError("command queue is unavailable")
        return self.status()

    def push_persona(self, text: str) -> dict:
        """Copy the console persona onto the device's NVS.

        Standalone turns have no PC to supply the system prompt, so the persona
        has to live on the board. It is idempotent state rather than motion, so
        it travels as its own op and skips the seq/epoch gating.

        The device only keeps a prefix: its prompt budget is
        ``CLOUD_PROMPT_PERSONA_MAX`` bytes. Truncation happens here on a UTF-8
        boundary and is reported back, so the console can say so instead of
        leaving the user wondering why the robot "forgot" half of its设定.
        """
        if not isinstance(text, str) or not text.strip():
            raise ValueError("persona text is empty")
        encoded = text.encode("utf-8")
        limit = DEVICE_PERSONA_MAX_BYTES
        truncated = len(encoded) > limit
        if truncated:
            # 回退到完整字符边界：半个汉字写进 NVS，接出来就是乱码。
            cut = limit
            while cut > 0 and (encoded[cut] & 0xC0) == 0x80:
                cut -= 1
            encoded = encoded[:cut]
        with self._mode_lock:
            with self._lock:
                if self._provisioning or self._ota_maintenance:
                    raise RuntimeError("device maintenance is in progress")
                if not self._device.get("connected") or not self._device.get("session_id"):
                    raise RuntimeError("device is not connected")
                if "persona_v1" not in (self._device.get("capabilities") or []):
                    raise RuntimeError("firmware does not accept persona")
                if not self._queue_command("persona",
                                           {"text": encoded.decode("utf-8", "ignore")}):
                    raise RuntimeError("command queue is unavailable")
        status = self.status()
        status["persona_bytes"] = len(encoded)
        status["persona_truncated"] = truncated
        return status

    def control(self, payload: dict) -> dict:
        with self._control_lock():
            request_at = time.monotonic()
            if self._diag_segment_active and self._diag_http_segment_at is not None:
                gap_ms = max(0.0, (request_at - self._diag_http_segment_at) * 1000)
                self._diag_last_http_gap_ms = round(gap_ms, 1)
                self._diag_max_http_gap_ms = round(max(gap_ms, self._diag_max_http_gap_ms or 0.0), 1)
                if gap_ms > 150:
                    self._diag_event_locked("http_control_gap", epoch=self._epoch)
                self._diag_http_segment_at = request_at
            self._diag_http_last_at = request_at
            if self._provisioning or self._ota_maintenance:
                raise ValueError("device maintenance is in progress")
            if not self._manual["enabled"] or not self._lease_id or payload.get("lease_id") != self._lease_id:
                raise ValueError("manual lease is not active")
            seq = payload.get("seq")
            if isinstance(seq, bool) or not isinstance(seq, int) or not 0 < seq <= 2147483647 or seq <= self._input_seq:
                raise ValueError("seq must increase monotonically")
            raw_linear = self._number(payload.get("linear", 0), "linear", -1, 1)
            raw_turn = self._number(payload.get("turn", 0), "turn", -1, 1)
            mix_scale = max(1.0, abs(raw_linear - raw_turn), abs(raw_linear + raw_turn))
            linear = raw_linear / mix_scale
            turn = raw_turn / mix_scale
            joints = payload.get("joints") or {}
            if not isinstance(joints, dict) or len(joints) > 6 or any(k not in JOINTS for k in joints):
                raise ValueError("joints must contain known joint names")
            clean_joints = {k: self._number(v, k, 0, 180) for k, v in joints.items()}
            led = payload.get("led")
            if led not in (None, "breathe", "off"): raise ValueError("invalid led mode")
            for flag in ("estop", "arm"):
                if flag in payload and not isinstance(payload[flag], bool):
                    raise ValueError(f"{flag} must be boolean")
            estop, arm = payload.get("estop", False), payload.get("arm", False)
            if arm and estop:
                raise ValueError("arm and estop cannot be set together")
            now = time.monotonic()
            if (self._arm_wait is not None and not estop
                    and (abs(raw_linear) > 0.02 or abs(raw_turn) > 0.02 or bool(clean_joints))):
                self._input_seq = seq
                self._lease_last = now
                self._lock_manual_locked("arm_cancelled", "input left neutral during device readiness wait")
                return {"ok": True, "manual": dict(self._manual)}
            if arm and (abs(raw_linear) > 0.02 or abs(raw_turn) > 0.02):
                raise ValueError("arm requires neutral drive inputs")
            if arm and not self._device.get("connected"):
                raise ValueError("device is disconnected; cannot arm")
            # Repeated Start frames are harmless while arming/armed; never queue
            # duplicate arm barriers or advance the device epoch unnecessarily.
            if arm and (self._manual["arm_pending"] or self._manual["armed"]):
                self._input_seq = seq
                self._lease_last = now
                return {"ok": True, "manual": dict(self._manual)}
            self._input_seq = seq  # consume only after every request check above succeeds
            self._lease_last = now
            if estop:
                self._manual.update(armed=False, arm_pending=False, estop=True, reason="estop", error=None)
                self._reset_manual_diag_segment_locked()
                self._armed_ack_at = None
                self._advance_epoch_locked()
                self._diag_event_locked("stop", seq=seq, epoch=self._epoch)
                self._queue_command("mode", {"manual": True, "armed": False, "voice_enabled": False})
                self._send_stop_locked("estop")
            elif arm:
                self._manual.update(armed=False, arm_pending=True, estop=False,
                                    reason="waiting_device_ready", error=None)
                self._reset_manual_diag_segment_locked()
                self._armed_ack_at = None
                epoch = self._advance_epoch_locked()
                mode_queued = self._queue_command("mode", {"manual": True, "armed": False, "voice_enabled": False})
                stop_queued = self._queue_command("stop", {"reason": "manual_arm_barrier"})
                if not mode_queued or not stop_queued:
                    self._lock_manual_locked("arm_barrier_error", "unable to queue device stop barrier")
                    raise ValueError("unable to queue safe device arm barrier")
                self._arm_wait = {
                    "epoch": epoch,
                    "stop_seq": self._seq,
                    "lease_id": self._lease_id,
                    "session_id": self._device.get("session_id"),
                    "connection_generation": self._diag_connection_generation,
                    "deadline": now + 5.0,
                    "stage": "waiting_device_ready",
                }
            elif self._manual["armed"] and not self._manual["estop"]:
                self._queue_command("manual", {"linear": linear, "turn": turn, "joints": clean_joints,
                    "ttl_ms": int(self.lease_sec * 1000), **({"led": led} if led else {})})
            elif self._manual["arm_pending"]:
                # Neutral keepalives refresh the host lease only until the
                # matching status confirms that the device stop barrier is done.
                pass
            return {"ok": True, "manual": dict(self._manual)}

    def cloud_action_scope(self):
        """Opaque control ownership; no network credentials leave the link."""
        with self._lock:
            if (not self._device.get('connected') or self._manual['enabled'] or
                    self._provisioning or self._ota_maintenance):
                return None
            return (self._device.get('session_id'), self._diag_connection_generation, self._epoch)

    def cloud_action_submit(self, scope, action_id, action):
        """Atomic scope check plus the same bounded AI action transport."""
        import re
        if not isinstance(action_id, str) or re.fullmatch(r'[A-Za-z0-9_-]{1,63}', action_id) is None:
            raise ValueError('cloud_action_id_invalid')
        from model_action_control import prepare
        action = prepare(action)
        if action is None or action['duration_ms'] > 2000:
            raise ValueError('cloud_step_max_2000ms')
        with self._lock:
            if scope is None or self.cloud_action_scope() != scope:
                raise InterruptedError('cloud_action_scope_changed')
            if self._pending_voice_action is not None:
                raise ValueError('device_action_busy')
            bounded = _map_ai_action_angles(action)
            bounded['loop'] = False
            if not self._queue_command('action', {'turn_id': action_id, 'action': bounded,
                                                   'ttl_ms': action['duration_ms'] + 1000}):
                raise RuntimeError('cloud_action_queue_full')
            return {'ok': True, 'seq': self._seq, 'action_id': action_id}

    def cloud_action_stop(self, scope, reason='cloud_action_cancelled'):
        with self._lock:
            if scope is None or self.cloud_action_scope() != scope:
                return False
            self._advance_epoch_locked()
            self._send_stop_locked(reason)
            return True

    def stop(self, reason: str = "http_stop", *, disable: bool = False,
             require_lease: bool = False, lease_id: Any = None) -> dict:
        voice = self._voice_controller
        if voice is not None and not voice.block_and_cancel():
            voice.unblock()
            raise ValueError("voice cancellation is still in progress")
        with self._mode_lock if disable else nullcontext():
            try:
                with self._lock:
                    if disable and self._ota_maintenance:
                        raise ValueError("device maintenance is in progress")
                    if require_lease and self._manual["enabled"] and (
                            not isinstance(lease_id, str) or not lease_id or lease_id != self._lease_id):
                        raise ValueError("manual lease mismatch")
                    self._manual.update(armed=False, arm_pending=False, estop=True, reason=reason, error=None)
                    self._reset_manual_diag_segment_locked()
                    self._armed_ack_at = None
                    self._advance_epoch_locked()
                    self._diag_event_locked("stop", epoch=self._epoch)
                    if disable:
                        self._manual["enabled"] = False
                        self._lease_id = None
                        self._queue_command("mode", {"manual": False, "armed": False, "voice_enabled": True})
                    self._send_stop_locked(reason)
                if disable and self.runtime is not None:
                    self.runtime.exit_manual_mode()
                return self.status()
            finally:
                if voice is not None:
                    voice.unblock()

    def on_runtime_event(self, event: dict) -> None:
        kind = event.get("type")
        if kind in ("stop", "manual_mode.enter"):
            reason = "manual_mode_entry" if kind == "manual_mode.enter" else "runtime_stop"
            with self._lock:
                self._manual.update(armed=False, arm_pending=False, estop=True, reason=reason, error=None)
                self._reset_manual_diag_segment_locked()
                self._armed_ack_at = None
                self._advance_epoch_locked()
                self._diag_event_locked("stop", epoch=self._epoch)
                self._send_stop_locked(reason)
            return
        if kind == "turn.cancelled":
            turn_id = event.get("turn_id")
            if not turn_id or (self.runtime is not None and self.runtime.turn_status(turn_id) != "cancelled"):
                return
            with self._lock:
                if (self._pending_voice_action is not None and
                        self._pending_voice_action.get("turn_id") == turn_id):
                    only_deferred_action = True
                else:
                    only_deferred_action = False
                queued_actions = []
                with self._out.mutex:
                    queued_snapshot = list(self._out.queue)
                    queued_actions = [entry for entry in self._out.queue
                                      if entry.get("op") == "action" and
                                      (entry.get("payload") or {}).get("turn_id") == turn_id]
                sent_actions = [(command_id, command) for command_id, command in self._sent_commands.items()
                                if command.get("op") == "action" and
                                (command.get("payload") or {}).get("turn_id") == turn_id]
                if only_deferred_action:
                    self._finish_pending_voice_action_locked("dropped")
                    if not queued_actions and not sent_actions:
                        return
                if not queued_actions and not sent_actions:
                    return
                target_seq = max([entry.get("seq", 0) for entry in queued_actions] +
                                 [command.get("seq", 0) for _, command in sent_actions])
                newer_action = any(
                    entry.get("op") == "action" and (entry.get("payload") or {}).get("turn_id") != turn_id and
                    entry.get("seq", 0) > target_seq
                    for entry in queued_snapshot
                )
                newer_action = newer_action or any(
                    command.get("op") == "action" and (command.get("payload") or {}).get("turn_id") != turn_id and
                    command.get("seq", 0) > target_seq
                    for _, command in self._sent_commands.items()
                )
                newer_action = newer_action or (
                    self._last_action_seq is not None and self._last_action_seq > target_seq and
                    self._last_action_turn_id != turn_id
                )
                with self._out.mutex:
                    kept = [entry for entry in self._out.queue
                            if not (entry.get("op") == "action" and
                                    (entry.get("payload") or {}).get("turn_id") == turn_id)]
                    if len(kept) != len(self._out.queue):
                        self._out.queue.clear()
                        self._out.queue.extend(kept)
                        self._out.not_full.notify_all()
                for command_id, _command in sent_actions:
                    self._sent_commands.pop(command_id, None)
                # A newer action has superseded this turn; its cancellation
                # must not stop or flush that newer command.
                if not newer_action:
                    self._advance_epoch_locked()
                    self._queue_command("stop", {"reason": "turn_cancelled"})
            return
        if kind == "eyes.selected":
            data = event.get("data") or {}
            name = data.get("name")
            turn_id = event.get("turn_id")
            state = self.runtime.turn_status(turn_id) if self.runtime is not None and turn_id else None
            if not isinstance(name, str) or name not in EYE_GROUPS or not turn_id or state in ("cancelled", "error"):
                return
            with self._lock:
                if (self._manual["enabled"] or self._provisioning or self._ota_maintenance or
                        not self._device.get("connected") or
                        "eyes_v1" not in (self._device.get("capabilities") or [])):
                    return
                if self._queue_command("eyes", {"name": name, "duration_ms": 60000, "ttl_ms": 1000, "turn_id": turn_id}):
                    self._device["eyes"] = {"name": name, "turn_id": turn_id, "status": "queued", "seq": self._seq,
                        "connection_generation": self._diag_connection_generation}
            return
        # action.complete is a runtime task event, never an execution ACK.
        if kind not in ("action.ready", "reply.done"):
            return
        turn_id = event.get("turn_id")
        turn_status = self.runtime.turn_status(turn_id) if (self.runtime is not None and turn_id) else None
        dispatch_notice = None
        with self._lock:
            if self._manual["enabled"] or self._provisioning or self._ota_maintenance or not self._device.get("connected"):
                return
            if not turn_id or turn_status in ("cancelled", "error"):
                return
            data = event.get("data") or {}
            result = data.get("result", data) if isinstance(data, dict) else {}
            package = result.get("package", {}) if isinstance(result, dict) else {}
            action = (package or {}).get("action") if isinstance(package, dict) else None
            is_action_ready = event.get("type") == "action.ready"
            if is_action_ready and isinstance(data, dict): action = data.get("action") or action
            if not isinstance(action, dict) or turn_id in self._sent_actions: return
            if self._pending_voice_action is not None:
                # The one retry slot is FIFO by admission: a later turn cannot
                # overtake the explicitly rejected older action.
                self._sent_actions.add(turn_id)
                self._diag_event_locked("action_drop", epoch=self._epoch, error_class="busy_retry_slot_full")
                return
            # Bound hardware work: reject looping and oversized/long trajectories.
            duration = action.get("duration_ms")
            frames = action.get("keyframes")
            if isinstance(duration, bool) or not isinstance(duration, int) or not 0 < duration <= 10000:
                return
            if not isinstance(frames, list) or not 1 <= len(frames) <= 32: return
            bounded_action = _map_ai_action_angles(action)
            bounded_action["loop"] = False
            payload = {"turn_id": turn_id, "action": bounded_action, "ttl_ms": duration + 1000}
            if self._queue_command("action", payload):
                self._sent_actions.add(turn_id)
                self._last_action_seq = self._seq
                self._last_action_turn_id = turn_id
                dispatch_notice = {"stage": "queued", "action": bounded_action,
                    "seq": self._seq, "epoch": self._epoch,
                    "connection_generation": self._diag_connection_generation}
                # Trial voice turns need a handoff slot even when the first
                # command is accepted immediately. Otherwise Voice can observe
                # "no_pending" after TTS and start the next capture while this
                # accepted action is still using the device. The exact first
                # command identity is tracked, so only an explicit busy ACK can
                # schedule a retry; missing ACKs remain fenced by timeout.
                if is_action_ready and isinstance(data, dict) and data.get("voice_handoff_required") is True:
                    now = time.monotonic()
                    self._pending_voice_action = {
                        "turn_id": turn_id, "payload": payload,
                        "session_id": self._device.get("session_id"),
                        "connection_generation": self._diag_connection_generation,
                        "epoch": self._epoch,
                        "deadline": now + ACTION_BUSY_RETRY_WINDOW_SEC,
                        "attempts": 1, "attempt_seq": self._seq,
                        "last_send_at": now, "next_queue_at": now,
                        "awaiting_ack": True, "accepted": False,
                        "phase": "awaiting_terminal", "voice_handoff_required": True,
                        "voice_concurrent": data.get("voice_concurrent") is True,
                    }
                    self._action_handoff_condition.notify_all()
                if len(self._sent_actions) > 512: self._sent_actions.clear(); self._sent_actions.add(turn_id)
            else:
                dispatch_notice = {"stage": "send_error", "error": "queue_full"}
        if dispatch_notice is not None:
            self._emit_action_detail("action.dispatch", turn_id, dispatch_notice)

    @staticmethod
    def _number(value: Any, name: str, low: float, high: float) -> float:
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
            raise ValueError(f"{name} must be finite numeric")
        return max(low, min(high, float(value)))

    def _next_command(self, op: str, payload: dict) -> dict:
        self._seq += 1
        return {"type": "device.command", "proto": 1, "session_id": self._device.get("session_id"),
                "command_id": uuid.uuid4().hex, "seq": self._seq, "epoch": self._epoch, "op": op, "payload": payload}

    def _queue_command(self, op: str, payload: dict) -> bool:
        now = time.monotonic()
        item = self._next_command(op, payload)
        item["_enqueued_mono"] = now
        if op == "action":
            wire_item = {key: value for key, value in item.items() if key != "_enqueued_mono"}
            if len(json.dumps(wire_item, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) > 8192:
                self._diag_event_locked("command_drop", seq=item.get("seq"), epoch=item.get("epoch"), error_class="oversize")
                return False
        # Coalesce queued controls to the newest frame and put epoch/stop
        # barriers ahead of any frame that belongs to the old epoch.
        queued = []
        while True:
            try: queued.append(self._out.get_nowait())
            except queue.Empty: break
        fresh = []
        for entry in queued:
            ttl_ms = (entry.get("payload") or {}).get("ttl_ms")
            expired = (entry.get("op") in ("manual", "action") and
                       isinstance(ttl_ms, (int, float)) and
                       now - entry.get("_enqueued_mono", now) > ttl_ms / 1000)
            if expired:
                if entry.get("op") == "manual":
                    self._diag_expired_manual_count += 1
                    enqueue_age_ms = max(0.0, (now - entry.get("_enqueued_mono", now)) * 1000)
                    self._diag_last_enqueue_age_ms = round(enqueue_age_ms, 1)
                    self._diag_max_enqueue_age_ms = round(max(enqueue_age_ms, self._diag_max_enqueue_age_ms or 0.0), 1)
                    self._diag_event_locked("manual_expired", seq=entry.get("seq"), epoch=entry.get("epoch"))
                continue
            fresh.append(entry)
        queued = fresh
        if op == "manual":
            # Arm request is a mode barrier and must survive regular-frame coalescing.
            queued = [entry for entry in queued if entry.get("op") != "manual" or (entry.get("payload") or {}).get("arm") is True]
        elif op == "mode":
            queued = []
        elif op == "stop":
            queued = [entry for entry in queued if entry.get("op") == "mode"][-1:]
        for entry in queued:
            try: self._out.put_nowait(entry)
            except queue.Full: break
        try: self._out.put_nowait(item)
        except queue.Full:
            self._diag_event_locked("command_drop", seq=item.get("seq"), epoch=item.get("epoch"), error_class=op)
            return False
        return True

    def _send_stop_locked(self, reason: str) -> None:
        self._queue_command("stop", {"reason": reason})

    def _lock_manual_locked(self, reason: str, error: str) -> None:
        """Fail closed for a current-session manual command/telemetry fault."""
        self._manual.update(armed=False, arm_pending=False, estop=True, reason=reason, error=error[:160])
        self._reset_manual_diag_segment_locked()
        self._armed_ack_at = None
        self._armed_ack_epoch = None
        self._armed_ack_seq = None
        self._advance_epoch_locked()
        safe_error = error if error in ("manual_watchdog", "manual_error", "device reported disarmed") else "device_error"
        self._diag_event_locked("manual_lock", epoch=self._epoch, error_class=safe_error)
        self._queue_command("mode", {"manual": True, "armed": False, "voice_enabled": False})
        self._send_stop_locked(reason)

    def _watchdog(self) -> None:
        while not self._closed.wait(0.05):
            stale_clients = []
            with self._lock:
                arm_wait = self._arm_wait
                if arm_wait is not None and time.monotonic() >= arm_wait.get("deadline", 0):
                    timeout_reason = "device_ready_timeout" if arm_wait.get("stage") == "waiting_device_ready" else "arm_ack_timeout"
                    self._lock_manual_locked(timeout_reason, "device did not complete manual readiness and arm within 5 seconds")
                if self._manual["enabled"] and (self._manual["armed"] or self._manual["arm_pending"]) and time.monotonic() - self._lease_last > self.lease_sec:
                    self._manual.update(armed=False, arm_pending=False, estop=True, reason="lease_timeout", error=None)
                    self._reset_manual_diag_segment_locked()
                    self._armed_ack_at = None
                    self._advance_epoch_locked()
                    self._diag_event_locked("lease_watchdog", epoch=self._epoch)
                    self._send_stop_locked("lease_timeout")
                if self._device.get("connected") and time.monotonic() - self._device.get("last_seen", 0) > self.device_timeout_sec:
                    self._device.update(connected=False, last_error="device status timeout")
                    self._manual.update(armed=False, arm_pending=False, estop=True, reason="device_timeout", error="device status timeout")
                    self._reset_manual_diag_segment_locked()
                    self._armed_ack_at = None
                    self._advance_epoch_locked()
                    self._diag_device_watchdog_count = min(_U32_MAX, self._diag_device_watchdog_count + 1)
                    self._diag_event_locked("device_watchdog", epoch=self._epoch)
                    self._send_stop_locked("device_timeout")
                    stale_clients = list(self._clients)
                self._try_queue_pending_voice_action_locked()
            for client in stale_clients:
                _interrupt_ws(client)

    def _serve(self) -> None:
        try:
            from websockets.sync.server import serve
        except Exception as exc:
            with self._lock:
                self._device["last_error"] = f"WebSocket server unavailable: {type(exc).__name__}"
            return
        try:
            with serve(self._handler, self.host, self.port, ping_interval=10, ping_timeout=5, max_size=65536) as server:
                self._server = server
                server.serve_forever()
        except Exception as exc:
            # Keep only bounded bind/transport diagnostics; never retain frame contents.
            with self._lock:
                self._device["last_error"] = f"{type(exc).__name__}: {str(exc)[:120]}"
            return

    def _send_session_commands(self, ws: Any, session: str, connection_generation: int,
                               outbox: queue.Queue, stop_event: threading.Event) -> None:
        """Send one queued command at a time while the handler independently receives frames."""
        while not self._closed.is_set() and not stop_event.is_set():
            try:
                command = outbox.get(timeout=0.05)
            except queue.Empty:
                continue

            sent = dict(command)
            queued_at = sent.pop("_enqueued_mono", time.monotonic())
            ttl_ms = (sent.get("payload") or {}).get("ttl_ms")
            if (sent.get("op") in ("manual", "action", "eyes") and isinstance(ttl_ms, (int, float))
                    and time.monotonic() - queued_at >= ttl_ms / 1000):
                if sent.get("op") == "manual":
                    with self._lock:
                        if self._diag_connection_generation == connection_generation:
                            self._diag_expired_manual_count += 1
                            age_ms = max(0.0, (time.monotonic() - queued_at) * 1000)
                            self._diag_last_enqueue_age_ms = round(age_ms, 1)
                            self._diag_max_enqueue_age_ms = round(max(age_ms, self._diag_max_enqueue_age_ms or 0.0), 1)
                            self._diag_event_locked("manual_expired", seq=sent.get("seq"), epoch=sent.get("epoch"))
                continue

            # Queue entries belong to exactly one connection generation. Drop
            # stale epochs before I/O so a delayed sender can't replay old work.
            with self._lock:
                if (self._diag_connection_generation != connection_generation
                        or self._device.get("session_id") != session
                        or not self._device.get("connected")
                        or sent.get("session_id") != session
                        or sent.get("epoch") != self._epoch):
                    continue
                command_id = sent.get("command_id")
                if command_id:
                    self._sent_commands[command_id] = {"seq": sent.get("seq"), "epoch": sent.get("epoch"),
                                                        "op": sent.get("op"), "payload": sent.get("payload"),
                                                        "sent_at": time.monotonic()}
                    if len(self._sent_commands) > 512:
                        self._sent_commands.pop(next(iter(self._sent_commands)))

            send_started = time.monotonic()
            send_error = None
            try:
                ws.send(json.dumps(sent, separators=(",", ":")))
            except Exception as exc:
                send_error = exc
            send_error_details = _ws_exception_diagnostics(send_error) if send_error is not None else None
            send_finished = time.monotonic()
            with self._lock:
                if self._diag_connection_generation != connection_generation:
                    stop_event.set()
                    return
                duration_ms = max(0.0, (send_finished - send_started) * 1000)
                enqueue_age_ms = max(0.0, (send_finished - queued_at) * 1000)
                self._diag_last_ws_send_duration_ms = round(duration_ms, 1)
                self._diag_max_ws_send_duration_ms = round(max(duration_ms, self._diag_max_ws_send_duration_ms or 0.0), 1)
                self._diag_last_enqueue_age_ms = round(enqueue_age_ms, 1)
                self._diag_max_enqueue_age_ms = round(max(enqueue_age_ms, self._diag_max_enqueue_age_ms or 0.0), 1)
                if duration_ms > 100:
                    self._diag_event_locked("ws_send_slow", seq=sent.get("seq"), epoch=sent.get("epoch"),
                                            error_class=send_error_details["error_kind"] if send_error_details else None)
                if send_error_details is not None:
                    # ws_error_count counts both receive and send error events.
                    self._diag_ws_error_count = min(_U32_MAX, self._diag_ws_error_count + 1)
                    self._diag_event_locked("ws_send_error", seq=sent.get("seq"), epoch=sent.get("epoch"),
                                            error_class=send_error_details["error_kind"],
                                            close_reason=send_error_details["close_reason"],
                                            received_close_code=send_error_details.get("received_close_code"),
                                            sent_close_code=send_error_details.get("sent_close_code"))
                if (send_error is None and sent.get("op") == "manual"
                        and not (sent.get("payload") or {}).get("arm") and self._diag_segment_active):
                    if self._diag_ws_manual_last_at is not None:
                        gap_ms = max(0.0, (send_finished - self._diag_ws_manual_last_at) * 1000)
                        self._diag_last_ws_manual_gap_ms = round(gap_ms, 1)
                        self._diag_max_ws_manual_gap_ms = round(max(gap_ms, self._diag_max_ws_manual_gap_ms or 0.0), 1)
                        if gap_ms > 150:
                            self._diag_event_locked("ws_manual_gap", seq=sent.get("seq"), epoch=sent.get("epoch"))
                    self._diag_ws_manual_last_at = send_finished
                if command_id and send_error is not None and self._device.get("session_id") == session:
                    self._sent_commands.pop(command_id, None)
            if sent.get("op") == "action":
                payload = sent.get("payload") or {}
                self._emit_action_detail("action.dispatch", payload.get("turn_id"), {
                    "stage": "sent" if send_error is None else "send_error",
                    "action": payload.get("action"), "seq": sent.get("seq"),
                    "epoch": sent.get("epoch"), "connection_generation": connection_generation,
                    "send_ms": round(max(0.0, (send_finished - send_started) * 1000), 2),
                    "error": "none" if send_error is None else "send_failed"})
            if send_error is not None:
                stop_event.set()
                _interrupt_ws(ws)
                return

    def _handler(self, ws: Any) -> None:
        with self._lock:
            if self._clients: return
            self._clients.add(ws)
        session = None
        sender_stop: threading.Event | None = None
        sender: threading.Thread | None = None
        outbox: queue.Queue | None = None
        connection_generation = 0
        try:
            first = json.loads(ws.recv(timeout=5))
            if not isinstance(first, dict) or first.get("type") != "hello" or first.get("proto") != 1:
                return
            session = uuid.uuid4().hex
            with self._lock:
                # Replacing the queue prevents an old blocked sender from
                # consuming commands that belong to a later connection.
                outbox = queue.Queue(maxsize=64)
                self._out = outbox
                capabilities = first.get("capabilities")
                if not isinstance(capabilities, list): capabilities = []
                capabilities = [str(x)[:40] for x in capabilities if x in (
                    "manual", "action", "debug_display", "eyes_v1", "ota", "voice", "camera",
                    "camera_rtc", "auto_capture", "wake_word", "camera_audio_concurrent", "ble_iot_v1",
                    # 独立模式新增的三项。漏在这里的后果不是"少一个字段"，
                    # 而是 set_run_mode 判定固件太旧、不下发凭据也不推人设。
                    "run_mode_v1", "cloud_config_v1", "persona_v1")]
                self._sent_commands.clear()
                self._device.pop("eyes", None)
                self._last_action_seq = None
                self._last_action_turn_id = None
                self._diag_connection_generation += 1
                connection_generation = self._diag_connection_generation
                self._voice_request_ids.clear()
                self._reset_manual_diag_segment_locked()
                self._diag_last_ack_at = None
                self._diag_last_status_at = None
                self._device.update(connected=True, device_id=str(first.get("device_id") or "")[:80],
                                    session_id=session, last_seen=time.monotonic(), last_error=None, last_ack=None, telemetry=None,
                                    capabilities=sorted(set(capabilities + ["audio_pcm:false"])))
                self._ota_ready_session = None
                manual_enabled = bool(self._manual.get("enabled"))
                self._manual.update(armed=False, arm_pending=False, estop=True, reason="new_session", error=None)
                self._armed_ack_at = None
                self._advance_epoch_locked()
                self._seq = 0
                self._diag_event_locked("connect", epoch=self._epoch)
                ready = {"type": "ready", "proto": 1, "session_id": session,
                         "epoch": self._epoch, "watchdog_ms": 500}
            # Never hold the state lock across network I/O.
            ws.send(json.dumps(ready, separators=(",", ":")))
            rtc_receiver = self._rtc_camera_receiver
            if rtc_receiver is not None:
                try:
                    rtc_receiver.on_link_session(session, connection_generation)
                except Exception:
                    pass
            with self._lock:
                if self._device.get("session_id") == session and self._device.get("connected"):
                    self._ota_ready_session = session
                self._queue_command("mode", {"manual": manual_enabled, "armed": False, "voice_enabled": not manual_enabled})
                self._send_stop_locked("new_session")
            coordinator = self._idle_coordinator
            if coordinator is not None:
                coordinator.notify_state("device_connected")
            sender_stop = threading.Event()
            sender = threading.Thread(
                target=self._send_session_commands,
                args=(ws, session, connection_generation, outbox, sender_stop),
                name=f"device-ws-send-{connection_generation}", daemon=True,
            )
            sender.start()
            while not self._closed.is_set():
                try:
                    raw = ws.recv(timeout=0.02)
                    if raw is not None:
                        self._handle_device_message(json.loads(raw), session=session,
                                                    connection_generation=connection_generation)
                except TimeoutError:
                    pass
        except Exception as exc:
            # Keep only fixed classes and numeric close codes; never retain remote reason text.
            details = _ws_exception_diagnostics(exc)
            with self._lock:
                if session and self._device.get("session_id") == session:
                    self._diag_ws_error_count = min(_U32_MAX, self._diag_ws_error_count + 1)
                    self._diag_last_ws_error_kind = details["error_kind"]
                    self._diag_last_ws_close_reason = details["close_reason"]
                    self._diag_last_ws_received_close_code = details.get("received_close_code")
                    self._diag_last_ws_sent_close_code = details.get("sent_close_code")
                    self._device["last_error"] = f"WebSocket client error: {details['error_kind']}"
                    self._diag_event_locked(
                        "ws_error", epoch=self._epoch, error_class=details["error_kind"],
                        close_reason=details["close_reason"],
                        received_close_code=details.get("received_close_code"),
                        sent_close_code=details.get("sent_close_code"))
        finally:
            coordinator = self._idle_coordinator
            admission = coordinator.activity_start("device_disconnected") if coordinator is not None else None
            if sender_stop is not None:
                sender_stop.set()
            # Shutdown the underlying socket first; this unblocks a sender stuck
            # in a write before we join it, without holding the state lock.
            _interrupt_ws(ws)
            if sender is not None and sender.is_alive():
                sender.join(timeout=1.0)
            disconnected_voice = None
            disconnected_rtc = False
            with self._lock:
                self._clients.discard(ws)
                if session and self._device.get("session_id") == session:
                    self._diag_ws_disconnect_count = min(_U32_MAX, self._diag_ws_disconnect_count + 1)
                    self._ota_ready_session = None
                    self._device.update(connected=False, telemetry=self._device.get("telemetry"))
                    self._manual.update(armed=False, arm_pending=False, estop=True, reason="ws_disconnected", error=None)
                    self._reset_manual_diag_segment_locked()
                    self._armed_ack_at = None
                    self._advance_epoch_locked()
                    self._diag_event_locked("disconnect", epoch=self._epoch)
                    self._send_stop_locked("ws_disconnected")
                    disconnected_voice = self._voice_controller
                    disconnected_rtc = True
            if disconnected_voice is not None:
                try:
                    if _accepts_keyword(disconnected_voice.on_link_disconnected,
                                        "connection_generation"):
                        # Name the connection that died: a reconnect may already
                        # own the device, and its session must survive.
                        disconnected_voice.on_link_disconnected(
                            connection_generation=connection_generation,
                            session_id=session)
                    else:
                        disconnected_voice.on_link_disconnected()
                except Exception: pass
            if disconnected_rtc:
                rtc_receiver = self._rtc_camera_receiver
                if rtc_receiver is not None:
                    try:
                        rtc_receiver.on_link_session(None, None)
                    except Exception:
                        pass
            if coordinator is not None:
                coordinator.activity_end(admission, "device_disconnected")

    def _handle_device_message(self, msg: Any, *, session: str | None = None,
                               connection_generation: int | None = None) -> None:
        if not isinstance(msg, dict) or msg.get("proto") != 1: return
        typ = msg.get("type")
        if typ == "iot.message":
            with self._lock:
                controller=getattr(self,"_iot_controller",None)
                valid=(type(msg.get("proto")) is int and self._device.get("connected") and
                       self._device.get("session_id")==session and
                       self._diag_connection_generation==connection_generation and
                       "ble_iot_v1" in (self._device.get("capabilities") or []))
            if valid and controller is not None:
                controller.enqueue_wire(msg,(session,connection_generation))
            return
        if typ == "camera.rtc.signal":
            if type(msg.get("proto")) is not int:
                return
            signal = msg.get("signal")
            if not isinstance(signal, dict):
                return
            negotiation_id = msg.get("negotiation_id")
            if (not isinstance(negotiation_id, str) or len(negotiation_id) != 32 or
                    any(ch not in "0123456789abcdef" for ch in negotiation_id)):
                return
            kind = signal.get("type")
            if kind not in ("answer", "candidate", "close"):
                return
            if kind == "answer":
                if not isinstance(signal.get("sdp"), str) or len(signal["sdp"].encode("utf-8")) > 2047:
                    return
            elif kind == "candidate":
                candidate = signal.get("candidate")
                mid = signal.get("sdpMid")
                index = signal.get("sdpMLineIndex")
                if (not isinstance(candidate, str) or not candidate or len(candidate) > 1024 or
                        (mid is not None and (not isinstance(mid, str) or len(mid) > 32)) or
                        (index is not None and (isinstance(index, bool) or not isinstance(index, int) or
                                                not 0 <= index <= 16))):
                    return
            try:
                signal_size = len(json.dumps(signal, separators=(",", ":")).encode("utf-8"))
            except Exception:
                return
            if signal_size > 2047:
                return
            with self._lock:
                current = self._device
                receiver = self._rtc_camera_receiver
                if (receiver is None or not current.get("connected") or
                        "camera_rtc" not in (current.get("capabilities") or []) or
                        current.get("session_id") != session or
                        connection_generation != self._diag_connection_generation or
                        self._manual.get("enabled") or self._manual.get("arm_pending") or
                        self._provisioning or self._ota_maintenance):
                    return
            try:
                receiver.on_device_signal(session, connection_generation,
                                          negotiation_id, signal)
            except Exception:
                pass
            return
        if typ == "voice.request":
            if isinstance(msg.get("proto"), bool) or not isinstance(msg.get("proto"), int): return
            request_id = msg.get("request_id")
            action = msg.get("action")
            # Firmware's optional explicit-cancel flag: accept a real boolean
            # only. Anything else is treated as absent, so a malformed value can
            # never be read as "cancel".
            local_cancel_requested = _coerce_bool_flag(msg.get("local_cancel_requested"))
            callback = None
            with self._lock:
                device = self._device
                if (isinstance(request_id, str) and 1 <= len(request_id) <= 80 and
                        action in ("toggle", "wake") and device.get("connected") and
                        ("voice" in (device.get("capabilities") or []) if action == "toggle" else
                         "wake_word" in (device.get("capabilities") or [])) and
                        (session is None or (device.get("session_id") == session and
                         connection_generation == self._diag_connection_generation)) and
                        not self._manual.get("enabled") and not self._manual.get("arm_pending") and
                        not self._provisioning and not self._ota_maintenance and
                        request_id not in self._voice_request_ids):
                    self._voice_request_ids.append(request_id)
                    callback = self._voice_controller
            if callback is not None:
                try:
                    if _accepts_keyword(callback.on_device_request, "local_cancel_requested"):
                        callback.on_device_request(
                            request_id, action, session_id=session,
                            connection_generation=connection_generation,
                            local_cancel_requested=local_cancel_requested)
                    else:
                        # Legacy controller without the optional keyword.
                        callback.on_device_request(
                            request_id, action, session_id=session,
                            connection_generation=connection_generation)
                except Exception:
                    pass
            return
        if typ not in ("device.status", "device.ack"): return
        action_notice = None
        with self._lock:
            received_at = time.monotonic()
            self._device["last_seen"] = received_at
            self._device["connected"] = True
            if typ == "device.status":
                self._diag_last_status_at = received_at
                # Store bounded known telemetry only; never trust arbitrary device fields.
                telemetry: dict[str, Any] = {}
                for key, limit in (("device_id", 80), ("boot_id", 80), ("mode", 16), ("ip", 64),
                                   ("run_mode", 16),
                                   ("cloud_fp", 16),
                                   ("last_error", 160), ("action_turn_id", 80),
                                   ("action_status", 32), ("action_error", 160)):
                    value = msg.get(key)
                    if isinstance(value, str): telemetry[key] = value[:limit]
                # 独立模式是否具备云端凭据：设备只报布尔值，不报任何凭据内容。
                if isinstance(msg.get("cloud_ready"), bool):
                    telemetry["cloud_ready"] = msg["cloud_ready"]
                radio=msg.get("iot_ble")
                if isinstance(radio,dict):
                    safe={}
                    state=radio.get('state')
                    if state in ('idle','iot_ready','iot_low_memory','iot_radio_error','iot_init_port','iot_init_services','iot_init_host','iot_recovery_only','receiving','switching','connecting','connected','failed_restored','save_failed','invalid_config','radio_error'):safe['state']=state
                    for key in ('active','connected'):
                        if type(radio.get(key)) is bool:safe[key]=radio[key]
                    for key in ('internal_free','largest'):
                        if type(radio.get(key)) is int and 0<=radio[key]<=2000000:safe[key]=radio[key]
                    telemetry['iot_ble']=safe
                provisioning_id = msg.get("provisioning_id")
                provisioning_state = msg.get("provisioning_state")
                if (isinstance(provisioning_id, str) and
                        re.fullmatch(r"[0-9a-f]{32}", provisioning_id) and
                        provisioning_state in ("idle", "receiving", "switching", "connecting",
                                               "connected", "failed_restored", "save_failed",
                                               "invalid_config", "radio_error")):
                    telemetry["provisioning_id"] = provisioning_id
                    telemetry["provisioning_state"] = provisioning_state
                for key in ("uptime_ms", "wifi_rssi", "epoch", "last_seq", "watchdog_ms"):
                    value = msg.get(key)
                    if isinstance(value, int) and not isinstance(value, bool): telemetry[key] = value
                for key in ("action_active", "control_busy", "head_hold_active"):
                    value = msg.get(key)
                    if isinstance(value, bool): telemetry[key] = value
                net_diagnostics = msg.get("net_diagnostics")
                if isinstance(net_diagnostics, dict):
                    safe_net_diagnostics = {}
                    for key in ("manual_rx_count", "last_manual_rx_gap_ms", "max_manual_rx_gap_ms",
                                "max_manual_submit_us", "max_ws_tx_us", "tx_queue_drop_count"):
                        value = net_diagnostics.get(key)
                        if isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= 0xFFFFFFFF:
                            safe_net_diagnostics[key] = value
                    transport = net_diagnostics.get("transport")
                    # ESP compact transport contract: fixed order, uint32 values;
                    # Wi-Fi/WS close codes are uint16 and ESP error type is 0..4.
                    if isinstance(transport, list) and len(transport) == len(_ESP_TRANSPORT_DIAG_FIELDS):
                        safe_transport = [
                            _bounded_uint(value, maximum)
                            for value, maximum in zip(transport, _ESP_TRANSPORT_DIAG_MAXIMA)
                        ]
                        if all(value is not None for value in safe_transport):
                            safe_net_diagnostics["transport"] = dict(
                                zip(_ESP_TRANSPORT_DIAG_FIELDS, safe_transport))
                    if safe_net_diagnostics:
                        telemetry["net_diagnostics"] = safe_net_diagnostics
                wake_diagnostics = msg.get("wake_diagnostics")
                if isinstance(wake_diagnostics, dict):
                    safe_wake = {}
                    for key in ("ready", "commands_registered"):
                        if isinstance(wake_diagnostics.get(key), bool):
                            safe_wake[key] = wake_diagnostics[key]
                    for key, allowed in (
                        ("backend", ("multinet", "wakenet")),
                        ("phrase", ("xiao di xiao di", "legacy")),
                        ("candidate_source", ("none", "detected", "timeout")),
                        ("syllable_source", ("none", "raw", "string")),
                        ("owner_state", ("starting", "listening", "gate_closed", "voice_busy",
                                          "paused_for_capture", "held_after_wake", "rtc_lease",
                                          "audio_error")),
                    ):
                        value = wake_diagnostics.get(key)
                        if isinstance(value, str) and value in allowed:
                            safe_wake[key] = value
                    for key in ("init_result", "commands_count", "peak_5s", "mean_abs_5s",
                                "chunks_5s", "detect_5s", "detect_total", "timeouts", "cleans",
                                "frame_rms", "frame_rms_max", "last_detect_us", "detect_total_us",
                                "audio_ms", "elapsed_ms", "detect_load_permille", "candidate_num",
                                "result_text_len", "target_syllable_mask", "last_detected_count",
                                "last_detected_uptime_ms", "last_detected_num"):
                        value = wake_diagnostics.get(key)
                        u32 = {"init_result", "commands_count", "peak_5s", "mean_abs_5s",
                               "chunks_5s", "detect_5s", "frame_rms", "frame_rms_max",
                               "last_detect_us", "detect_load_permille", "candidate_num",
                               "result_text_len", "target_syllable_mask", "last_detected_num"}
                        upper = 0xFFFFFFFF if key in u32 else 0xFFFFFFFFFFFFFFFF
                        lower = -0xFFFFFFFF if key == "init_result" else 0
                        if key == "candidate_num": upper = 5
                        elif key == "result_text_len": upper = 256
                        elif key == "target_syllable_mask": upper = 15
                        elif key == "last_detected_num": upper = 5
                        if isinstance(value, int) and not isinstance(value, bool) and lower <= value <= upper:
                            safe_wake[key] = value
                    candidate_id = wake_diagnostics.get("candidate_id")
                    if isinstance(candidate_id, int) and not isinstance(candidate_id, bool) and -1 <= candidate_id <= 32767:
                        safe_wake["candidate_id"] = candidate_id
                    candidate_phrase_id = wake_diagnostics.get("candidate_phrase_id")
                    if (isinstance(candidate_phrase_id, int) and not isinstance(candidate_phrase_id, bool) and
                            -1 <= candidate_phrase_id <= 399):
                        safe_wake["candidate_phrase_id"] = candidate_phrase_id
                    last_detected_id = wake_diagnostics.get("last_detected_id")
                    if (isinstance(last_detected_id, int) and not isinstance(last_detected_id, bool) and
                            -1 <= last_detected_id <= 32767):
                        safe_wake["last_detected_id"] = last_detected_id
                    last_detected_phrase_id = wake_diagnostics.get("last_detected_phrase_id")
                    if (isinstance(last_detected_phrase_id, int) and
                            not isinstance(last_detected_phrase_id, bool) and
                            -1 <= last_detected_phrase_id <= 399):
                        safe_wake["last_detected_phrase_id"] = last_detected_phrase_id
                    last_detected_probability = wake_diagnostics.get("last_detected_probability")
                    if (isinstance(last_detected_probability, (int, float)) and
                            not isinstance(last_detected_probability, bool) and
                            0.0 <= last_detected_probability <= 1.0 and
                            math.isfinite(float(last_detected_probability))):
                        safe_wake["last_detected_probability"] = float(last_detected_probability)
                    target_sequence_match = wake_diagnostics.get("target_sequence_match")
                    if isinstance(target_sequence_match, bool):
                        safe_wake["target_sequence_match"] = target_sequence_match
                    probability = wake_diagnostics.get("candidate_probability")
                    if (isinstance(probability, (int, float)) and not isinstance(probability, bool) and
                            0.0 <= probability <= 1.0 and math.isfinite(float(probability))):
                        safe_wake["candidate_probability"] = float(probability)
                    if safe_wake:
                        telemetry["wake_diagnostics"] = safe_wake
                for key in ("armed", "estop", "action_active", "manual_ready", "stop_pending"):
                    if isinstance(msg.get(key), bool): telemetry[key] = msg[key]
                for key in ("linear", "turn"):
                    value = msg.get(key)
                    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value)):
                        telemetry[key] = max(-1.0, min(1.0, float(value)))
                joints = msg.get("joints")
                if isinstance(joints, dict):
                    telemetry["joints"] = {name: max(0.0, min(180.0, float(value))) for name, value in joints.items()
                                           if name in JOINTS and isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))}
                self._device["telemetry"] = telemetry
                pending = self._pending_voice_action
                if pending is not None and pending.get("awaiting_ack"):
                    attempt_seq = pending.get("attempt_seq")
                    action_status = telemetry.get("action_status")
                    same_action_seen = (isinstance(attempt_seq, int) and
                                        telemetry.get("epoch") == pending.get("epoch") and
                                        telemetry.get("last_seq", -1) >= attempt_seq and
                                        telemetry.get("action_turn_id") == pending.get("turn_id") and
                                        action_status in ("running", "done", "cancelled", "error"))
                    if same_action_seen:
                        pending["accepted"] = True
                        pending["awaiting_ack"] = False
                        if action_status in ("done", "cancelled", "error") and telemetry.get("action_active") is False:
                            self._finish_pending_voice_action_locked("completed")
                elif pending is not None and pending.get("accepted"):
                    if (telemetry.get("action_turn_id") == pending.get("turn_id") and
                            telemetry.get("action_status") in ("done", "cancelled", "error") and
                            telemetry.get("action_active") is False):
                        self._finish_pending_voice_action_locked("completed")
                self._try_queue_pending_voice_action_locked(received_at)
                self._action_handoff_condition.notify_all()
                arm_wait = self._arm_wait
                if arm_wait is not None:
                    wait_matches = (
                        arm_wait.get("epoch") == self._epoch
                        and arm_wait.get("lease_id") == self._lease_id
                        and arm_wait.get("session_id") == self._device.get("session_id")
                        and arm_wait.get("connection_generation") == self._diag_connection_generation
                    )
                    if not wait_matches:
                        self._arm_wait = None
                    elif received_at >= arm_wait["deadline"]:
                        timeout_reason = "device_ready_timeout" if arm_wait.get("stage") == "waiting_device_ready" else "arm_ack_timeout"
                        self._lock_manual_locked(timeout_reason, "device did not complete manual readiness and arm within 5 seconds")
                    elif (not isinstance(msg.get("manual_ready"), bool)
                          or not isinstance(msg.get("stop_pending"), bool)
                          or not isinstance(msg.get("mode"), str)
                          or not isinstance(msg.get("armed"), bool)
                          or not isinstance(msg.get("estop"), bool)
                          or isinstance(msg.get("epoch"), bool) or not isinstance(msg.get("epoch"), int)
                          or isinstance(msg.get("last_seq"), bool) or not isinstance(msg.get("last_seq"), int)):
                        self._lock_manual_locked(
                            "readiness_unsupported",
                            "device firmware lacks stop readiness status; upgrade the device firmware",
                        )
                    elif (arm_wait.get("stage") == "waiting_device_ready"
                          and msg.get("epoch") == arm_wait.get("epoch")
                          and msg.get("last_seq", -1) >= arm_wait.get("stop_seq", 0)
                          and msg.get("manual_ready") is True
                          and msg.get("stop_pending") is False
                          and msg.get("mode") == "manual"
                          and msg.get("armed") is False
                          and msg.get("estop") is False):
                        if (not self._manual.get("enabled") or not self._manual.get("arm_pending")
                                or self._manual.get("estop")
                                or received_at - self._lease_last > self.lease_sec):
                            self._lock_manual_locked("lease_timeout", "manual lease expired before device readiness")
                        elif self._queue_command("manual", {
                            "linear": 0, "turn": 0, "joints": {},
                            "ttl_ms": int(self.lease_sec * 1000), "arm": True,
                        }):
                            arm_wait["stage"] = "awaiting_arm_ack"
                            arm_wait["arm_seq"] = self._seq
                            self._manual["reason"] = "arming"
                        else:
                            self._lock_manual_locked("arm_queue_error", "unable to queue device arm command")
                # New devices identify status freshness using epoch and last_seq;
                # legacy post-arm state checks retain their previous fallback.
                armed_at = self._armed_ack_at
                status_has_order = isinstance(telemetry.get("epoch"), int) and isinstance(telemetry.get("last_seq"), int)
                if status_has_order:
                    status_is_after_arm = (telemetry.get("epoch") == self._armed_ack_epoch and
                                           telemetry.get("last_seq", -1) >= (self._armed_ack_seq or 0))
                else:
                    status_is_after_arm = (armed_at is not None and time.monotonic() - armed_at >= 1.5)
                if self._manual["armed"] and armed_at is not None and status_is_after_arm:
                    device_error = telemetry.get("last_error")
                    if telemetry.get("armed") is False or device_error:
                        reason = "device_error" if device_error else "device_disarmed"
                        detail = str(device_error or "device reported disarmed")
                        self._lock_manual_locked(reason, detail)
            elif typ == "device.ack":
                command_id = msg.get("command_id")
                expected = self._sent_commands.get(command_id) if isinstance(command_id, str) else None
                if expected is None or (expected.get("seq"), expected.get("epoch")) != (msg.get("seq"), msg.get("epoch")) or msg.get("epoch") != self._epoch:
                    return
                status = msg.get("status")
                if status not in ("accepted", "running", "done", "cancelled", "error"):
                    return
                expected_turn = ((expected.get("payload") or {}).get("turn_id")
                                 if expected.get("op") == "action" else None)
                if expected.get("op") == "eyes":
                    eye_name = (expected.get("payload") or {}).get("name")
                    if eye_name in EYE_GROUPS:
                        error = msg.get("error")
                        self._device["eyes"] = {"name": eye_name, "turn_id": (expected.get("payload") or {}).get("turn_id"), "status": status,
                            "seq": expected.get("seq"), "connection_generation": self._diag_connection_generation,
                            "error": error if isinstance(error, str) and re.fullmatch(r"ESP_ERR_[A-Z0-9_]{1,48}", error) else None}
                pending = self._pending_voice_action
                if expected_turn:
                    action_notice = {"turn_id": expected_turn, "status": status,
                        "seq": msg.get("seq"), "epoch": msg.get("epoch"),
                        "connection_generation": self._diag_connection_generation,
                        "error": msg.get("error") or "none"}
                    matching_pending = bool(pending and pending.get("turn_id") == expected_turn and
                                            pending.get("attempt_seq") == expected.get("seq"))
                    explicit_busy_reject = (status == "error" and msg.get("retryable") is True and
                                            msg.get("error") == "ESP_ERR_NOT_FINISHED")
                    if explicit_busy_reject:
                        if pending is None:
                            payload = dict(expected.get("payload") or {})
                            owner = next((candidate for candidate in self._active_action_voice_playbacks.values()
                                          if candidate.get("turn_id") == expected_turn and
                                          candidate.get("session_id") == self._device.get("session_id") and
                                          candidate.get("connection_generation") == self._diag_connection_generation and
                                          candidate.get("epoch") == self._epoch and
                                          received_at < candidate.get("deadline", 0)), None)
                            expired_owner = next((candidate for candidate in self._active_action_voice_playbacks.values()
                                                  if candidate.get("turn_id") == expected_turn and
                                                  candidate.get("session_id") == self._device.get("session_id") and
                                                  candidate.get("connection_generation") == self._diag_connection_generation and
                                                  candidate.get("epoch") == self._epoch and
                                                  received_at >= candidate.get("deadline", 0)), None)
                            if expired_owner is not None:
                                self._active_action_voice_playbacks.pop(expired_owner.get("owner_id"), None)
                                self._action_voice_playback_outcomes[expected_turn] = {
                                    "turn_id": expected_turn,
                                    "owner_id": expired_owner.get("owner_id"),
                                    "session_id": expired_owner.get("session_id"),
                                    "connection_generation": expired_owner.get("connection_generation"),
                                    "epoch": expired_owner.get("epoch"),
                                    "playback_complete": False,
                                    "ended_at": received_at,
                                    "handoff_deadline": None,
                                }
                                if len(self._action_voice_playback_outcomes) > 512:
                                    self._action_voice_playback_outcomes.pop(
                                        next(iter(self._action_voice_playback_outcomes)))
                                owner = None
                            outcome = self._action_voice_playback_outcomes.get(expected_turn)
                            outcome_matches = bool(outcome and
                                                   outcome.get("session_id") == self._device.get("session_id") and
                                                   outcome.get("connection_generation") == self._diag_connection_generation and
                                                   outcome.get("epoch") == self._epoch)
                            if owner is None and outcome_matches and not outcome.get("playback_complete"):
                                self._diag_event_locked("action_drop", epoch=self._epoch,
                                                        error_class="voice_playback_incomplete")
                                owner = None
                                outcome = None
                                voice_failed = True
                            else:
                                voice_failed = False
                            if (owner is None and outcome_matches and not voice_failed and
                                    (outcome.get("handoff_deadline") is None or
                                     received_at >= outcome.get("handoff_deadline"))):
                                self._diag_event_locked("action_busy_expired", epoch=self._epoch)
                                outcome = None
                            elif outcome is not None and not outcome_matches:
                                outcome = None
                            if voice_failed:
                                pass
                            elif owner is None and outcome_matches and outcome is None:
                                # A completed playback's independent handoff
                                # window expired before its explicit busy ACK.
                                pass
                            else:
                                new_pending = {
                                    "turn_id": expected_turn, "payload": payload,
                                    "session_id": self._device.get("session_id"),
                                    "connection_generation": self._diag_connection_generation,
                                    "epoch": self._epoch,
                                    "deadline": (owner.get("deadline") if owner is not None else
                                                 outcome.get("handoff_deadline") if outcome is not None else
                                                 received_at + ACTION_BUSY_RETRY_WINDOW_SEC),
                                    "attempts": 0, "awaiting_ack": False,
                                    "next_queue_at": received_at + 0.15,
                                }
                                if owner is not None:
                                    new_pending.update(phase="waiting_voice", voice_owner_id=owner.get("owner_id"),
                                                       voice_deadline=owner.get("deadline"))
                                elif outcome is not None:
                                    new_pending.update(phase="handoff", voice_owner_id=None,
                                                       handoff_deadline=outcome.get("handoff_deadline"))
                                self._pending_voice_action = new_pending
                        elif matching_pending:
                            pending["awaiting_ack"] = False
                            pending["accepted"] = False
                            pending["next_queue_at"] = received_at + 0.15
                        self._try_queue_pending_voice_action_locked(received_at)
                    elif matching_pending:
                        if status in ("accepted", "running"):
                            pending["awaiting_ack"] = False
                            pending["accepted"] = True
                            self._action_handoff_condition.notify_all()
                        elif status in ("done", "cancelled"):
                            self._finish_pending_voice_action_locked("completed")
                        elif status == "error":
                            self._finish_pending_voice_action_locked("dropped")
                self._diag_last_ack_at = received_at
                ack = {k: msg.get(k) for k in ("command_id", "seq", "epoch", "status", "error")}
                if isinstance(ack.get("error"), str): ack["error"] = ack["error"][:160]
                self._device["last_ack"] = ack
                if expected.get("op") == "manual" and (expected.get("payload") or {}).get("arm") is True:
                    arm_wait = self._arm_wait
                    if (arm_wait is None or arm_wait.get("stage") != "awaiting_arm_ack"
                            or arm_wait.get("epoch") != expected.get("epoch")
                            or arm_wait.get("arm_seq") != expected.get("seq")):
                        return
                    if received_at >= arm_wait.get("deadline", 0):
                        self._lock_manual_locked("arm_ack_timeout", "device arm acknowledgement exceeded the 5 second limit")
                        return
                    if (not self._manual.get("enabled") or not self._manual.get("arm_pending")
                            or self._manual.get("estop")
                            or received_at - self._lease_last > self.lease_sec):
                        self._lock_manual_locked("lease_timeout", "manual lease expired before device arm acknowledgement")
                        return
                    if status in ("accepted", "running", "done"):
                        self._arm_wait = None
                        self._manual.update(armed=True, arm_pending=False, estop=False, reason="armed", error=None)
                        self._armed_ack_at = received_at
                        self._armed_ack_epoch = expected.get("epoch")
                        self._armed_ack_seq = expected.get("seq")
                        self._diag_segment_active = True
                        self._diag_http_segment_at = received_at
                        self._diag_ws_manual_last_at = received_at
                        self._diag_last_http_gap_ms = None
                        self._diag_last_ws_manual_gap_ms = None
                    elif status in ("cancelled", "error"):
                        self._lock_manual_locked("arm_error" if status == "error" else "arm_cancelled",
                                                 ack.get("error") or status)
                elif (expected.get("op") == "stop"
                      and (expected.get("payload") or {}).get("reason") == "manual_arm_barrier"
                      and status in ("cancelled", "error")):
                    self._lock_manual_locked("device_ready_error", ack.get("error") or status)
                elif expected.get("op") == "manual" and status == "error":
                    self._lock_manual_locked("manual_error", ack.get("error") or status)
                if status in ("done", "cancelled", "error"):
                    self._sent_commands.pop(command_id, None)
                now = time.monotonic()
                for key, command in list(self._sent_commands.items()):
                    if now - command.get("sent_at", now) > 30.0:
                        self._sent_commands.pop(key, None)
        if action_notice is not None:
            self._emit_action_detail("action.device", action_notice.pop("turn_id"), action_notice)
