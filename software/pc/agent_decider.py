"""Clef-flash typed decision layer for the trial pipeline (stage 2).

The model answers *typed questions only*: ``noul`` / ``choice`` / ``score`` with
probabilities. It never produces dialogue text and never supplies tool
arguments. This module turns those answers into a small, fixed set of booleans,
and a separate, program-side builder derives the (whitelisted) tool parameters
from the current turn text.

Design rules enforced here:
  * one request per turn, several judgments merged (use_camera /
    end_session / retrieve_memory);
  * bounded budget: the adapter's own timeout plus a caller-provided deadline;
  * no credentials or an unreachable service degrades to ``configured=False`` /
    ``available=False`` with a reason -- never to an exception in the turn path;
  * every result carries the ``TurnToken`` it was produced for, so a late answer
    cannot act on a newer turn.
"""
from __future__ import annotations

import inspect
import math
from eye_expressions import EYE_GROUPS, select_eye_group
import threading
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Mapping

__all__ = [
    "AgentDecider",
    "DecisionPolicy",
    "DegradeReason",
    "QUESTIONS_TEMPLATE",
    "TurnDecision",
    "TurnToken",
    "build_questions",
    "build_tool_request",
]

DEFAULT_TIMEOUT_SEC = 2.5
MAX_TIMEOUT_SEC = 8.0
MAX_TEXT_FOR_STATE = 500


class DegradeReason(str, Enum):
    OK = "ok"
    DISABLED = "decider_disabled"
    NOT_CONFIGURED = "clef_not_configured"
    EMPTY_TEXT = "empty_text"
    TIMEOUT = "clef_timeout"
    FAILED = "clef_failed"
    INCOMPLETE = "decision_incomplete"
    STALE_TURN = "stale_turn"
    CANCELLED = "decision_cancelled"
    BUSY = "clef_busy"
    CLOSED = "decider_closed"


@dataclass(frozen=True, order=True)
class TurnToken:
    """Which session/turn a decision belongs to."""

    session_epoch: int
    turn_id: str

    def as_dict(self) -> dict[str, Any]:
        return {"session_epoch": self.session_epoch, "turn_id": self.turn_id}


@dataclass(frozen=True)
class DecisionPolicy:
    timeout_sec: float = DEFAULT_TIMEOUT_SEC
    camera_threshold: float = 0.6
    action_threshold: float = 0.6
    memory_threshold: float = 0.6
    end_threshold: float = 0.75

    def normalized(self) -> "DecisionPolicy":
        def clamp(value: Any, low: float, high: float, default: float) -> float:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return default
            number = float(value)
            if not math.isfinite(number):
                return default
            return max(low, min(high, number))

        return DecisionPolicy(
            timeout_sec=clamp(self.timeout_sec, 0.2, MAX_TIMEOUT_SEC, DEFAULT_TIMEOUT_SEC),
            camera_threshold=clamp(self.camera_threshold, 0.0, 1.0, 0.6),
            action_threshold=clamp(self.action_threshold, 0.0, 1.0, 0.6),
            memory_threshold=clamp(self.memory_threshold, 0.0, 1.0, 0.6),
            end_threshold=clamp(self.end_threshold, 0.0, 1.0, 0.75),
        )


@dataclass(frozen=True)
class TurnDecision:
    token: TurnToken
    configured: bool
    available: bool
    use_camera: bool = False
    plan_action: bool = False
    end_session: bool = False
    retrieve_memory: bool = False
    face_enroll: bool = False
    memory_attribution: bool = False
    eye_expression: str = "neutral"
    eye_expression_confidence: float = 0.0
    eye_expression_reason: str = "default"
    confidence: Mapping[str, float] = field(default_factory=dict)
    reason: str = DegradeReason.OK.value
    latency_ms: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "session_epoch": self.token.session_epoch,
            "turn_id": self.token.turn_id,
            "configured": self.configured,
            "available": self.available,
            "use_camera": self.use_camera,
            "plan_action": self.plan_action,
            "end_session": self.end_session,
            "retrieve_memory": self.retrieve_memory,
            "face_enroll": self.face_enroll,
            "memory_attribution": self.memory_attribution,
            "eye_expression": self.eye_expression,
            "eye_expression_confidence": self.eye_expression_confidence,
            "eye_expression_reason": self.eye_expression_reason,
            "confidence": dict(self.confidence),
            "reason": self.reason,
            "latency_ms": self.latency_ms,
        }


