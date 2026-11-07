"""Production transport adapters for the final host.

Three adapters, all injectable so offline tests never touch a real device,
cloud credential or database:

* ``DeviceLinkActionDispatcher`` — the real action path: the validated action
  spec is mapped exactly like ``DeviceLink._map_ai_action_angles`` and queued as
  a ``device.command`` ``op=action``; the terminal state comes from the real
  ``device.ack`` bookkeeping (``_sent_commands`` + ``device.last_ack``). There
  is no resend on an unknown ACK and no invented ACK.
* ``DeviceVoicePromptSpeaker`` — the guided-enrollment prompt slot on
  ``DeviceVoice``: identity is the *enrollment's* session token/generation, and
  the voice epoch is looked up **only** for that identity (never "whatever is
  current now"), so an old session queues nothing.
* ``StoreConversationLog`` — writes the finished user+assistant pair into the
  original ``conversation`` log and returns the real database row ids. Those
  ids (never the per-session turn index) are what maintenance evidence cites.
"""
from __future__ import annotations

import threading
import time
from typing import Any, Callable

from host_ports import map_action_angles

__all__ = [
    "DeviceLinkActionDispatcher",
    "DeviceVoicePromptSpeaker",
    "StoreConversationLog",
]

MAX_ACTION_DURATION_MS = 10000
MAX_ACTION_KEYFRAMES = 32
TERMINAL_ACK_STATUS = ("done", "cancelled", "error")


