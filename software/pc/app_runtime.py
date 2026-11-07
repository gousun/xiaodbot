"""Shared foreground/background task runtime for the robot process."""
from __future__ import annotations

import dataclasses
import contextvars
import inspect
import json
import queue
import threading
import time
from action_diagnostics import DETAIL_EVENTS, sanitize_detail, record_detail
import uuid
from collections import deque, OrderedDict
from datetime import datetime
from typing import Any, Callable

import action_policy


class RuntimeBusy(Exception):
    pass


class AppRuntime:
    def __init__(self, pipeline: Any, *, foreground_size: int = 16,
                 background_size: int = 8, journal_size: int = 512) -> None:
        self.pipeline = pipeline
        self._fg: queue.Queue = queue.Queue(foreground_size)
        self._bg: queue.Queue = queue.Queue(background_size)
        self._lock = threading.RLock()
        self._changed = threading.Condition(self._lock)
        self._events: deque = deque(maxlen=journal_size)
        self._event_id = 0
        self._stream_id = uuid.uuid4().hex
        self._turns: OrderedDict[str, dict] = OrderedDict()
        self._accepting = True
        self._closed = False
        self._manual_mode = False
        self._idle_coordinator = None
        self._event_listeners: list[Callable[[dict], None]] = []
        self._conversation_journal = None
        self._background_cancellations: set[threading.Event] = set()
        self._threads = [threading.Thread(target=self._worker, args=(self._fg, False), daemon=True, name="robot-foreground"),
                         threading.Thread(target=self._worker, args=(self._bg, True), daemon=True, name="robot-background")]
        for thread in self._threads:
            thread.start()
        pipeline.runtime = self

    def bind_conversation_journal(self, journal):
        self._conversation_journal = journal
        from llm_request_journal import LLMRequestJournal
        self._llm_request_journal = LLMRequestJournal(journal.path.with_name('llm-requests-100.json'))
        self._console_activity_journal = LLMRequestJournal(journal.path.with_name('console-activity-100.json'))

    def finish_llm_request(self, request_id, result):
        journal=getattr(self,'_llm_request_journal',None)
        return journal.finish(request_id,result) if journal is not None else False

    def record_console_activity(self, **fields):
        journal=getattr(self,'_console_activity_journal',None)
        return journal.activity(**fields) if journal is not None else None

    def console_activities(self, limit=100):
        journal=getattr(self,'_console_activity_journal',None)
        return journal.records(limit) if journal is not None else []

    def record_llm_request(self, request, *, route, turn_id=None):
        journal=getattr(self,'_llm_request_journal',None)
        return journal.record(request,route=route,turn_id=turn_id) if journal is not None else None

    def llm_requests(self, limit=100, turn_id=None):
        journal=getattr(self,'_llm_request_journal',None)
        return journal.records(limit,turn_id) if journal is not None else []

    def conversation_records(self, limit=100):
        journal = self._conversation_journal
        return journal.records(limit) if journal is not None else []

    @staticmethod
    def _time() -> str:
        return datetime.now().astimezone().isoformat(timespec="milliseconds")

    def emit(self, kind: str, turn_id: str | None = None, data: Any = None) -> dict:
        if kind in DETAIL_EVENTS:
            data = sanitize_detail(kind, data)
        notifications = []
        with self._changed:
            row = self._turns.get(turn_id) if turn_id else None
            finish_after = False
            if self._manual_mode and kind in ("reply.done", "reply.delta", "reply.speech_ready",
                                               "action.pending", "action.ready", "action.plan",
                                               "action.complete", "eyes.selected", *DETAIL_EVENTS):
                return {"id": self._event_id, "type": kind, "turn_id": turn_id,
                        "stream_id": self._stream_id, "time": self._time(), "data": data or {}, "suppressed": True}
            if row and row.get("status") in ("cancelled", "error") and kind in (
                "action.pending", "action.ready", "action.plan", "reply.delta", "reply.speech_ready",
                "reply.done", "action.complete", "turn.done", "eyes.selected", *DETAIL_EVENTS
            ):
                if kind == "action.complete" and isinstance(data, dict) and "agent_ms" in data:
                    row.setdefault("metrics", {})["agent_ms"] = data["agent_ms"]
                if kind == "action.complete":
                    getattr(self, "_running", {}).pop(turn_id, None)
                return {"id": self._event_id, "type": kind, "turn_id": turn_id,
                        "stream_id": self._stream_id, "time": self._time(),
                        "data": data or {}, "suppressed": True}
            if row and kind == "action.pending":
                row["status"] = "waiting_action"
                row["_waiting_action"] = True
                row["_reply_finished"] = False
                row["_agent_finished"] = False
            elif row and kind == "action.ready":
                self._record_action_diagnostics(row, data)
                self._record_action_feedback(row, data)
            elif row and kind == "action.plan":
                # Keep the newest semantic plan for turn snapshots/reconnects.
                # This is candidate state only; action.complete remains the
                # legacy background-task terminal event, never a device ACK.
                if isinstance(data, dict):
                    for key in ("status", "reason", "intent", "action_plan"):
                        value = data.get(key)
                        if value is not None:
                            bounded = value
                            if key == "reason" and isinstance(value, str):
                                bounded = value[:300]
                            elif key == "action_plan" and isinstance(value, dict):
                                bounded = {k: value.get(k) for k in
                                           ("status", "source", "schema_version", "reason", "action", "expression")
                                           if value.get(k) is not None}
                            row.setdefault("metrics", {})["action_plan" if key == "action_plan" else
                                                            "action_intent" if key == "intent" else
                                                            "action_plan_" + key] = bounded
                            if isinstance(row.get("result"), dict):
                                row["result"].setdefault("metrics", {})["action_plan" if key == "action_plan" else
                                                                          "action_intent" if key == "intent" else
                                                                          "action_plan_" + key] = bounded
            elif row and kind == "action.complete":
                self._record_action_feedback(row, data)
                row["_agent_finished"] = True
                if isinstance(data, dict) and "agent_ms" in data:
                    row.setdefault("metrics", {})["agent_ms"] = data["agent_ms"]
                    if isinstance(row.get("result"), dict):
                        row["result"].setdefault("metrics", {})["agent_ms"] = data["agent_ms"]
                if isinstance(data, dict):
                    for source, target in (("status", "agent_status"), ("error", "agent_error"),
                                           ("tokens", "agent_tokens"), ("steps", "agent_steps")):
                        if data.get(source) is not None:
                            row.setdefault("metrics", {})[target] = data[source]
                            if isinstance(row.get("result"), dict):
                                row["result"].setdefault("metrics", {})[target] = data[source]
                self._record_action_diagnostics(row, data)
                if row.get("_reply_finished"):
                    row["status"] = "done"
                    finish_after = True
                getattr(self, "_running", {}).pop(turn_id, None)
            elif row and kind == "reply.done":
                row["_reply_finished"] = True
                if row.get("_waiting_action"):
                    row["status"] = "done" if row.get("_agent_finished") else "waiting_action"
                    if row.get("_agent_finished"):
                        finish_after = True
            if row and kind == "eyes.selected":
                row.setdefault("metrics", {})["eye_expression"] = data.get("name", "neutral")
                if isinstance(row.get('result'), dict):
                    row['result'].setdefault('metrics', {})['eye_expression'] = data.get('name', 'neutral')
            if row and kind == 'eyes.selection':
                row.setdefault('metrics', {})['eye_selection'] = dict(data)
                if isinstance(row.get('result'), dict):
                    row['result'].setdefault('metrics', {})['eye_selection'] = dict(data)
            if row and kind in DETAIL_EVENTS:
                record_detail(row, kind, data, self._time(), self._event_id + 1)
            self._event_id += 1
            event = {"id": self._event_id, "type": kind, "turn_id": turn_id,
                     "stream_id": self._stream_id, "time": self._time(), "data": data or {}}
            self._events.append(event)
            notifications.append(event)
            if finish_after:
                self._event_id += 1
                terminal = {"id": self._event_id, "type": "turn.done", "turn_id": turn_id,
                            "stream_id": self._stream_id, "time": self._time(), "data": {}}
                self._events.append(terminal)
                notifications.append(terminal)
                getattr(self, "_turn_events", {}).get(turn_id, threading.Event()).set()
            self._changed.notify_all()
            listeners = tuple(self._event_listeners)
            while len(self._turns) > 500:
                old_id = next((key for key, old in self._turns.items()
                               if old.get("status") not in ("queued", "running", "waiting_action")), None)
                if old_id is None:
                    break
                self._turns.pop(old_id)
                getattr(self, "_turn_events", {}).pop(old_id, None)
                getattr(self, "_foreground_events", {}).pop(old_id, None)
        # Listeners may enqueue work, but are never invoked while the runtime
        # condition lock is held (idle listeners must not acquire SQLite).
        for notice in notifications:
            for listener in listeners:
                try: listener(notice)
                except Exception: pass
        return event

    @staticmethod
    def _action_feedback(data: Any) -> dict | None:
        if not isinstance(data, dict):
            return None
        feedback = data.get("action_feedback")
        if not isinstance(feedback, dict):
            return None
        status = feedback.get("status")
        text = feedback.get("text")
        if status not in ("ready", "refused", "failed", "cancelled") or not isinstance(text, str):
            return None
        text = text.strip()[:240]
        if not text:
            return None
        return {"status": status, "text": text}

    @classmethod
    def _record_action_feedback(cls, row: dict, data: Any) -> None:
        feedback = cls._action_feedback(data)
        if feedback is None:
            return
        # Keep only the small user-facing contract in snapshots; do not retain
        # arbitrary payload fields or replace the reply.
        row.setdefault("metrics", {})["action_feedback"] = feedback
        if isinstance(row.get("result"), dict):
            row["result"].setdefault("metrics", {})["action_feedback"] = feedback

    @staticmethod
    def _record_action_diagnostics(row: dict, data: Any) -> None:
        """Persist bounded, non-context action diagnostics for turn snapshots."""
        if not isinstance(data, dict):
            return
        metrics = row.setdefault("metrics", {})
        result = row.get("result")
        result_metrics = result.setdefault("metrics", {}) if isinstance(result, dict) else None
        fields = (
            "action_status", "action_rejection_reason", "required_action_missing",
            "action_rejections", "steps_exhausted", "explicit_action_decline",
        )
        for key in fields:
            value = data.get(key)
            if value is not None:
                metrics[key] = value
                if result_metrics is not None:
                    result_metrics[key] = value
        reason = data.get("reason")
        if isinstance(reason, str) and reason.strip():
            # Reasons may name a rejected joint, but must not retain prompt/context text.
            reason = reason.strip()[:300]
            metrics["reason"] = reason
            if result_metrics is not None:
                result_metrics["reason"] = reason
                result_metrics.setdefault("action_rejection_reason", reason)
            metrics.setdefault("action_rejection_reason", reason)
        status = data.get("status")
        if status in ("ready", "refused", "failed", "partial", "cancelled", "done"):
            metrics["action_result_status"] = status
            if result_metrics is not None:
                result_metrics["action_result_status"] = status

    def submit(self, text: str, force_agent: bool = False, history: list | None = None,
               *, source: str = "text") -> str:
        from model_action_control import emergency_stop
        stop_now=(emergency_stop(text) if getattr(self.pipeline,'model_controls_actions',False)
                  else action_policy.is_stop_request(text))
        if stop_now:
            self.stop()
            return self._submit_local_stop(text)
        if source not in ("text", "voice", "event"):
            raise ValueError("source must be text, voice or event")
        coordinator = self._idle_coordinator
        admission = coordinator.activity_start("foreground_submit") if coordinator is not None else None
        try:
            with self._lock:
                if self._manual_mode:
                    raise RuntimeBusy("manual control is active")
                if not self._accepting:
                    raise RuntimeBusy("runtime is stopping")
                turn_id = str(uuid.uuid4())
                row = {"turn_id": turn_id, "text": text, "status": "queued", "_source": source,
                       "created_at": self._time(), "result": None, "metrics": {}, "error": None,
                       "_queued_mono": time.perf_counter()}
                self._turns[turn_id] = row
                self._turn_events = getattr(self, "_turn_events", {})
                self._turn_events[turn_id] = threading.Event()
                self._foreground_events = getattr(self, "_foreground_events", {})
                self._foreground_events[turn_id] = threading.Event()
                cancel = threading.Event()
                try:
                    self._fg.put_nowait((turn_id, text, bool(force_agent), cancel, history))
                except queue.Full:
                    del self._turns[turn_id]
                    self._turn_events.pop(turn_id, None)
                    self._foreground_events.pop(turn_id, None)
                    raise RuntimeBusy("foreground queue is full")
            self.emit("turn.queued", turn_id)
            return turn_id
        finally:
            if coordinator is not None:
                coordinator.activity_end(admission)

    def _submit_local_stop(self, text: str) -> str:
        with self._lock:
            if not self._accepting:
                raise RuntimeBusy("runtime is stopping")
            turn_id = str(uuid.uuid4())
            result = self.pipeline.process_stop_result(text) if hasattr(self.pipeline, "process_stop_result") else None
            if result is None:
                from pipeline import ProcessResult
                result = ProcessResult(input_text=text, hit=False, route_path=None, memory_id=None,
                    reply_text="已停止", action=None, route_reason="stop_request",
                    package=self.pipeline.package_for_device(text="已停止"),
                    metrics={})
            body = dataclasses.asdict(result) if dataclasses.is_dataclass(result) else result
            row = {"turn_id": turn_id, "text": text, "status": "done", "created_at": self._time(),
                   "result": body, "metrics": body.get("metrics", {}), "error": None}
            self._turns[turn_id] = row
            self._turn_events = getattr(self, "_turn_events", {})
            self._turn_events[turn_id] = threading.Event()
            self._foreground_events = getattr(self, "_foreground_events", {})
            self._foreground_events[turn_id] = threading.Event()
            self.emit("turn.queued", turn_id)
            self.emit("turn.started", turn_id)
            self.emit("reply.done", turn_id, {"result": body})
            self.emit("turn.done", turn_id)
            self._turn_events[turn_id].set()
            self._foreground_events[turn_id].set()
            return turn_id

    def submit_background(self, fn: Callable, *args, **kwargs) -> bool:
        coordinator = self._idle_coordinator
        admission = coordinator.activity_start("background_submit") if coordinator is not None else None
        accepted = False
        try:
            with self._lock:
                if not self._accepting or self._manual_mode:
                    return False
                try:
                    self._bg.put_nowait((fn, args, kwargs))
                    accepted = True
                except queue.Full:
                    return False
        finally:
            if coordinator is not None:
                coordinator.activity_end(admission, "background_admitted" if accepted else "background_rejected")
        return accepted

    def call_background(self, fn: Callable, *args, timeout: float = 300.0, **kwargs) -> tuple[bool, Any]:
        done = threading.Event()
        box: dict[str, Any] = {}
        caller_context = contextvars.copy_context()
        cancel_event = kwargs.get("cancel_event")
        if not isinstance(cancel_event, threading.Event):
            cancel_event = threading.Event()
        requested_deadline = kwargs.get("deadline")
        deadline = time.monotonic() + max(0.0, min(120.0, float(timeout)))
        if isinstance(requested_deadline, (int, float)):
            deadline = min(deadline, float(requested_deadline))
        with self._lock:
            if self._manual_mode:
                return False, None
            self._background_cancellations.add(cancel_event)
        def invoke():
            try:
                if cancel_event.is_set():
                    raise InterruptedError("background task cancelled before start")
                if time.monotonic() >= deadline:
                    raise TimeoutError("background task deadline expired in queue")
                call_kwargs = dict(kwargs)
                call_kwargs.update(self._control_kwargs(fn, cancel_event, deadline))
                box["value"] = fn(*args, **call_kwargs)
            except BaseException as exc: box["error"] = exc
            finally:
                with self._lock: self._background_cancellations.discard(cancel_event)
                done.set()
        if not self.submit_background(lambda: caller_context.run(invoke)):
            with self._lock: self._background_cancellations.discard(cancel_event)
            return False, None
        if not done.wait(timeout):
            cancel_event.set()
            return False, None
        if "error" in box:
            raise box["error"]
        return True, box.get("value")

    @staticmethod
    def _control_kwargs(fn: Callable, cancel_event: threading.Event, deadline: float) -> dict:
        try:
            params = inspect.signature(fn).parameters
            variadic = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        except (TypeError, ValueError):
            return {}
        result = {}
        if "cancel_event" in params or variadic: result["cancel_event"] = cancel_event
        if "deadline" in params or variadic: result["deadline"] = deadline
        return result

    def cancel(self, turn_id: str) -> bool:
        row = self._turns.get(turn_id)
        if not row or row["status"] in ("done", "error", "cancelled"):
            return False
        for item in list(self._fg.queue):
            if item[0] == turn_id:
                item[3].set()
                row["status"] = "cancelled"
                getattr(self, "_turn_events", {}).get(turn_id, threading.Event()).set()
                self.emit("turn.cancelled", turn_id)
                getattr(self, "_foreground_events", {}).get(turn_id, threading.Event()).set()
                return True
        # Running turn's cancellation token is tracked separately.
        token = getattr(self, "_running", {}).get(turn_id)
        if token:
            token.set()
            row["status"] = "cancelled"
            getattr(self, "_turn_events", {}).get(turn_id, threading.Event()).set()
            getattr(self, "_foreground_events", {}).get(turn_id, threading.Event()).set()
            self.emit("turn.cancelled", turn_id)
            return True
        return False

    def add_event_listener(self, listener: Callable[[dict], None]) -> None:
        with self._lock:
            if listener not in self._event_listeners:
                self._event_listeners.append(listener)

    def remove_event_listener(self, listener: Callable[[dict], None]) -> None:
        with self._lock:
            if listener in self._event_listeners:
                self._event_listeners.remove(listener)

    def bind_idle_coordinator(self, coordinator: Any) -> None:
        self._idle_coordinator = coordinator

    def turn_snapshot(self, turn_id: str) -> dict | None:
        with self._lock:
            row = self._turns.get(turn_id)
            return dict(row) if row else None

    def idle_state_snapshot(self) -> dict[str, Any]:
        """Read internal runtime gates only; external link/voice locks are separate."""
        with self._lock:
            active_turns = [row for row in self._turns.values()
                            if row.get("status") in ("queued", "running", "waiting_action")]
            return {"accepting": self._accepting and not self._closed,
                    "manual": self._manual_mode,
                    "foreground_queue_empty": self._fg.empty(),
                    "active_turns": len(active_turns),
                    "background_queue_empty": self._bg.empty(),
                    "background_busy": bool(getattr(self, "_bg_busy", False))}

    def enter_manual_mode(self) -> None:
        """Cancel prior work and reject all AI/background work until explicitly exited."""
        coordinator = self._idle_coordinator
        admission = coordinator.activity_start("manual_mode") if coordinator is not None else None
        with self._lock:
            self._manual_mode = True
            for token in list(self._background_cancellations): token.set()
            if getattr(self, "_idle_cancel", None): self._idle_cancel.set()
            # Leave queued wrappers in place: call_background waiters rely on
            # each wrapper running once to observe its cancelled token and signal completion.
            while True:
                try: item = self._fg.get_nowait()
                except queue.Empty: break
                if item is not None:
                    turn_id, _text, _force, cancel, _history = item
                    cancel.set()
                    row = self._turns.get(turn_id)
                    if row: row["status"] = "cancelled"
                    getattr(self, "_turn_events", {}).get(turn_id, threading.Event()).set()
                    getattr(self, "_foreground_events", {}).get(turn_id, threading.Event()).set()
                    self.emit("turn.cancelled", turn_id)
                self._fg.task_done()
            for turn_id, row in list(self._turns.items()):
                if row.get("status") in ("running", "waiting_action"):
                    self.cancel(turn_id)
            clear_pending = getattr(self.pipeline, "clear_pending_actions", None)
            if callable(clear_pending): clear_pending()
            # This cancels AI work and stops any prior device action, but it is
            # not a user-requested global stop for the new manual lease.
            self.emit("manual_mode.enter", data={"source": "manual_mode_entry"})
        if coordinator is not None:
            coordinator.activity_end(admission, "manual_mode_entered")

    def exit_manual_mode(self) -> None:
        with self._lock:
            clear_pending = getattr(self.pipeline, "clear_pending_actions", None)
            if callable(clear_pending): clear_pending()
            self._manual_mode = False
        coordinator = self._idle_coordinator
        if coordinator is not None:
            coordinator.notify_state("manual_mode_exit")

    @property
    def manual_mode(self) -> bool:
        with self._lock:
            return self._manual_mode

    def stop(self) -> None:
        """Cancel current and queued work while keeping the runtime reusable."""
        coordinator = self._idle_coordinator
        admission = coordinator.activity_start("runtime_stop") if coordinator is not None else None
        with self._lock:
            for token in list(self._background_cancellations):
                token.set()
            idle_cancel = getattr(self, "_idle_cancel", None)
            if idle_cancel: idle_cancel.set()
            while True:
                try: item = self._fg.get_nowait()
                except queue.Empty: break
                if item is not None:
                    turn_id, _text, _force, cancel, _history = item
                    cancel.set()
                    row = self._turns.get(turn_id)
                    if row: row["status"] = "cancelled"
                    self._turn_events.get(turn_id, threading.Event()).set()
                    self._foreground_events.get(turn_id, threading.Event()).set()
                    self.emit("turn.cancelled", turn_id)
                self._fg.task_done()
            for turn_id, row in list(self._turns.items()):
                if row["status"] in ("running", "waiting_action"):
                    self.cancel(turn_id)
            clear_pending = getattr(self.pipeline, "clear_pending_actions", None)
            if callable(clear_pending):
                clear_pending()
            self.emit("stop", data={"source": "global_stop"})
        if coordinator is not None:
            coordinator.activity_end(admission, "runtime_stopped")

    def turns(self, limit: int = 50) -> list[dict]:
        with self._lock:
            rows = [{k: v for k, v in row.items() if not k.startswith("_")}
                    for row in list(self._turns.values())[-max(1, min(500, limit)):]][::-1]
        if self._conversation_journal is not None and len(rows) < limit:
            seen = {r['turn_id'] for r in rows}
            try:
                for saved in self.conversation_records(100):
                    if saved['turn_id'] in seen:
                        continue
                    rows.append({'turn_id': saved['turn_id'], 'text': saved.get('input_text', ''),
                        'status': saved.get('status', 'done'), 'created_at': saved.get('created_at'),
                        'result': {'reply_text': saved.get('reply_text', ''), 'metrics': saved.get('metrics', {})},
                        'metrics': saved.get('metrics', {}), 'error': None, 'persisted': True})
                    if len(rows) >= limit:
                        break
            except (ValueError, OSError):
                pass
        return rows

    def turn_status(self, turn_id: str) -> str | None:
        with self._lock:
            row = self._turns.get(turn_id)
            return row.get("status") if row else None

    def state(self) -> dict:
        alive = all(thread.is_alive() for thread in self._threads)
        return {"ready": bool(self._accepting and alive and not self._closed),
                "accepting": self._accepting, "foreground_queue": self._fg.qsize(),
                "background_queue": self._bg.qsize(), "foreground_worker": self._threads[0].is_alive(),
                "background_worker": self._threads[1].is_alive()}

    def wait_turn(self, turn_id: str, timeout: float | None = None) -> dict | None:
        event = getattr(self, "_turn_events", {}).get(turn_id)
        if event is None or not event.wait(timeout):
            return None
        with self._lock:
            return dict(self._turns.get(turn_id, {}))

    def wait_foreground(self, turn_id: str, timeout: float | None = None) -> dict | None:
        """Wait for the reply while an optional background action can continue."""
        event = getattr(self, "_foreground_events", {}).get(turn_id)
        if event is None or not event.wait(timeout):
            return None
        with self._lock:
            row = self._turns.get(turn_id)
            return dict(row) if row else None

    def events_after(self, cursor: int = 0, timeout: float = 0) -> tuple[list[dict], bool]:
        with self._changed:
            oldest = self._events[0]["id"] if self._events else self._event_id + 1
            stale = cursor < oldest - 1 or cursor > self._event_id
            if timeout and not stale and (not self._events or self._events[-1]["id"] <= cursor):
                self._changed.wait(timeout)
                oldest = self._events[0]["id"] if self._events else self._event_id + 1
                stale = cursor < oldest - 1 or cursor > self._event_id
            return ([{"id": self._event_id, "type": "resync", "turn_id": None,
                      "stream_id": self._stream_id, "time": self._time(), "data": {}}] if stale else
                    [dict(e) for e in self._events if e["id"] > cursor]), bool(stale)

    def close(self, timeout: float = 125.0) -> None:
        """Stop accepting, cancel work, and wait a bounded remote-call budget.

        A non-cooperative external client must not hang process shutdown forever.
        Callers must leave the database open if this raises because a worker is
        still alive.
        """
        deadline = time.monotonic() + max(0.0, timeout)
        with self._lock:
            if self._closed:
                return
            self._accepting = False
        self.stop()
        for q in (self._fg, self._bg):
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("runtime tasks did not drain before shutdown deadline")
                try:
                    q.put(None, timeout=min(0.1, remaining))
                    break
                except queue.Full:
                    continue
        for thread in self._threads:
            thread.join(max(0.0, deadline - time.monotonic()))
        if any(thread.is_alive() for thread in self._threads):
            raise TimeoutError("runtime worker did not stop before shutdown deadline")
        # Source-backed workers (such as the optional fact index) must close
        # only after foreground/background users have drained.  If this times
        # out, propagate it so run_robot keeps the source DB open.
        close_pipeline = getattr(self.pipeline, "close_fact_index", None)
        if not callable(close_pipeline):
            close_pipeline = getattr(self.pipeline, "close", None)
        if callable(close_pipeline):
            close_pipeline(timeout=max(0.0, deadline - time.monotonic()))
        self._closed = True

    def _worker(self, q: queue.Queue, background: bool) -> None:
        while True:
            item = q.get()
            if item is None:
                q.task_done(); return
            try:
                turn_id = None
                if background:
                    fn, args, kwargs = item
                    self._bg_busy = True
                    try: fn(*args, **kwargs)
                    finally: self._bg_busy = False
                    continue
                turn_id, text, force, cancel, history = item
                with self._lock:
                    row = self._turns.get(turn_id)
                    if not row or cancel.is_set():
                        if row:
                            row["status"] = "cancelled"
                            self._turn_events[turn_id].set()
                            self.emit("turn.cancelled", turn_id)
                        continue
                    row["status"] = "running"
                    row.setdefault("metrics", {})["queue_ms"] = round((time.perf_counter() - row.pop("_queued_mono")) * 1000, 2)
                    self._running = getattr(self, "_running", {})
                    self._running[turn_id] = cancel
                self.emit("turn.started", turn_id)
                from llm_cloud import track_turn_usage
                with track_turn_usage() as usage:
                    process_kwargs = {"force_agent": force, "history": history, "turn_id": turn_id,
                                      "emit": lambda kind, data=None: self.emit(kind, turn_id, data),
                                      "cancel_event": cancel}
                    if getattr(self.pipeline, "accepts_source_metadata", False):
                        process_kwargs["source"] = row.get("_source", "text")
                    result = self.pipeline.process(text, **process_kwargs)
                body = dataclasses.asdict(result) if dataclasses.is_dataclass(result) else result
                if isinstance(body, dict):
                    queue_ms = row.get("metrics", {}).get("queue_ms")
                    diagnostic_keys = {
                        "action_status", "action_rejection_reason", "required_action_missing",
                        "action_rejections", "steps_exhausted", "explicit_action_decline",
                        "reason", "action_result_status", "eye_selection", "eye_expression",
                        "action_plan", "action_plan_status", "action_plan_reason", "action_intent",
                    }
                    body.setdefault("metrics", {}).update({
                        key: value for key, value in row.get("metrics", {}).items()
                        if key == "queue_ms" or key.startswith("agent_") or key in diagnostic_keys
                    })
                    if queue_ms is not None and "first_token_ms" in body["metrics"]:
                        body["metrics"]["first_token_ms"] = round(body["metrics"]["first_token_ms"] + queue_ms, 2)
                    if queue_ms is not None and "total_ms" in body["metrics"]:
                        body["metrics"]["total_ms"] = round(body["metrics"]["total_ms"] + queue_ms, 2)
                    if "provider_attempts" in usage or usage.get("calls"):
                        body["metrics"]["tokens"] = dict(usage)
                if cancel.is_set():
                    with self._lock:
                        row.update(status="cancelled", result=body, metrics=body.get("metrics", {}))
                        self._turn_events[turn_id].set()
                    self.emit("turn.cancelled", turn_id)
                    continue
                with self._lock:
                    row.update(result=body)
                    row.setdefault("metrics", {}).update(body.get("metrics", body.get("timings", {})))
                self.emit("reply.done", turn_id, {"result": body})
                getattr(self, "_foreground_events", {}).get(turn_id, threading.Event()).set()
                with self._lock:
                    waiting = bool(row.get("_waiting_action"))
                    completed = bool(row.get("_agent_finished"))
                    if not waiting:
                        row["status"] = "done"
                if not waiting:
                    with self._lock: self._turn_events[turn_id].set()
                    self.emit("turn.done", turn_id)
                elif completed:
                    with self._lock:
                        row["status"] = "done"
                        self._turn_events[turn_id].set()
            except Exception as exc:
                if not background:
                    with self._lock:
                        row = self._turns.get(turn_id)
                        cancelled = bool(row and row.get("status") == "cancelled")
                        if row and not cancelled: row.update(status="error", error=str(exc))
                    if not cancelled:
                        self.emit("turn.error", turn_id, {"error": str(exc)})
            finally:
                if not background and turn_id and self._conversation_journal is not None:
                    try:
                        with self._lock:
                            snapshot = json.loads(json.dumps(self._turns.get(turn_id, {})))
                        if snapshot:
                            self._conversation_journal.record(snapshot)
                    except Exception:
                        # A diagnostics disk failure must not interrupt conversation.
                        pass
                if not background and turn_id:
                    final_row = getattr(self, "_turns", {}).get(turn_id, {})
                    if final_row.get("status") != "waiting_action":
                        getattr(self, "_turn_events", {}).get(turn_id, threading.Event()).set()
                    getattr(self, "_foreground_events", {}).get(turn_id, threading.Event()).set()
                if not background and turn_id and not getattr(self, "_turns", {}).get(turn_id, {}).get("_waiting_action"):
                    getattr(self, "_running", {}).pop(turn_id, None)
                if background:
                    coordinator = self._idle_coordinator
                    if coordinator is not None:
                        coordinator.notify_state("background_completed")
                q.task_done()
