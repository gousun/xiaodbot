"""Idle visual observation for continuous sessions (stage 2).

One observation every ``interval_sec`` at most (default 10 s), and only inside
the wake session that produced it. The observer never touches dialogue history,
never authorises motion, and never plays audio itself: the host hands it four
bounded capabilities:

    request_frame(budget)  -> FrameSample | None   (host opens the camera gap)
    decide(questions, frame)-> typed answers | None
    describe(frame)        -> text | None           (cloud text model)
    speak(text)            -> bool                  (False = no ownership)

Everything is checked against the session epoch and the frame's own timestamp,
so a late answer or an old image can never be presented as "now".
"""
from __future__ import annotations

import inspect
import math
import threading
import time as _time
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

__all__ = ["FrameSample", "IdleObserver", "ObservationPolicy", "adapt_camera_frame",
           "build_questions"]

DEFAULT_INTERVAL_SEC = 10.0
DEFAULT_COOLDOWN_SEC = 20.0
DEFAULT_MAX_FRAME_AGE_SEC = 5.0
FRAME_FUTURE_TOLERANCE_SEC = 0.5


def _clamp(value: Any, low: float, high: float, default: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    number = float(value)
    if not math.isfinite(number):
        return default
    return max(low, min(high, number))


@dataclass(frozen=True)
class ObservationPolicy:
    interval_sec: float = DEFAULT_INTERVAL_SEC
    cooldown_sec: float = DEFAULT_COOLDOWN_SEC
    max_frame_age_sec: float = DEFAULT_MAX_FRAME_AGE_SEC
    min_speak_confidence: float = 0.55
    frame_budget_sec: float = 1.0
    enabled: bool = True

    def normalized(self) -> "ObservationPolicy":
        return ObservationPolicy(
            interval_sec=_clamp(self.interval_sec, 1.0, 300.0, DEFAULT_INTERVAL_SEC),
            cooldown_sec=_clamp(self.cooldown_sec, 0.0, 600.0, DEFAULT_COOLDOWN_SEC),
            max_frame_age_sec=_clamp(self.max_frame_age_sec, 0.5, 30.0,
                                     DEFAULT_MAX_FRAME_AGE_SEC),
            min_speak_confidence=_clamp(self.min_speak_confidence, 0.0, 1.0, 0.55),
            frame_budget_sec=_clamp(self.frame_budget_sec, 0.2, 3.0, 1.0),
            enabled=bool(self.enabled))


@dataclass(frozen=True)
class FrameSample:
    sequence: int
    captured_at: float
    image: Any = None


def build_questions() -> dict[str, dict[str, Any]]:
    """One image-carrying request; two judgments, no free text."""
    return {
        "should_speak": {
            "type": "noul",
            "instructions": (
                "只看这张图和当前会话：此刻主动开口是否真的有价值？"
                "用户没在说话时，安静通常是更好的选择；只有在出现明显新信息"
                "（有人进入、环境变化、安全相关）时才选 true。"
            ),
            "criteria": {"true": "值得主动开口。", "false": "保持安静。"},
        },
        "topic": {
            "type": "choice",
            "instructions": "若刚才选 true，这次开口最接近哪一类；否则选 no_topic。",
            "criteria": {"no_topic": "不说话。", "person_present": "有人进入或看向机器人。",
                         "environment_change": "环境出现可见变化。",
                         "care_reminder": "与该用户偏好/提醒有关。"},
        },
    }


class _ObservationCancel:
    """Local reset/close cancellation combined with the owning voice task."""

    def __init__(self, parent: Any = None) -> None:
        self._local = threading.Event()
        self._parent = parent

    def is_set(self) -> bool:
        try:
            parent_set = bool(self._parent is not None and self._parent.is_set())
        except Exception:
            parent_set = True
        return self._local.is_set() or parent_set

    def set(self) -> None:
        # Never cancel the whole voice task when reset/close only means this
        # observer attempt should stop.
        self._local.set()

    def wait(self, timeout: float | None = None) -> bool:
        return self._local.wait(timeout)


class IdleObserver:
    """Throttled, session-scoped observation with explicit give-way rules."""

    def __init__(self, *, request_frame: Callable[[float], FrameSample | None],
                 decide: Callable[[Mapping[str, Any], FrameSample], Mapping[str, Any] | None],
                 describe: Callable[[FrameSample], str | None],
                 speak: Callable[[str], bool],
                 policy: ObservationPolicy | None = None,
                 clock: Callable[[], float] | None = None,
                 busy: Callable[[], bool] | None = None,
                 is_current: Callable[[int], bool] | None = None,
                 max_tail_workers: int = 1,
                 decision_budget_sec: float = 3.0,
                 direct_reply: Callable[..., Any] | None = None) -> None:
        import time

        self._request_frame = request_frame
        self._decide = decide
        self._describe = describe
        self._direct_reply = direct_reply
        self._last_utterance = None
        self._speak = speak
        self._policy = (policy or ObservationPolicy()).normalized()
        self._clock = clock if callable(clock) else time.monotonic
        self._busy = busy
        self._is_current = is_current
        self._questions = build_questions()
        self._last_attempt = float("-inf")
        self._last_spoken: float | None = None
        self._last_sequence = -1
        self._last_reason = "idle"
        self._last_event = None
        self._counters = {"attempts": 0, "spoken": 0, "skips": 0,
                          "frames_consumed": 0, "tails": 0}
        self._tail_lock = threading.Lock()
        self._tails = 0
        self._max_tail_workers = max(1, int(max_tail_workers))
        # The decision runs inside the single background job, so it gets its
        # own bounded budget instead of sharing the (1 s) idle-gap budget.
        self._decision_budget = max(0.2, float(decision_budget_sec))
        self._tail_cancels: set[threading.Event] = set()
        self._closed = False
        self._last_event: dict[str, Any] | None = None

    # ------------------------------------------------------------------ state

    def status(self) -> dict[str, Any]:
        return {"enabled": self._policy.enabled,
                "reply_mode": "direct_llm" if self._direct_reply is not None else "decision_then_describe",
                "interval_sec": self._policy.interval_sec,
                "cooldown_sec": self._policy.cooldown_sec,
                "max_frame_age_sec": self._policy.max_frame_age_sec,
                "last_reason": self._last_reason,
                "last_sequence": self._last_sequence,
                "decision_budget_sec": self._decision_budget,
                **self._counters}

    def reset(self, now: float | None = None) -> None:
        """Called on session start/end: no image, answer or cooldown survives it.

        ``now`` only documents the moment of the reset; the throttle and the
        cooldown both start from "never", so the new session may look at once.
        """
        _ = now
        # Cancel work, but do not free its slot: a non-cooperative callback
        # still occupies a real worker until it returns.
        with self._tail_lock:
            for cancel in tuple(self._tail_cancels):
                cancel.set()
        self._last_attempt = float("-inf")
        self._last_spoken: float | None = None
        self._last_sequence = -1
        self._last_reason = "idle"
        self._last_utterance = None

    # ------------------------------------------------------------------- tick

    def tick(self, *, session_epoch: int, active: bool,
             deadline: float | None = None,
             cancel_event: Any = None) -> list[dict[str, Any]]:
        """One throttled observation attempt.

        ``deadline`` is the caller's (idle-gap) wall-clock bound: it threads
        through the frame request and the decision, so the caller's worker is
        never held past its budget. The slow describe + speak tail runs on a
        background daemon thread and carries ``session_epoch`` unchanged -- the
        host refuses it at its queue gate if the session moved on.
        """
        if not self._policy.enabled or not active:
            return []
        if cancel_event is not None and cancel_event.is_set():
            return self._skip("cancelled")
        with self._tail_lock:
            if self._closed:
                return self._skip("closed")
            if self._tails >= self._max_tail_workers:
                return self._skip("tail_capacity")
        now = self._clock()
        if now - self._last_attempt < self._policy.interval_sec:
            return []                      # the common case: stay silent
        if self._busy is not None and self._busy():
            return self._skip("busy")
        # Fence *before* the camera request: a dead session must not produce
        # even a single frame request.
        if not self._same_session(session_epoch):
            return self._skip("stale_session")
        if self._busy is not None and self._busy():
            return self._skip("busy")
        cancel = _ObservationCancel(cancel_event)
        with self._tail_lock:
            if self._closed:
                return self._skip("closed")
            # Track the synchronous fetch/decision phase too; reset/close can
            # interrupt a cooperative callback before the tail is spawned.
            self._tail_cancels.add(cancel)
        # Claim the slot before any I/O so failures still count against the
        # 10-second budget instead of retrying every loop.
        self._last_attempt = now
        self._counters["attempts"] += 1
        frame_budget = self._policy.frame_budget_sec
        if deadline is not None:
            frame_budget = max(0.05, min(frame_budget, deadline - now))
        if (self._closed_or_cancelled(cancel) or not self._same_session(session_epoch)):
            return self._skip("stale_session", cancel_event=cancel)
        frame = self._call_owned(self._request_frame, (frame_budget,),
                                  session_epoch=session_epoch, cancel_event=cancel,
                                  deadline=deadline)
        if not isinstance(frame, FrameSample):
            return self._skip("no_frame", cancel_event=cancel)
        if cancel.is_set() or not self._same_session(session_epoch):
            return self._skip("stale_session", cancel_event=cancel)
        # Fetching the frame takes real time: measure age against *now*, not the
        # pre-fetch instant (which made fresh frames look like the future).
        now = self._clock()
        rejection = self._frame_rejection(frame, now)
        if rejection is not None:
            return self._skip(rejection, cancel_event=cancel)
        if self._busy is not None and self._busy():
            return self._skip("user_preempted", cancel_event=cancel)
        if self._closed_or_cancelled(cancel) or not self._same_session(session_epoch):
            return self._skip("stale_session", cancel_event=cancel)
        # The sequence is consumed the moment the frame is accepted as this
        # observation, whether or not anything is spoken later: a provider that
        # offers the same sequence again must not get a second adjudication.
        self._last_sequence = frame.sequence
        self._counters["frames_consumed"] = self._counters.get("frames_consumed", 0) + 1
        if self._closed_or_cancelled(cancel) or not self._same_session(session_epoch):
            return self._skip("stale_session", cancel_event=cancel)
        if self._busy is not None and self._busy():
            return self._skip("user_preempted", cancel_event=cancel)
        if self._direct_reply is not None:
            if not self._spawn_tail(frame, session_epoch, 1.0, None, cancel):
                return self._skip('tail_capacity', cancel_event=cancel)
            return [{'action': 'replying', 'sequence': frame.sequence, 'session_epoch': session_epoch}]
        answers = self._call_decide(frame, deadline, session_epoch, cancel)
        if cancel.is_set() or not self._same_session(session_epoch):
            return self._skip("stale_session", cancel_event=cancel)
        if not isinstance(answers, Mapping):
            return self._skip("decision_unavailable", cancel_event=cancel)
        confidence = _prob(answers.get("should_speak"))
        if confidence is None:
            return self._skip("decision_incomplete", cancel_event=cancel)
        if confidence < self._policy.min_speak_confidence:
            return self._skip("below_threshold", cancel_event=cancel)
        if (self._last_spoken is not None
                and now - self._last_spoken < self._policy.cooldown_sec):
            return self._skip("cooldown", cancel_event=cancel)
        if self._busy is not None and self._busy():
            return self._skip("user_preempted", cancel_event=cancel)
        if not self._same_session(session_epoch):
            return self._skip("stale_session", cancel_event=cancel)
        if deadline is not None and self._clock() >= deadline:
            return self._skip("gap_budget_exceeded", cancel_event=cancel)
        # Slow cloud description + playback prep must not hold the caller's
        # worker (the voice gap): finish on a daemon thread carrying the
        # session ownership captured here, never a re-read "current" one.
        if not self._spawn_tail(frame, session_epoch, confidence,
                                _choice(answers.get("topic")), cancel):
            return self._skip("tail_capacity", cancel_event=cancel)
        return [{"action": "describing", "sequence": frame.sequence,
                 "confidence": confidence, "session_epoch": session_epoch}]

    def tick_async(self, *, session_epoch: int, active: bool = True,
                   deadline: float | None = None,
                   cancel_event: Any = None) -> list[dict[str, Any]]:
        """Gap-friendly observation: bounded frame fetch, then one async job.

        The voice idle gap may only spend its small budget on sampling/delivery;
        the (slower) typed decision plus the cloud description run inside the
        *same single-slot* background job, each with its own bounded budget and
        the original session/cancel/frame-age fences. The slot is claimed before
        any I/O and is only released by the job itself, so reset/new session can
        cancel the work but never free a slot that is still running.
        """
        if not self._policy.enabled or not active:
            return []
        if cancel_event is not None and cancel_event.is_set():
            return self._skip("cancelled")
        # Capacity is checked before the throttle so a caller during a running
        # job always sees the honest "single slot busy" reason.
        with self._tail_lock:
            if self._closed:
                return self._skip("closed")
            if self._tails >= self._max_tail_workers:
                return self._skip("tail_capacity")
        now = self._clock()
        if now - self._last_attempt < self._policy.interval_sec:
            return []
        if self._busy is not None and self._busy():
            return self._skip("busy")
        if not self._same_session(session_epoch):
            return self._skip("stale_session")
        cancel = _ObservationCancel(cancel_event)
        with self._tail_lock:
            if self._closed:
                return self._skip("closed")
            if self._tails >= self._max_tail_workers:
                return self._skip("tail_capacity")
            # Claim the one slot before the frame request: a stalled provider
            # still occupies a real worker until it returns.
            self._tails += 1
            self._tail_cancels.add(cancel)
            self._counters["tails"] += 1
        self._last_attempt = now
        self._counters["attempts"] += 1
        released = False
        try:
            frame_budget = self._policy.frame_budget_sec
            if deadline is not None:
                frame_budget = max(0.05, min(frame_budget, deadline - now))
            frame = self._call_owned(self._request_frame, (frame_budget,),
                                      session_epoch=session_epoch,
                                      cancel_event=cancel, deadline=deadline)
            if not isinstance(frame, FrameSample):
                return self._skip("no_frame", cancel_event=cancel)
            if cancel.is_set() or not self._same_session(session_epoch):
                return self._skip("stale_session", cancel_event=cancel)
            rejection = self._frame_rejection(frame, self._clock())
            if rejection is not None:
                return self._skip(rejection, cancel_event=cancel)
            if self._busy is not None and self._busy():
                return self._skip("user_preempted", cancel_event=cancel)
            self._last_sequence = frame.sequence
            self._counters["frames_consumed"] = (
                self._counters.get("frames_consumed", 0) + 1)
            self._spawn_decision_job(frame, session_epoch, cancel)
            released = True
            return [{"action": "replying" if self._direct_reply is not None else "deciding", "sequence": frame.sequence,
                     "session_epoch": session_epoch}]
        finally:
            if not released:
                with self._tail_lock:
                    self._tails -= 1
                    self._tail_cancels.discard(cancel)

    def _spawn_decision_job(self, frame: FrameSample, session_epoch: int,
                            cancel: threading.Event) -> None:
        """Run decision + describe + speak in the already-claimed single slot."""

        def run() -> None:
            try:
                if not self._job_can_continue(session_epoch, cancel):
                    return
                if self._direct_reply is not None:
                    self._finish_tail(frame, session_epoch, 1.0, None, cancel)
                    return
                deadline = self._clock() + self._decision_budget
                answers = self._call_decide(frame, deadline, session_epoch, cancel)
                if not self._job_can_continue(session_epoch, cancel):
                    return
                if not isinstance(answers, Mapping):
                    self._skip("decision_unavailable", cancel_event=cancel)
                    return
                confidence = _prob(answers.get("should_speak"))
                if confidence is None:
                    self._skip("decision_incomplete", cancel_event=cancel)
                    return
                if confidence < self._policy.min_speak_confidence:
                    self._skip("below_threshold", cancel_event=cancel)
                    return
                now = self._clock()
                if (self._last_spoken is not None
                        and now - self._last_spoken < self._policy.cooldown_sec):
                    self._skip("cooldown", cancel_event=cancel)
                    return
                # Speech onset during the decision preempts describe entirely.
                if not self._job_can_continue(session_epoch, cancel):
                    return
                self._finish_tail(frame, session_epoch, confidence,
                                  _choice(answers.get("topic")), cancel)
            except Exception:
                self._skip("async_observation_error", cancel_event=cancel)
            finally:
                with self._tail_lock:
                    self._tails -= 1
                    self._tail_cancels.discard(cancel)

        threading.Thread(target=run, name="idle-observe-job", daemon=True).start()

    def _job_can_continue(self, session_epoch: int, cancel: threading.Event) -> bool:
        if self._closed_or_cancelled(cancel) or not self._same_session(session_epoch):
            self._skip("stale_session", cancel_event=cancel)
            return False
        if self._busy is not None and self._busy():
            self._skip("user_preempted", cancel_event=cancel)
            return False
        return True

    @staticmethod
    def _call_owned(callback: Callable[..., Any], args: tuple[Any, ...], **kwargs: Any) -> Any:
        try:
            parameters = inspect.signature(callback).parameters
            accepts_any = any(p.kind is inspect.Parameter.VAR_KEYWORD
                              for p in parameters.values())
            supplied = {key: value for key, value in kwargs.items()
                        if accepts_any or key in parameters}
        except (TypeError, ValueError):
            supplied = {}
        return callback(*args, **supplied)

    def _call_decide(self, frame: FrameSample, deadline: float | None,
                     session_epoch: int, cancel_event: threading.Event) -> Any:
        return self._call_owned(self._decide, (self._questions, frame),
                                deadline=deadline, session_epoch=session_epoch,
                                cancel_event=cancel_event)

    def _spawn_tail(self, frame: FrameSample, session_epoch: int,
                    confidence: float, topic: str | None,
                    cancel: threading.Event) -> bool:
        with self._tail_lock:
            if self._closed or self._tails >= self._max_tail_workers:
                cancel.set()
                return False
            self._tails += 1
            self._tail_cancels.add(cancel)
            self._counters["tails"] += 1

        def run() -> None:
            try:
                self._finish_tail(frame, session_epoch, confidence, topic, cancel)
            finally:
                with self._tail_lock:
                    self._tails -= 1
                    self._tail_cancels.discard(cancel)

        threading.Thread(target=run, name="idle-observe-tail", daemon=True).start()
        return True

    def _finish_tail(self, frame: FrameSample, session_epoch: int,
                     confidence: float, topic: str | None,
                     cancel_event: threading.Event) -> None:
        # Revalidate ownership before any cloud description I/O. The same
        # captured token and cancel event are passed to cooperative providers.
        if self._closed_or_cancelled(cancel_event):
            self._skip("closed")
            return
        if not self._same_session(session_epoch):
            self._skip("stale_session")
            return
        if self._busy is not None and self._busy():
            self._skip("user_preempted")
            return
        if self._direct_reply is not None:
            result = self._call_owned(self._direct_reply, (frame,), session_epoch=session_epoch,
                cancel_event=cancel_event, previous_utterance=self._last_utterance,
                deadline=frame.captured_at + self._policy.max_frame_age_sec)
            if (not isinstance(result, Mapping) or set(result) != {'speak', 'text'} or
                    type(result.get('speak')) is not bool or not isinstance(result.get('text'), str)):
                self._skip('reply_unavailable')
                return
            if not result['speak']:
                self._skip('llm_silent')
                return
            text = result['text']
            if not text.strip() or len(text) > 1200:
                self._skip('reply_invalid')
                return
        else:
            text = self._call_owned(self._describe, (frame,), session_epoch=session_epoch,
                                    cancel_event=cancel_event,
                                    deadline=frame.captured_at + self._policy.max_frame_age_sec)
        if cancel_event.is_set() or not self._same_session(session_epoch):
            self._skip("stale_session")
            return
        clean = str(text or '').strip() if self._direct_reply is not None else " ".join(str(text or "").split())[:600]
        if not clean:
            self._skip("describe_failed")
            return
        if self._busy is not None and self._busy():
            self._skip("user_preempted")
            return
        if not self._same_session(session_epoch):
            self._skip("stale_session")
            return
        # Deciding and describing can take seconds: the image must still be
        # fresh *now*, right before it would be presented as "the current scene".
        now = self._clock()
        age = now - frame.captured_at
        if not math.isfinite(age):
            self._skip("frame_timestamp_invalid")
            return
        if age < -FRAME_FUTURE_TOLERANCE_SEC:
            self._skip("frame_timestamp_future")
            return
        if age > self._policy.max_frame_age_sec:
            self._skip("frame_age_exceeded")
            return
        if self._last_spoken is not None and now - self._last_spoken < self._policy.cooldown_sec:
            self._skip('cooldown')
            return
        # The epoch captured at observation start travels with the request;
        # a host that has moved on refuses it at its own queue gate.
        if not self._speak(clean, session_epoch):
            self._skip("speech_owner_unavailable")
            return
        self._last_spoken = now
        self._last_utterance = clean
        self._last_reason = "spoken"
        self._counters["spoken"] += 1
        self._last_event = {"action": "spoken", "text": clean,
                            "sequence": frame.sequence, "confidence": confidence,
                            "topic": topic, "session_epoch": session_epoch}

    def busy_slot(self) -> bool:
        """True while the single observation job (decision+describe) runs."""
        with self._tail_lock:
            return self._tails > 0

    def drain(self, timeout: float = 2.0) -> bool:
        """Wait for background tails to finish (test/host shutdown helper)."""
        deadline = _time.monotonic() + max(0.0, float(timeout))
        while _time.monotonic() < deadline:
            with self._tail_lock:
                if self._tails == 0:
                    return True
            _time.sleep(0.01)
        with self._tail_lock:
            return self._tails == 0

    def close(self, timeout: float = 0.2) -> bool:
        """Cancel outstanding tails and wait at most ``timeout`` seconds."""
        with self._tail_lock:
            self._closed = True
            for cancel in tuple(self._tail_cancels):
                cancel.set()
        return self.drain(timeout)

    def _closed_or_cancelled(self, cancel_event: threading.Event | None) -> bool:
        with self._tail_lock:
            return self._closed or (cancel_event is not None and cancel_event.is_set())

    # ---------------------------------------------------------------- helpers

    def _same_session(self, session_epoch: int) -> bool:
        if self._is_current is None:
            return True
        try:
            return bool(self._is_current(session_epoch))
        except Exception:
            return False

    def _skip(self, reason: str, *, cancel_event: threading.Event | None = None) -> list[dict[str, Any]]:
        if cancel_event is not None:
            with self._tail_lock:
                self._tail_cancels.discard(cancel_event)
        self._last_reason = reason
        self._counters["skips"] += 1
        return [{"action": "skipped", "reason": reason}]

    def _frame_rejection(self, frame: FrameSample, now: float) -> str | None:
        captured = frame.captured_at
        if isinstance(captured, bool) or not isinstance(captured, (int, float)):
            return "frame_timestamp_missing"
        captured = float(captured)
        if not math.isfinite(captured):
            return "frame_timestamp_invalid"
        age = now - captured
        if age < -FRAME_FUTURE_TOLERANCE_SEC:
            return "frame_timestamp_future"
        if age > self._policy.max_frame_age_sec:
            return "frame_age_exceeded"
        sequence = frame.sequence
        if isinstance(sequence, bool) or not isinstance(sequence, int):
            return "frame_sequence_missing"
        if sequence <= self._last_sequence:
            return "stale_frame"
        return None


def adapt_camera_frame(frame_like: Any, *, clock: Callable[[], float] | None = None,
                       image: Any = None) -> FrameSample | None:
    """Convert a production ``CameraFrame`` into a ``FrameSample``.

    Production ``device_camera.CameraFrame.fetched_at`` is written from
    ``time.monotonic`` (``raw_received_at``), so the capture instant is
    ``fetched_at - frame_age_ms/1000`` on that same monotonic base -- the exact
    conversion the review asked for. A datetime ``fetched_at`` (wall clock) is
    mapped onto the injectable clock's base instead. A static age field is
    therefore never treated as "permanently fresh": every consumer re-checks
    the age against a re-read clock. Returns ``None`` for unusable input.
    """
    if isinstance(frame_like, FrameSample):
        return frame_like
    getter = (lambda name, default=None: getattr(frame_like, name, default)
              if not isinstance(frame_like, Mapping) else frame_like.get(name, default))
    sequence = getter("sequence")
    if isinstance(sequence, bool) or not isinstance(sequence, int):
        return None
    tick = clock if callable(clock) else _time.monotonic
    age_ms = getter("frame_age_ms", 0)
    age_ms = age_ms if isinstance(age_ms, (int, float)) and not isinstance(age_ms, bool) else 0
    fetched_at = getter("fetched_at")
    captured_at: float | None = None
    if isinstance(fetched_at, bool):
        fetched_at = None
    if isinstance(fetched_at, (int, float)):
        # monotonic base (production path): direct reconstruction.
        captured_at = float(fetched_at) - max(0.0, float(age_ms)) / 1000.0
    elif hasattr(fetched_at, "timestamp") and callable(fetched_at.timestamp):
        try:
            captured_wall = float(fetched_at.timestamp()) - max(0.0, float(age_ms)) / 1000.0
        except (ValueError, OSError):
            captured_wall = None
        if captured_wall is not None:
            wall_age = max(0.0, _time.time() - captured_wall)
            captured_at = tick() - wall_age
    if captured_at is None:
        # Only a dict-style captured_at remains; anything else is unusable.
        direct = getter("captured_at")
        if isinstance(direct, bool) or not isinstance(direct, (int, float)):
            return None
        captured_at = float(direct)
    body = image if image is not None else getter("jpeg", getter("image"))
    return FrameSample(sequence=sequence, captured_at=captured_at, image=body)


def _prob(entry: Any) -> float | None:
    if not isinstance(entry, Mapping):
        return None
    value = entry.get("noul")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number) or number < 0.0 or number > 1.0:
        return None
    return number


def _choice(entry: Any) -> str | None:
    if not isinstance(entry, Mapping):
        return None
    value = entry.get("choice")
    return value if isinstance(value, str) and value else None
