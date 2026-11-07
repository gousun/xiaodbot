"""Wake-session scoped RTC/camera lifecycle for the isolated trial only."""
from __future__ import annotations
from camera_audio_policy import supports_concurrent, voice_allows_camera

import threading
import time
import uuid
from typing import Any

RTC_LEASE_REFRESH_SEC = 2.0
POLL_SEC = 0.1
_CAMERA_PAUSE_PHASES = {"recording", "synthesizing", "playing"}
CAMERA_LEASE_MS = 15000
_SAFE_DIAGNOSTIC_REASONS = frozenset({
    "session_inactive", "process_close", "session_gate_closed", "identity_changed",
    "lease_start_failed", "lease_refresh_failed", "rtc_start_failed", "rtc_failed",
    "camera_start_failed", "coordinator_error", "manual_stop", "voice",
    "wake_required", "disconnected", "manual", "maintenance", "provisioning",
    "camera_error", "rtc_unavailable", "connection_changed",
})


class WakeCameraLease:
    """Authenticated wake-session lease without creating an RTC peer."""

    def __init__(self, device_link: Any) -> None:
        self.device_link = device_link
        self._lock = threading.RLock()
        self._session: str | None = None
        self._generation: int | None = None
        self._negotiation_id: str | None = None

    @staticmethod
    def _identity(snapshot: dict[str, Any]) -> tuple[str, int] | None:
        session = snapshot.get("session_id")
        generation = snapshot.get("connection_generation")
        if isinstance(session, str) and session and type(generation) is int:
            return session, generation
        return None

    def start(self) -> bool:
        snapshot = self.device_link.rtc_camera_snapshot()
        identity = self._identity(snapshot)
        if (snapshot.get("allowed") is not True or
                snapshot.get("supported") is not True or identity is None):
            return False
        with self._lock:
            if (self._session, self._generation) == identity and self._negotiation_id:
                negotiation_id = self._negotiation_id
            else:
                negotiation_id = uuid.uuid4().hex
                self._session, self._generation = identity
                self._negotiation_id = negotiation_id
        if self.device_link.send_camera_rtc_signal(
                identity[0], identity[1],
                {"type": "lease", "lease_ms": CAMERA_LEASE_MS},
                negotiation_id=negotiation_id):
            return True
        with self._lock:
            if (self._session, self._generation, self._negotiation_id) == (
                    identity[0], identity[1], negotiation_id):
                self._session = self._generation = self._negotiation_id = None
        return False

    def refresh(self) -> bool:
        with self._lock:
            session, generation, negotiation_id = (
                self._session, self._generation, self._negotiation_id)
        if not session or generation is None or not negotiation_id:
            return False
        snapshot = self.device_link.rtc_camera_snapshot()
        if (snapshot.get("allowed") is not True or
                snapshot.get("supported") is not True or
                self._identity(snapshot) != (session, generation)):
            return False
        return self.device_link.send_camera_rtc_signal(
            session, generation, {"type": "lease", "lease_ms": CAMERA_LEASE_MS},
            negotiation_id=negotiation_id)

    def stop(self) -> bool:
        with self._lock:
            session, generation, negotiation_id = (
                self._session, self._generation, self._negotiation_id)
            self._session = self._generation = self._negotiation_id = None
        if not session or generation is None or not negotiation_id:
            return True
        return self.device_link.send_camera_rtc_signal(
            session, generation, {"type": "close"},
            negotiation_id=negotiation_id)


