"""Event-driven persistent gate for idle memory organization."""
from __future__ import annotations

import logging
import queue
import threading
import time
from typing import Any

log = logging.getLogger(__name__)
DEFAULT_IDLE_EVERY_ROUNDS = 50


def normalize_idle_every_rounds(value: Any) -> int:
    if isinstance(value, bool):
        return DEFAULT_IDLE_EVERY_ROUNDS
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        return DEFAULT_IDLE_EVERY_ROUNDS
    return max(1, min(10000, number))


def successful_exchange(turn: Any) -> bool:
    """Require a durable user request and a successful final assistant reply."""
    if (not isinstance(turn, dict) or turn.get("status") != "done" or turn.get("error") or
            not isinstance(turn.get("text"), str) or not turn["text"].strip()):
        return False
    result = turn.get("result")
    if not isinstance(result, dict):
        return False
    reply = result.get("reply_text")
    if not isinstance(reply, str) or not reply.strip() or result.get("fallback_used") is True:
        return False
    metrics: dict[str, Any] = {}
    for item in (turn.get("metrics"), result.get("metrics")):
        if isinstance(item, dict):
            metrics.update(item)
    if metrics.get("fallback_used") is True or metrics.get("error") or metrics.get("agent_error"):
        return False
    failed = {"failed", "partial", "cancelled", "canceled", "error", "timeout"}
    for key in ("agent_status", "action_status", "action_result_status", "action_plan_status"):
        if str(metrics.get(key) or "").lower() in failed:
            return False
    intent = str(metrics.get("action_intent") or "").lower()
    missing_action = (metrics.get("required_action_missing") is True or
                      str(metrics.get("action_status") or "").lower() == "not_executed")
    if missing_action and not (metrics.get("explicit_action_decline") is True or
                               intent == "unsupported"):
        return False
    if str(metrics.get("agent_status") or "").lower() == "refused" and not (
            metrics.get("explicit_action_decline") is True or intent == "unsupported"):
        return False
    if turn.get("_waiting_action"):
        status = str(metrics.get("agent_status") or "").lower()
        if status not in {"done", "complete", "completed", "success", "succeeded",
                          "refused", "semantic_refused", "ambiguous"}:
            return False
    return True


def organizer_succeeded(result: Any) -> bool:
    return (isinstance(result, dict) and result.get("complete") is True and
            result.get("status") in {"complete", "completed", "success", "succeeded"} and
            result.get("partial") is not True and result.get("cancelled") is not True and
            not result.get("error"))