def build_questions(*, include_memory: bool = True,
                    include_enroll: bool = True,
                    include_attribution: bool = False) -> dict[str, dict[str, Any]]:
    """One merged request; typed judgments only, no free text."""
    questions: dict[str, dict[str, Any]] = {
        "use_camera": {
            "type": "noul",
            "instructions": (
                "只看用户这句话：要回答它是否必须依赖当前画面（看到了什么、图像里的字、"
                "物体位置）？普通闲聊与动作指令都不需要。"
            ),
            "criteria": {"true": "需要一张当前图像。", "false": "不需要图像。"},
        },
        "end_session": {
            "type": "noul",
            "instructions": "只看用户这句话：是否在明确要求结束这次对话（不是结束某个动作）。",
            "criteria": {"true": "要求结束会话。", "false": "不要求结束。"},
        },
    }
    if include_memory:
        questions["retrieve_memory"] = {
            "type": "noul",
            "instructions": "只看用户这句话：是否在问过去的事实、偏好或经历，需要检索长期记忆。",
            "criteria": {"true": "需要检索记忆。", "false": "不需要。"},
        }
    if include_enroll:
        questions["face_enroll"] = {
            "type": "noul",
            "instructions": (
                "只看用户这句话：是否在明确要求录入/登记人脸（例如“录入一下我的人脸”、"
                "“记住我的脸”）。只是问“你能看到我吗”或一般拍照不算。"
            ),
            "criteria": {"true": "明确要求开始人脸录入。", "false": "没有要求录入。"},
        }
    # Legacy keyword accepted for callers; ownership is never a model judgment.
    questions["eye_expression"] = {
        "type": "choice",
        "instructions": "根据当前用户话语和最近对话的情绪或场景，为小D选择适宜的眼睛表情。"
            "这只是屏幕表情，不是肢体动作授权；不确定选neutral。安慰用户优先comfort，"
            "不要因为用户难过而表现开心；明显高兴、惊讶、困倦或需要安慰时，应选相应表情并按证据给出置信度，不要习惯性选neutral。"
            "用户禁止肢体动作不等于禁止屏幕表情；只有用户明确要求屏幕不变或保持平静才保持neutral。"
            "不强迫每轮更换表情。只选择固定组。",
        "criteria": dict(EYE_GROUPS),
    }
    return questions


QUESTIONS_TEMPLATE = build_questions()


def _number(entry: Any, field_name: str) -> float | None:
    if not isinstance(entry, Mapping):
        return None
    value = entry.get(field_name)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number) or number < 0.0 or number > 1.0:
        return None
    return number


class _WorkerBusy(RuntimeError):
    """The single worker slot is already occupied."""


class _CallBox:
    """One adapter call's result slot, shared by the worker and its caller."""

    __slots__ = ("done", "result", "error", "published")

    def __init__(self) -> None:
        self.done = threading.Event()
        self.result: Any = None
        self.error: BaseException | None = None
        self.published = False


class _BoundedDaemonWorker:
    """Strict single-slot worker running on one daemon thread.

    Exactly one call executes at a time; a second ``submit`` raises
    ``_WorkerBusy`` instead of queueing (no unbounded growth). Because the
    thread is daemonic, a permanently blocked call can never keep the
    interpreter alive, and ``close`` only waits its own timeout.
    """

    def __init__(self, name: str) -> None:
        self._name = name
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._closed = False
        self._idle = threading.Event()
        self._idle.set()

    @property
    def busy(self) -> bool:
        with self._lock:
            return self._thread is not None and self._thread.is_alive()

    def submit(self, fn: Any, *args: Any) -> _CallBox:
        with self._lock:
            if self._closed:
                raise RuntimeError("worker closed")
            if self._thread is not None and self._thread.is_alive():
                raise _WorkerBusy()
            box = _CallBox()
            self._idle.clear()
            thread = threading.Thread(target=self._run, args=(fn, args, box),
                                      name=self._name, daemon=True)
            self._thread = thread
            thread.start()
            return box

    def _run(self, fn: Any, args: tuple, box: _CallBox) -> None:
        try:
            box.result = fn(*args)
        except BaseException as exc:            # noqa: BLE001 - stored, re-raised to caller
            box.error = exc
        finally:
            box.done.set()
            self._idle.set()

    def close(self, timeout: float) -> bool:
        with self._lock:
            self._closed = True
        return self._idle.wait(timeout)