class DeviceLinkActionDispatcher:
    """Action dispatcher over ``DeviceLink``'s validated command channel."""

    def __init__(self, link: Any, *,
                 clock: Callable[[], float] = time.monotonic,
                 timeout_s: float = 8.0) -> None:
        self._link = link
        self._clock = clock
        self._timeout_s = max(0.5, float(timeout_s))
        self._lock = threading.RLock()
        self._jobs: dict[str, dict[str, Any]] = {}
        # Host-supplied head ownership guard: (token, generation) -> owned?
        self._owner_check: Callable[[str, int], bool] | None = None

    def set_owner_check(self, check: Callable[[str, int], bool] | None) -> None:
        self._owner_check = check if callable(check) else None

    def admission(self, session_token: str, generation: int) -> tuple[bool, str]:
        """Pure admission probe (no queueing): safe for tests and diagnostics."""
        with self._link._lock:
            return self._admit_locked(session_token, generation)

    def _admit_locked(self, token: str, generation: int) -> tuple[bool, str]:
        """Business admission, evaluated in the link's own lock scope.

        ``DeviceLink._queue_command`` performs no session/manual/OTA checks, so
        they must happen here, in the same critical section that enqueues the
        action: otherwise an action admitted for an old generation could land on
        the new connection.
        """
        link = self._link
        live_generation = getattr(link, "_diag_connection_generation", None)
        if isinstance(live_generation, int) and live_generation != generation:
            return False, "stale_connection"
        device = getattr(link, "_device", None) or {}
        if not isinstance(device, dict) or device.get("connected") is not True:
            return False, "disconnected"
        session_id = device.get("session_id")
        if not isinstance(session_id, str) or not session_id:
            return False, "no_session"
        manual = getattr(link, "_manual", None) or {}
        if isinstance(manual, dict) and manual.get("enabled"):
            return False, "manual_mode"
        if getattr(link, "_provisioning", False):
            return False, "provisioning"
        if getattr(link, "_ota_maintenance", False):
            return False, "ota_maintenance"
        if self._owner_check is not None:
            try:
                if not self._owner_check(token, generation):
                    return False, "head_not_owned"
            except Exception:
                return False, "head_not_owned"
        return True, "ok"

    # ---- ActionDispatcher ---------------------------------------------

    def dispatch(self, action: dict[str, Any]) -> str | None:
        if not isinstance(action, dict):
            return None
        request_id = action.get("request_id")
        token = action.get("session_token")
        generation = action.get("connection_generation")
        if not isinstance(request_id, str) or not request_id:
            return None
        if not isinstance(token, str) or not token:
            return None
        if not isinstance(generation, int) or isinstance(generation, bool):
            return None
        spec = {key: value for key, value in action.items()
                if key not in ("type", "request_id", "session_token",
                               "connection_generation")}
        if "action" in spec and not spec.get("keyframes"):
            # Bare {"action": "head_center"} is not a legal action spec.
            return None
        duration = spec.get("duration_ms")
        frames = spec.get("keyframes")
        if (isinstance(duration, bool) or not isinstance(duration, int)
                or not 0 < duration <= MAX_ACTION_DURATION_MS):
            return None
        if not isinstance(frames, list) or not 1 <= len(frames) <= MAX_ACTION_KEYFRAMES:
            return None
        mapped = map_action_angles(spec)
        mapped["loop"] = False
        # Unique command identity for this enrollment action; it never collides
        # with a chat turn id (``turn_id`` is a plain uuid in the runtime).
        turn_id = "enroll-" + token[:12] + "-" + request_id
        payload = {"turn_id": turn_id, "action": mapped, "ttl_ms": duration + 1000}
        with self._lock:
            seq = None
            epoch = None
            try:
                with self._link._lock:
                    admitted, _reason = self._admit_locked(token, generation)
                    if not admitted:
                        return None
                    queued = bool(self._link._queue_command("action", payload))
                    if queued:
                        # ``_queue_command`` increments the link's sequence in
                        # this same critical section, so this is *our* command
                        # identity even before the sender reports it back.
                        seq = getattr(self._link, "_seq", None)
                        epoch = getattr(self._link, "_epoch", None)
            except Exception:
                queued = False
            if not queued:
                return None
            self._jobs[request_id] = {
                "request_id": request_id, "turn_id": turn_id,
                "session_token": token, "connection_generation": generation,
                "command_id": None, "seq": seq, "epoch": epoch,
                "started_at": self._clock(), "result": None,
            }
        return request_id

    def poll_terminal(self, request_id: str) -> dict[str, Any] | None:
        with self._lock:
            job = self._jobs.get(request_id)
            if job is None:
                return None
            if job["result"] is not None:
                return dict(job["result"])
            sent = self._sent_snapshot()
            if job["command_id"] is None:
                for command_id, entry in sent.items():
                    payload = entry.get("payload") or {}
                    if (entry.get("op") == "action"
                            and payload.get("turn_id") == job["turn_id"]):
                        job["command_id"] = command_id
                        break
            ack = self._last_ack()
            command_id = job["command_id"]
            status: str | None = None
            detail = ""
            ack_matches = bool(
                isinstance(ack, dict)
                and ack.get("status") in TERMINAL_ACK_STATUS
                and (ack.get("command_id") == command_id
                     or (command_id is None and job.get("seq") is not None
                         and ack.get("seq") == job.get("seq")
                         and ack.get("epoch") == job.get("epoch"))))
            if ack_matches:
                raw = ack.get("status")
                status = "done" if raw == "done" else (
                    "cancelled" if raw == "cancelled" else "error")
                detail = str(ack.get("error") or "")
            elif self._clock() - job["started_at"] > self._timeout_s:
                # Unknown ACK: never resend, report an honest timeout.
                status, detail = "error", "terminal_timeout"
            elif self._generation_changed(job["connection_generation"]):
                status, detail = "error", "disconnected"
            if status is None:
                return None
            result = {
                "request_id": job["request_id"],
                "session_token": job["session_token"],
                "connection_generation": job["connection_generation"],
                "status": status,
                "detail": detail[:120],
            }
            job["result"] = result
            return dict(result)

    def cancel(self, request_id: str) -> None:
        """Forget one job. Nothing is sent to the device and no ACK is faked."""
        with self._lock:
            job = self._jobs.get(request_id)
            if job is None or job["result"] is not None:
                return
            job["result"] = {
                "request_id": job["request_id"],
                "session_token": job["session_token"],
                "connection_generation": job["connection_generation"],
                "status": "cancelled",
                "detail": "cancelled",
            }

    def pending(self) -> int:
        with self._lock:
            return sum(1 for job in self._jobs.values() if job["result"] is None)

    # ---- link introspection -------------------------------------------

    def _sent_snapshot(self) -> dict[str, dict[str, Any]]:
        try:
            with self._link._lock:
                return {key: dict(value)
                        for key, value in dict(self._link._sent_commands).items()}
        except Exception:
            return {}

    def _last_ack(self) -> dict[str, Any] | None:
        try:
            status = self._link.status()
        except Exception:
            return None
        device = status.get("device") if isinstance(status, dict) else None
        ack = device.get("last_ack") if isinstance(device, dict) else None
        return ack if isinstance(ack, dict) else None

    def _generation_changed(self, expected: int) -> bool:
        try:
            current = self._link._diag_connection_generation
        except Exception:
            return False
        return isinstance(current, int) and current != expected