class WakeRtcSessionCoordinator:
    def __init__(self, voice: Any, device_link: Any, camera: Any,
                 rtc_receiver: Any, pipeline: Any, *, transport: str = "rtc",
                 camera_lease: Any = None) -> None:
        if transport not in ("http", "rtc"):
            raise ValueError("transport must be 'http' or 'rtc'")
        self.voice = voice
        self.device_link = device_link
        self.camera = camera
        self.rtc_receiver = rtc_receiver
        self.pipeline = pipeline
        self.transport = transport
        self.camera_lease = (camera_lease if camera_lease is not None else
                             WakeCameraLease(device_link) if transport == "http" else None)
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="wake-rtc-session", daemon=True)
        self._epoch: int | None = None
        self._identity: tuple[str, int] | None = None
        self._attempted = False
        self._suppressed = False
        self._failed = False
        self._last_refresh = 0.0
        self._diag_phase = "idle"
        self._last_reason: str | None = None
        self._diag_epoch: int | None = None
        self._diag_attempted = False
        self._diag_failed = False
        self._diag_suppressed = False
        self._lease_queued = False
        self._camera_start_attempts = 0
        self._camera_start_status: int | None = None
        self._camera_start_reason: str | None = None
        self._diag_updated_at = time.monotonic()

    def status(self) -> dict[str, Any]:
        """Return only fixed, non-identifying lifecycle diagnostics."""
        with self._lock:
            return {
                "phase": self._diag_phase,
                "last_reason": self._last_reason,
                "epoch": self._diag_epoch,
                "attempted": self._diag_attempted,
                "failed": self._diag_failed,
                "suppressed": self._diag_suppressed,
                "lease_queued": self._lease_queued,
                "camera_start_attempted": self._camera_start_attempts > 0,
                "camera_start_attempts": self._camera_start_attempts,
                "camera_start_status": self._camera_start_status,
                "camera_start_reason": self._camera_start_reason,
                "last_transition_age_ms": max(0, int((time.monotonic() - self._diag_updated_at) * 1000)),
            }

    def _set_diag(self, *, phase: str | None = None, reason: str | None = None,
                  clear_reason: bool = False) -> None:
        with self._lock:
            changed = False
            if phase is not None and phase != self._diag_phase:
                self._diag_phase = phase
                changed = True
            if clear_reason and self._last_reason is not None:
                self._last_reason = None
                changed = True
            elif reason is not None:
                safe_reason = reason if reason in _SAFE_DIAGNOSTIC_REASONS else "coordinator_error"
                if safe_reason != self._last_reason:
                    self._last_reason = safe_reason
                    changed = True
            if changed:
                self._diag_updated_at = time.monotonic()

    def start(self) -> None:
        self._thread.start()

    def suppress_current_epoch(self) -> None:
        with self._lock:
            self._suppressed = True
            self._attempted = True
            self._diag_attempted = True
            self._diag_suppressed = True
            self._diag_phase = "suppressed"
            self._last_reason = "manual_stop"
            self._diag_updated_at = time.monotonic()
        self.pipeline.clear_frames()

    def manual_start_allowed(self) -> bool:
        with self._lock:
            return not self._suppressed and not self._failed

    def _voice_snapshot(self) -> tuple[dict[str, Any], dict[str, Any]]:
        result = self.voice.status()
        voice = result.get("voice") if isinstance(result, dict) else None
        session = voice.get("session") if isinstance(voice, dict) else None
        return (voice if isinstance(voice, dict) else {},
                session if isinstance(session, dict) else {})

    def _teardown(self, reason: str) -> None:
        try:
            self.camera.stop(manual=False)
        except Exception:
            pass
        with self._lock:
            if self._failed:
                self._diag_phase = "failed"
            elif self._suppressed:
                self._diag_phase = "suppressed"
            else:
                self._diag_phase = "stopped"
                if reason in ("session_inactive", "process_close") and self._last_reason is None:
                    self._last_reason = reason
            self._diag_updated_at = time.monotonic()
        self.pipeline.clear_frames()
        try:
            if self.transport == "http":
                self.camera_lease.stop()
            else:
                self.rtc_receiver.stop(reason=reason)
        except Exception:
            pass

    def manual_camera_stopped(self) -> None:
        """Release the HTTP wake lease only after the explicit camera stop completes."""
        if self.transport == "http":
            try:
                self.camera_lease.stop()
            except Exception:
                pass

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self._tick()
            except Exception:
                self._fail_once("coordinator_error")
            self._stop.wait(POLL_SEC)

    def _tick(self) -> None:
        voice, session = self._voice_snapshot()
        snapshot = self.device_link.rtc_camera_snapshot()
        device = self.device_link.status().get("device", {})
        session_active = session.get("active") is True
        link_session = snapshot.get("session_id")
        generation = snapshot.get("connection_generation")
        epoch = session.get("epoch")
        identity = ((link_session, generation) if isinstance(link_session, str) and
                    type(generation) is int else None)
        if not session_active or type(epoch) is not int:
            with self._lock:
                had_state = self._epoch is not None or self._identity is not None
                self._epoch = None
                self._identity = None
                self._attempted = False
                self._suppressed = False
                self._failed = False
            if had_state:
                self._teardown("session_inactive")
            return

        if (snapshot.get("allowed") is not True or snapshot.get("supported") is not True or
                "wake_word" not in (device.get("capabilities") or ()) or identity is None):
            with self._lock:
                if self._epoch is None:
                    self._epoch = epoch
                    self._identity = identity
                    self._diag_epoch = epoch
            self._fail_once("session_gate_closed")
            return

        with self._lock:
            epoch_changed = self._epoch != epoch
            identity_changed = self._identity is not None and self._identity != identity
            if epoch_changed:
                had_state = self._epoch is not None or self._identity is not None
                self._epoch = epoch
                self._identity = identity
                self._attempted = False
                self._suppressed = False
                self._failed = False
                self._last_refresh = 0.0
                self._diag_phase = "session_active"
                self._last_reason = None
                self._diag_epoch = epoch
                self._diag_attempted = False
                self._diag_failed = False
                self._diag_suppressed = False
                self._lease_queued = False
                self._camera_start_attempts = 0
                self._camera_start_status = None
                self._camera_start_reason = None
                self._diag_updated_at = time.monotonic()
            else:
                had_state = False
            if identity_changed:
                self._identity = identity
                self._failed = True
                self._attempted = True
                self._diag_phase = "failed"
                self._last_reason = "identity_changed"
                self._diag_attempted = True
                self._diag_failed = True
                self._diag_updated_at = time.monotonic()
            attempted, suppressed, failed = self._attempted, self._suppressed, self._failed
        if epoch_changed and had_state:
            self._teardown("connection_changed")
        if identity_changed:
            self._teardown("connection_changed")
            return
        if failed or suppressed:
            return

        if not attempted:
            self._set_diag(phase="lease_starting")
            if self.transport == "http":
                started = self.camera_lease.start()
                status = 202 if started else 409
            else:
                status, _payload = self.rtc_receiver.start()
            with self._lock:
                self._attempted = True
                self._diag_attempted = True
                self._lease_queued = status < 400
                self._last_refresh = time.monotonic()
            if status >= 400:
                self._fail_once("lease_start_failed" if self.transport == "http"
                                else "rtc_start_failed")
                return
            self._set_diag(phase="lease_queued", clear_reason=True)

        now = time.monotonic()
        if now - self._last_refresh >= RTC_LEASE_REFRESH_SEC:
            refreshed = (self.camera_lease.refresh() if self.transport == "http"
                         else self.rtc_receiver.refresh_lease())
            if not refreshed:
                self._fail_once("lease_refresh_failed")
                return
            with self._lock:
                self._last_refresh = now

        if self.transport == "rtc":
            rtc_status = self.rtc_receiver.status()
            if rtc_status.get("phase") in ("error", "stopped", "unsupported"):
                self._fail_once("rtc_failed")
                return

        phase = voice.get("phase")
        if voice_allows_camera(voice, supports_concurrent(self.device_link)):
            camera_status = self.camera.status()
            if camera_status.get("active") is not True:
                with self._lock:
                    self._camera_start_attempts += 1
                    self._camera_start_status = None
                    self._camera_start_reason = None
                self._set_diag(phase="camera_starting", clear_reason=True)
                status, payload = self.camera.start()
                reason = payload.get("reason") if isinstance(payload, dict) else None
                safe_reason = (reason if isinstance(reason, str) and
                               reason in _SAFE_DIAGNOSTIC_REASONS else None)
                with self._lock:
                    self._camera_start_status = status if type(status) is int else None
                    self._camera_start_reason = safe_reason
                if status >= 400 and payload.get("reason") not in {"voice", "wake_required"}:
                    self._fail_once("camera_start_failed")
                elif status >= 400:
                    self._set_diag(phase="paused", reason=safe_reason or "wake_required")
            else:
                self._set_diag(phase="camera_active", clear_reason=True)
        else:
            self._set_diag(phase="paused", reason="voice")

    def _fail_once(self, reason: str) -> None:
        with self._lock:
            if self._failed:
                return
            self._failed = True
            self._attempted = True
            self._diag_attempted = True
            self._diag_failed = True
            self._diag_phase = "failed"
            self._last_reason = (reason if reason in _SAFE_DIAGNOSTIC_REASONS
                                 else "coordinator_error")
            self._diag_updated_at = time.monotonic()
        self._teardown(reason)

    def close(self) -> None:
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout=2.0)
        self._teardown("process_close")