class AgentDecider:
    """Bound Clef decisions to booleans; degrade instead of blocking."""

    def __init__(self, *, adapter: Any = None, policy: DecisionPolicy | None = None,
                 clock: Callable[[], float] | None = None, enabled: bool = True,
                 include_memory: bool = True, excluded_questions: tuple[str, ...] = ()) -> None:
        self._adapter = adapter
        self._policy = (policy or DecisionPolicy()).normalized()
        self._clock = clock if callable(clock) else time.monotonic
        self._enabled = bool(enabled)
        self._questions = build_questions(include_memory=include_memory)
        for name in excluded_questions:
            self._questions.pop(name, None)
        self._calls = 0
        self._degraded = 0
        self._discarded = 0
        self._last_reason = DegradeReason.OK.value
        self._closed = False
        # Strict single-slot worker on one *daemon* thread: at most one adapter
        # call in flight. A non-cooperative adapter may hold the slot, but it can
        # never make the caller block past its budget, never accumulates threads,
        # and never blocks interpreter exit (daemonic).
        self._worker = _BoundedDaemonWorker("clef-decide")
        self._inflight: Any = None
        self._abandoned: list[Any] = []
        self._slot_lock = threading.Lock()

    # ------------------------------------------------------------------ state

    @property
    def configured(self) -> bool:
        """True only when a real adapter is injected (credentials present)."""
        return self._enabled and self._adapter is not None

    @property
    def questions(self) -> dict[str, dict[str, Any]]:
        return {key: dict(value) for key, value in self._questions.items()}

    def status(self) -> dict[str, Any]:
        self._sweep_abandoned()
        with self._slot_lock:
            busy = self._worker.busy
        return {"configured": self.configured, "enabled": self._enabled,
                "calls": self._calls, "degraded": self._degraded,
                "discarded": self._discarded,
                "worker_busy": busy,
                "last_reason": self._last_reason,
                "timeout_sec": self._policy.timeout_sec}

    # ----------------------------------------------------------------- decide

    def decide(self, token: TurnToken, text: Any, *, has_image: bool = False,
               images: list[Any] | None = None,
               deadline: float | None = None,
               cancel_event: Any = None,
               questions: Mapping[str, Any] | None = None,
               dialogue_context: list[dict[str, str]] | None = None) -> TurnDecision:
        """Return a decision for exactly ``token``; never raises.

        ``questions`` lets a caller (e.g. the idle observer) ask its own typed
        judgments through the same bounded machinery; the answers mapping is
        returned in ``confidence`` when no standard key matches.
        """
        started = self._clock()
        clean = " ".join(str(text or "").split())[:MAX_TEXT_FOR_STATE]
        if not self._enabled:
            return self._degrade(token, DegradeReason.DISABLED, started, configured=False)
        if self._closed:
            return self._degrade(token, DegradeReason.CLOSED, started)
        if self._adapter is None:
            return self._degrade(token, DegradeReason.NOT_CONFIGURED, started,
                                 configured=False)
        if not clean:
            return self._degrade(token, DegradeReason.EMPTY_TEXT, started)
        budget = self._policy.timeout_sec
        if deadline is not None:
            remaining = deadline - started
            if remaining <= 0:
                return self._degrade(token, DegradeReason.TIMEOUT, started)
            budget = min(budget, remaining)
        state = {"text": clean, "has_image": bool(has_image),
                 "session_epoch": token.session_epoch, "turn_id": token.turn_id,
                 "budget_sec": round(budget, 3)}
        if isinstance(dialogue_context, list):
            # Typed intent/emotion needs the nearest exchange, not long story
            # bodies. Bound background context separately from the current text.
            state["recent_dialogue"] = [{"role": item["role"], "content": item["content"][:160]}
                for item in dialogue_context[-2:] if isinstance(item, dict) and
                item.get("role") in ("user", "assistant") and isinstance(item.get("content"), str)]
        self._calls += 1
        ask = dict(questions) if isinstance(questions, Mapping) else self._questions
        answers = self._run_bounded(token, state, images if has_image else None,
                                    budget, started, cancel_event, ask)
        if isinstance(answers, TurnDecision):
            return answers                      # already a degraded decision
        if not isinstance(answers, Mapping):
            return self._degrade(token, DegradeReason.INCOMPLETE, started)
        if ask is not self._questions and dict(ask) != dict(self._questions):
            # Custom judgment set (idle observation): keep the raw typed answers
            # so the caller reads should_speak/topic-style keys from confidence.
            elapsed = round(max(0.0, self._clock() - started) * 1000, 2)
            self._last_reason = DegradeReason.OK.value
            return TurnDecision(
                token=token, configured=True, available=True,
                confidence={key: dict(value) if isinstance(value, Mapping) else value
                            for key, value in answers.items()},
                reason=DegradeReason.OK.value, latency_ms=elapsed)
        scores: dict[str, float] = {}
        # Action intent is handled by the local planner and authorization
        # policy. Do not make a cloud judgment a prerequisite for planning.
        for key in ("use_camera", "end_session"):
            if key not in self._questions:
                scores[key] = 0.0
                continue
            value = _number(answers.get(key), "noul")
            if value is None:
                return self._degrade(token, DegradeReason.INCOMPLETE, started)
            scores[key] = value
        if "retrieve_memory" in self._questions:
            value = _number(answers.get("retrieve_memory"), "noul")
            if value is None:
                return self._degrade(token, DegradeReason.INCOMPLETE, started)
            scores["retrieve_memory"] = value
        if "face_enroll" in self._questions:
            # Optional for adapters that answer the original four judgments;
            # a missing answer means "no explicit enrollment request".
            enroll_value = _number(answers.get("face_enroll"), "noul")
            scores["face_enroll"] = enroll_value if enroll_value is not None else 0.0
        eye_name, eye_confidence, eye_reason = select_eye_group(answers.get("eye_expression"))
        elapsed = round(max(0.0, self._clock() - started) * 1000, 2)
        self._last_reason = DegradeReason.OK.value
        return TurnDecision(
            token=token, configured=True, available=True,
            use_camera=scores["use_camera"] >= self._policy.camera_threshold,
            # Retained for callers that still inspect the legacy field. It is
            # intentionally not populated from a cloud score.
            plan_action=False,
            end_session=scores["end_session"] >= self._policy.end_threshold,
            retrieve_memory=scores.get("retrieve_memory", 0.0) >= self._policy.memory_threshold,
            face_enroll=scores.get("face_enroll", 0.0) >= self._policy.camera_threshold,
            memory_attribution=False,
            eye_expression=eye_name, eye_expression_confidence=eye_confidence,
            eye_expression_reason=eye_reason,
            confidence=scores, reason=DegradeReason.OK.value, latency_ms=elapsed)

    def _run_bounded(self, token: TurnToken, state: Mapping[str, Any],
                     images: list[Any] | None, budget: float, started: float,
                     cancel_event: Any = None,
                     questions: Mapping[str, Any] | None = None):
        """Run one adapter call under a real wall-clock bound.

        Returns either the adapter's answers mapping or an already-built
        degraded ``TurnDecision``. Cancellation is checked *before* submission
        (a cancelled turn must not fire a cloud request) and again while
        waiting. The single daemon slot is claimed before submission and
        released only when the call finishes, so a stuck adapter makes later
        turns degrade as ``clef_busy`` instead of piling up threads; a result
        that arrives after its caller gave up is counted as discarded and
        never published.
        """
        if self._cancel_requested(cancel_event):
            return self._degrade(token, DegradeReason.CANCELLED, started)
        with self._slot_lock:
            if self._worker.busy:
                return self._degrade(token, DegradeReason.BUSY, started)
            try:
                transport_cancel = threading.Event()
                box = self._worker.submit(self._adapter_call, state, images,
                                          float(budget),
                                          dict(questions) if questions is not None else None,
                                          transport_cancel)
            except _WorkerBusy:
                return self._degrade(token, DegradeReason.BUSY, started)
            except RuntimeError:
                return self._degrade(token, DegradeReason.CLOSED, started)
            self._inflight = box

        # Poll in small slices so cancel_event is honoured mid-wait.
        wait_deadline = started + budget
        while True:
            if self._cancel_requested(cancel_event):
                transport_cancel.set()
                self._abandon(box)
                return self._degrade(token, DegradeReason.CANCELLED, started)
            remaining = wait_deadline - self._clock()
            if remaining <= 0:
                transport_cancel.set()
                self._abandon(box)
                return self._degrade(token, DegradeReason.TIMEOUT, started)
            if box.done.wait(min(0.05, remaining)):
                break
        with self._slot_lock:
            if self._inflight is box:
                self._inflight = None
        if box.error is not None:
            exc = box.error
            code = getattr(exc, "code", "") or type(exc).__name__
            if isinstance(exc, TimeoutError) or (
                    isinstance(code, str) and "timeout" in code.lower()):
                return self._degrade(token, DegradeReason.TIMEOUT, started)
            return self._degrade(token, DegradeReason.FAILED, started,
                                 detail=str(code)[:60])
        box.published = True
        result = box.result
        if isinstance(result, Mapping):
            return result
        return getattr(result, "answers", None)

    @staticmethod
    def _cancel_requested(cancel_event: Any) -> bool:
        return (cancel_event is not None and getattr(cancel_event, "is_set", None)
                and bool(cancel_event.is_set()))

    def _abandon(self, box: Any) -> None:
        """The caller gave up: the late value must be dropped, not published."""
        with self._slot_lock:
            self._inflight = None
            self._abandoned.append(box)

    def _sweep_abandoned(self) -> None:
        with self._slot_lock:
            if not self._abandoned:
                return
            finished = [box for box in self._abandoned if box.done.is_set()]
            self._abandoned = [box for box in self._abandoned if not box.done.is_set()]
        for box in finished:
            if not box.published:
                self._discarded += 1

    def _adapter_call(self, state: Mapping[str, Any], images: list[Any] | None,
                      timeout_sec: float,
                      questions: Mapping[str, Any] | None = None,
                      cancel_event: Any = None) -> Any:
        """Invoke the adapter; give it at most the caller's remaining budget."""
        kwargs = {}
        try:
            parameters = inspect.signature(self._adapter.decide).parameters
        except (TypeError, ValueError):
            parameters = {}
        accepts_var_kw = any(p.kind is inspect.Parameter.VAR_KEYWORD
                             for p in parameters.values())
        if 'cancel_event' in parameters:
            kwargs['cancel_event'] = cancel_event
        if "timeout" in parameters or "timeout_sec" in parameters or accepts_var_kw:
            if "timeout_sec" in parameters and "timeout" not in parameters:
                kwargs["timeout_sec"] = timeout_sec
            else:
                kwargs["timeout"] = timeout_sec
        return self._adapter.decide(state, questions if questions is not None
                                    else self._questions, images=images, **kwargs)

    def close(self, timeout: float = 2.0) -> bool:
        """Bounded shutdown: refuse new calls, wait at most ``timeout``.

        Returns True when the worker went idle within the bound. A permanently
        stuck adapter is *not* waited for: its thread is daemonic, so the
        process can still exit and nothing new is ever published from it.
        """
        self._closed = True
        self._last_reason = DegradeReason.CLOSED.value
        idle = self._worker.close(max(0.0, float(timeout)))
        self._sweep_abandoned()
        return idle

    def _degrade(self, token: TurnToken, reason: DegradeReason, started: float,
                 *, configured: bool | None = None,
                 detail: str | None = None) -> TurnDecision:
        self._degraded += 1
        self._last_reason = reason.value
        return TurnDecision(
            token=token,
            configured=self.configured if configured is None else bool(configured),
            available=False, reason=reason.value,
            latency_ms=round(max(0.0, self._clock() - started) * 1000, 2),
            confidence={"detail": detail} if detail else {})


def build_tool_request(decision: TurnDecision, text: Any) -> dict[str, Any]:
    """Fixed, whitelisted tool parameters derived from the turn text.

    The model never supplies these: it only flipped booleans.
    """
    clean = " ".join(str(text or "").split())[:200]
    request: dict[str, Any] = {"turn": decision.token.as_dict()}
    if decision.use_camera:
        request["camera"] = {"purpose": "visual_question", "wait_fresh": True}
    if decision.retrieve_memory:
        request["memory_query"] = {"query": clean[:120], "limit": 5}
    return request