class DeviceVoicePromptSpeaker:
    """Speaker port over ``DeviceVoice``'s guided-enrollment prompt slot.

    ``begin`` resolves the voice session epoch **for the enrollment's own
    (token, generation)**. A session that has already moved on queues nothing.
    """

    def __init__(self, voice: Any, *,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._voice = voice
        self._clock = clock

    def begin(self, text: str, *, session_token: str,
              connection_generation: int, epoch: int,
              after_turn_id: str | None = None) -> str | None:
        lookup = getattr(self._voice, "session_epoch_for", None)
        if not callable(lookup):
            return None
        try:
            voice_epoch = lookup(session_token, connection_generation)
        except Exception:
            return None
        if not isinstance(voice_epoch, int) or isinstance(voice_epoch, bool):
            return None
        try:
            kwargs = {"session_token": session_token,
                      "connection_generation": connection_generation,
                      "session_epoch": voice_epoch}
            if after_turn_id is not None:
                kwargs["after_turn_id"] = after_turn_id
            accepted, value = self._voice.submit_enrollment_prompt(
                text, **kwargs)
        except Exception:
            return None
        if not accepted or not isinstance(value, str) or not value:
            lock = getattr(self._voice, "_lock", None)
            if lock is not None:
              with lock:
                allowed = {"stale_session", "user_turn_active", "stale_turn", "prompt_pending", "invalid_epoch", "invalid_text"}
                self._voice._guided_prompt_diagnostics = {"stage": "admission", "state": "rejected",
                    "reason": value if isinstance(value,str) and value in allowed else "rejected"}
            return None
        _ = epoch  # the FSM's pose index is bookkeeping, not identity
        return value

    def status(self, job_id: str) -> str:
        try:
            state = self._voice.enrollment_prompt_status(job_id)
        except Exception:
            return "failed"
        state = state.get("state") if isinstance(state, dict) else None
        return {
            "queued": "queued", "playing": "playing", "done": "done",
            "failed": "failed", "cancelled": "cancelled", "dropped": "failed",
        }.get(str(state), "failed")

    def cancel(self, job_id: str) -> None:
        try:
            self._voice.cancel_enrollment_prompt(job_id, "speaker_cancel")
        except Exception:
            pass


class StoreConversationLog:
    """Idempotent writer for the original conversation table.

    ``store`` is the legacy ``MemoryStore`` (``append_turn(role, text) -> id``).
    The returned ids are the database's global row ids; a partial write keeps
    the user row id cached so a retry cannot duplicate it.
    """

    def __init__(self, store: Any, *, max_keys: int = 256) -> None:
        self._store = store
        self._lock = threading.RLock()
        self._written: dict[str, dict[str, Any]] = {}
        self._max_keys = max(8, int(max_keys))

    def write_turn(self, *, key: str, user_text: str,
                   reply_text: str) -> dict[str, Any]:
        if not isinstance(key, str) or not key:
            return {"error": "invalid_key"}
        if not isinstance(user_text, str) or not user_text.strip():
            return {"error": "empty_user_text"}
        if not isinstance(reply_text, str):
            return {"error": "invalid_reply"}
        with self._lock:
            cached = self._written.get(key)
            if cached is not None:
                return {**cached, "duplicate": True}
        writer = getattr(self._store, "append_turn", None)
        if not callable(writer):
            return {"error": "store_unavailable"}
        try:
            user_row = writer("user", user_text)
        except Exception as exc:
            return {"error": f"user_append_failed:{type(exc).__name__}"}
        if not isinstance(user_row, int) or isinstance(user_row, bool) or user_row <= 0:
            return {"error": "user_row_invalid"}
        result: dict[str, Any] = {"user_row_id": user_row, "assistant_row_id": None}
        try:
            assistant_row = writer("assistant", reply_text[:4000])
            if isinstance(assistant_row, int) and not isinstance(assistant_row, bool):
                result["assistant_row_id"] = assistant_row
        except Exception:
            result["error"] = "assistant_append_failed"
        with self._lock:
            self._written[key] = dict(result)
            while len(self._written) > self._max_keys:
                self._written.pop(next(iter(self._written)))
        return result