class IdleCoordinator:
    """Short event consumer plus a separate, single organizer worker."""

    _RECOVERY_REASONS = {"startup", "device_connected", "manual_mode_exit", "ota_complete",
                         "voice_session_ended", "exchange", "turn_failed", "turn_completed",
                         "background_completed"}

    def __init__(self, runtime: Any, pipeline: Any, store: Any, *, link: Any = None,
                 voice: Any = None, config: dict | None = None) -> None:
        self.runtime, self.pipeline, self.store = runtime, pipeline, store
        self.link, self.voice = link, voice
        self.config = config if isinstance(config, dict) else {}
        self._events: queue.Queue = queue.Queue()
        self._attempts: queue.Queue = queue.Queue(maxsize=1)
        self._lock = threading.Lock()
        self._epoch = 0
        self._admissions: set[object] = set()
        self._active_cancel: threading.Event | None = None
        self._attempt_meta: dict[str, Any] | None = None
        self._voice_terminal: dict[str, bool] = {}
        self._voice_played: set[str] = set()
        self._eligibility_generation = 0
        self._attempted_generation = -1
        self._guard_blocked = False
        self._last_guard_open: bool | None = None
        self._closing = False
        self._started = False
        self._event_thread = threading.Thread(target=self._event_loop, name="idle-coordinator", daemon=True)
        self._attempt_thread = threading.Thread(target=self._attempt_loop, name="idle-organizer", daemon=True)

    @property
    def threshold(self) -> int:
        agent = self.config.get("agent") if isinstance(self.config.get("agent"), dict) else {}
        return normalize_idle_every_rounds(agent.get("idle_every_rounds", DEFAULT_IDLE_EVERY_ROUNDS))

    def start(self) -> None:
        if self._started:
            return
        self._started = True
        self.runtime.bind_idle_coordinator(self)
        self.runtime.add_event_listener(self.on_runtime_event)
        if self.voice is not None:
            self.voice.bind_idle_coordinator(self)
        if self.link is not None:
            self.link.bind_idle_coordinator(self)
        self._event_thread.start()
        self._attempt_thread.start()
        self.notify_state("startup")

    def close(self, timeout: float = 125.0) -> None:
        if not self._started:
            return
        with self._lock:
            self._closing = True
            if self._active_cancel is not None:
                self._active_cancel.set()
        # Shutdown callers stop DeviceVoice and AppRuntime first; detach producers,
        # then drain queued successful completion notifications before the store closes.
        self.runtime.remove_event_listener(self.on_runtime_event)
        self.runtime.bind_idle_coordinator(None)
        if self.voice is not None:
            self.voice.bind_idle_coordinator(None)
        if self.link is not None:
            self.link.bind_idle_coordinator(None)
        self._attempts.put({"kind": "close"})
        self._attempt_thread.join(max(0.0, timeout))
        if self._attempt_thread.is_alive():
            raise TimeoutError("idle organizer did not stop before database shutdown")
        self._events.put({"kind": "close"})
        self._event_thread.join(max(0.0, timeout))
        if self._event_thread.is_alive():
            raise TimeoutError("idle event queue did not drain before database shutdown")
        self._started = False

    def activity_start(self, reason: str) -> object:
        """Fence an attempt before a foreground/session/link change is admitted."""
        token = object()
        with self._lock:
            self._epoch += 1
            self._guard_blocked = True
            self._admissions.add(token)
            if self._active_cancel is not None:
                self._active_cancel.set()
        self._events.put({"kind": "activity", "reason": str(reason)[:80]})
        return token

    def activity_end(self, token: object, reason: str = "activity_admitted") -> None:
        with self._lock:
            self._admissions.discard(token)
        self.notify_state(reason)

    def notify_state(self, reason: str) -> None:
        self._events.put({"kind": "state", "reason": str(reason)[:80]})

    def request_check(self) -> None:
        self._events.put({"kind": "check"})

    def voice_played(self, round_id: str) -> None:
        self._events.put({"kind": "voice_played", "round_id": round_id})

    def voice_failed(self, round_id: str) -> None:
        self._events.put({"kind": "voice_failed", "round_id": round_id})

    def on_runtime_event(self, event: dict) -> None:
        kind = event.get("type")
        round_id = event.get("turn_id")
        if kind == "turn.done" and isinstance(round_id, str):
            self._events.put({"kind": "terminal", "round_id": round_id})
        elif kind in ("turn.error", "turn.cancelled") and isinstance(round_id, str):
            self._events.put({"kind": "terminal_failed", "round_id": round_id})
        elif kind in ("manual_mode.exit",):
            self.notify_state("manual_mode_exit")
        elif kind in ("manual_mode.enter", "stop"):
            self.notify_state(kind)

    def status(self) -> dict[str, Any]:
        progress = self.store.idle_exchange_progress()
        return {**progress, "threshold": self.threshold,
                "due": progress["pending_count"] >= self.threshold}

    def _gate_snapshot(self) -> tuple[bool, str]:
        # No Runtime, DeviceLink, or DeviceVoice lock is taken under coordinator lock.
        runtime = self.runtime.idle_state_snapshot()
        if (not runtime.get("accepting") or runtime.get("manual") or
                not runtime.get("foreground_queue_empty") or runtime.get("active_turns") or
                not runtime.get("background_queue_empty") or runtime.get("background_busy")):
            return False, "runtime_busy"
        if self.link is not None:
            link = self.link.status()
            if link.get("maintenance", {}).get("active"):
                return False, "maintenance"
            if not (link.get("device") or {}).get("connected"):
                return False, "device_disconnected"
            manual = link.get("manual") or {}
            if manual.get("enabled") or manual.get("arm_pending"):
                return False, "manual_mode"
        if self.voice is not None:
            result = self.voice.status()
            voice = result.get("voice", {}) if isinstance(result, dict) else {}
            session = voice.get("session", {}) if isinstance(voice, dict) else {}
            if (voice.get("busy") or voice.get("worker_active") or
                    voice.get("device_playback_busy") or session.get("active")):
                return False, "voice_busy"
        with self._lock:
            if self._admissions:
                return False, "activity_admission"
        return True, "ready"

    def _record(self, round_id: str, source: str) -> None:
        try:
            result = self.store.record_idle_exchange(round_id, source)
        except Exception:
            log.exception("failed to record successful idle exchange")
            return
        if result.get("inserted"):
            with self._lock:
                self._eligibility_generation += 1
        self._consider("exchange")

    def _handle_terminal(self, round_id: str) -> None:
        row = self.runtime.turn_snapshot(round_id)
        if not isinstance(row, dict):
            return
        if row.get("_source") == "voice":
            if successful_exchange(row):
                self._voice_terminal[round_id] = True
                self._trim_voice_cache()
                self._join_voice(round_id)
            else:
                self._drop_voice(round_id)
        elif row.get("_source") == "text" and successful_exchange(row):
            self._record(round_id, "text")

    def _join_voice(self, round_id: str) -> None:
        if self._voice_terminal.get(round_id) is not True or round_id not in self._voice_played:
            return
        row = self.runtime.turn_snapshot(round_id)
        self._drop_voice(round_id)
        if successful_exchange(row):
            self._record(round_id, "voice")

    def _drop_voice(self, round_id: str) -> None:
        self._voice_terminal.pop(round_id, None)
        self._voice_played.discard(round_id)

    def _trim_voice_cache(self) -> None:
        while len(self._voice_terminal) > 256:
            self._drop_voice(next(iter(self._voice_terminal)))
        while len(self._voice_played) > 256:
            self._voice_played.discard(next(iter(self._voice_played)))

    def _event_loop(self) -> None:
        while True:
            event = self._events.get()
            kind = event.get("kind")
            if kind == "close":
                return
            try:
                if kind == "terminal":
                    self._handle_terminal(event["round_id"])
                    continue
                if kind == "attempt_done":
                    self._finish_attempt(event)
                    continue
                if kind in ("terminal_failed", "voice_failed"):
                    self._drop_voice(event.get("round_id", ""))
                    if kind == "terminal_failed":
                        self._consider("turn_failed")
                    continue
                if kind == "voice_played":
                    round_id = event.get("round_id")
                    if isinstance(round_id, str):
                        self._voice_played.add(round_id)
                        self._trim_voice_cache()
                        self._join_voice(round_id)
                    continue
                if kind == "check":
                    with self._lock:
                        self._eligibility_generation += 1
                    self._consider("check")
                    continue
                reason = event.get("reason", kind)
                if reason in self._RECOVERY_REASONS:
                    with self._lock:
                        if self._guard_blocked:
                            self._eligibility_generation += 1
                            self._guard_blocked = False
                self._consider(reason)
            except Exception:
                log.exception("idle coordinator event failed")

    def _attempt_loop(self) -> None:
        while True:
            task = self._attempts.get()
            if task.get("kind") == "close":
                return
            try:
                # Recheck the admission epoch after leaving the event thread.
                # A foreground submission can arrive after the task was queued.
                open_now, _ = self._gate_snapshot()
                with self._lock:
                    still_current = (open_now and not task["cancel"].is_set() and
                                     task["epoch"] == self._epoch and not self._admissions and
                                     self._active_cancel is task["cancel"] and not self._closing)
                if not still_current:
                    result = {"complete": False, "status": "cancelled", "cancelled": True}
                else:
                    result = self.pipeline.maybe_run_idle(
                        exchange_snapshot=task["snapshot_seq"], cancel_event=task["cancel"],
                        deadline=task["deadline"],
                    )
                error = None
            except Exception as exc:
                log.exception("automatic idle organization failed")
                result, error = None, type(exc).__name__
            self._events.put({**task, "kind": "attempt_done", "result": result, "error": error})

    def _consider(self, reason: str) -> None:
        # Bind the external lifecycle snapshot to the epoch that existed before
        # those (potentially blocking) status reads. Any admission during the
        # reads invalidates this snapshot, even if it has already ended.
        with self._lock:
            observed_epoch = self._epoch
            if self._admissions or self._closing:
                return
        progress = self.store.idle_exchange_progress()
        open_now, _ = self._gate_snapshot()
        was_open = self._last_guard_open
        self._last_guard_open = open_now
        if not open_now:
            with self._lock:
                self._guard_blocked = True
            return
        if was_open is None or (was_open is False and reason in self._RECOVERY_REASONS):
            with self._lock:
                self._eligibility_generation += 1
                self._guard_blocked = False
        elif was_open is False:
            # Ordinary telemetry must not turn a previously blocked condition
            # into a retry trigger. Wait for the event that actually recovers it.
            return
        if progress["pending_count"] < self.threshold:
            return
        with self._lock:
            if (self._closing or self._epoch != observed_epoch or self._admissions or
                    self._active_cancel is not None or
                    self._eligibility_generation <= self._attempted_generation):
                return
            epoch = self._epoch
            eligibility = self._eligibility_generation
            self._attempted_generation = eligibility
            cancel = threading.Event()
            self._active_cancel = cancel
            task = {"kind": "run", "snapshot_seq": progress["max_seq"],
                    "cancel": cancel, "epoch": epoch, "eligibility": eligibility,
                    "deadline": time.monotonic() + 120.0}
        self._attempts.put(task)

    def _finish_attempt(self, event: dict) -> None:
        cancel = event["cancel"]
        if (not organizer_succeeded(event.get("result")) or event.get("error") or
                cancel.is_set() or time.monotonic() >= event.get("deadline", 0) or self._closing):
            self._clear_attempt(cancel)
            # Re-evaluate only against already-issued eligibility generations.
            # This picks up successful exchanges that arrived while the old
            # organizer was active, while the attempt-generation latch prevents
            # a failed/cancelled attempt from retrying itself in a tight loop.
            if not self._closing:
                self._consider("attempt_finished")
            return
        # External guard checks run without coordinator/runtime locks.
        still_open, _ = self._gate_snapshot()
        with self._lock:
            if (not still_open or self._admissions or cancel.is_set() or
                    time.monotonic() >= event.get("deadline", 0) or
                    event["epoch"] != self._epoch or self._active_cancel is not cancel or self._closing):
                self._clear_attempt_locked(cancel)
                retry_evaluation = not self._closing
            else:
                retry_evaluation = False
                try:
                    self.store.acknowledge_idle_exchanges(event["snapshot_seq"])
                except Exception:
                    log.exception("failed to advance idle exchange watermark")
                self._clear_attempt_locked(cancel)
        if retry_evaluation:
            self._consider("attempt_finished")
            return
        self.notify_state("idle_completed")

    def _clear_attempt(self, cancel: threading.Event) -> None:
        with self._lock:
            self._clear_attempt_locked(cancel)

    def _clear_attempt_locked(self, cancel: threading.Event) -> None:
        if self._active_cancel is cancel:
            self._active_cancel = None
