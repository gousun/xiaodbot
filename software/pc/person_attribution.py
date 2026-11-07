"""Fixed "memory attribution" confirmation procedure (R16-A, R18 scope fences).

A memory attribution states *which enrolled person* the user explicitly chose
as the owner of the conversation / explicit facts that follow.  It is **not**
speaker identification and not biometric verification: the only identity input
is an explicit name (spoken or typed) that the real face registry resolves to
exactly one ``person_id``, followed by an explicit confirmation.

The procedure is a small fixed state machine that can be reached from voice
(typed decision / fixed trigger) *and* from the UI (equivalent entry):

    IDLE --start--> AWAIT_NAME --unique name--> AWAIT_CONFIRM
      ^                  |                         |
      |            unknown/ambiguous          confirm keyword
      |                  v                         v
      +---cancel--- (fixed recoverable result)   BOUND

Invariants (TASK R16-A / R18):

* a binding captures the PC session token, voice epoch, connection generation
  and the **real user DB row id** of the confirmation utterance;
* cancel / session end / epoch change / connection generation change revokes
  it -- a late confirmation or late maintenance result can never re-bind a
  newer session;
* changing the person requires a new explicit name + confirm (never a silent
  swap driven by presence);
* unknown / ambiguous names produce one fixed recoverable result and leave the
  procedure retryable;
* the procedure never blocks: there is no waiting loop here, only states that
  are advanced by completed turns / UI calls.

R18 scope ownership
-------------------

The runtime is the only trusted source of session identity.  It reports the
live lifecycle through :meth:`PersonAttribution.on_session_start` /
:meth:`PersonAttribution.on_session_changed`.  Every *request* entry (start,
preview, commit/name/confirm, confirm_ui, current) carries the identity the
caller believes in; when that identity is not the currently trusted live scope
the call is **rejected without mutating anything**: no new prompt, no owner
change, no pending name, no binding, no timer.  A stale caller can therefore
never speak for -- or tear down -- the newer session.

The confirmation itself is verified *outside* the state lock (the verifier may
run a bounded SQLite lookup) and the commit re-checks the request sequence, so
a slow/absent source can never be published as a success.
"""
from __future__ import annotations

import inspect
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Mapping

__all__ = [
    "AttributionBinding",
    "PersonAttribution",
    "STATE_IDLE",
    "STATE_AWAIT_NAME",
    "STATE_AWAIT_CONFIRM",
    "STATE_BOUND",
    "RESULT_CONFIRMED",
    "RESULT_UNKNOWN_NAME",
    "RESULT_AMBIGUOUS_NAME",
    "RESULT_INVALID_NAME",
    "RESULT_AWAITING_CONFIRM",
    "RESULT_AWAITING_NAME",
    "RESULT_CANCELLED",
    "RESULT_NOT_ACTIVE",
    "RESULT_NOT_CONFIRM",
    "RESULT_STALE",
    "RESULT_ACK_FAILED",
    "RESULT_SOURCE_UNVERIFIED",
    "PENDING_CONFIRM_PROMPT",
]

STATE_IDLE = "idle"
STATE_AWAIT_NAME = "await_name"
STATE_AWAIT_CONFIRM = "await_confirm"
STATE_BOUND = "bound"

RESULT_CONFIRMED = "confirmed"
RESULT_UNKNOWN_NAME = "unknown_name"
RESULT_AMBIGUOUS_NAME = "ambiguous_name"
RESULT_INVALID_NAME = "invalid_name"
RESULT_AWAITING_CONFIRM = "awaiting_confirm"
RESULT_AWAITING_NAME = "awaiting_name"
RESULT_CANCELLED = "cancelled"
RESULT_NOT_ACTIVE = "not_active"
RESULT_NOT_CONFIRM = "not_confirm"
RESULT_STALE = "stale"
RESULT_ACK_FAILED = "ack_failed"
RESULT_SOURCE_UNVERIFIED = "source_unverified"

# Spoken *before* the confirmation has been verified and committed.  It never
# claims success: the honest result is spoken only after the real source row
# was verified and the binding exists (R18 item 3).
PENDING_CONFIRM_PROMPT = "正在确认记忆归属，请稍候。"

# Fixed, recoverable phrasing used for every outcome (never free text).
FIXED_PROMPTS = {
    RESULT_CONFIRMED: "已确认记忆归属。",
    RESULT_UNKNOWN_NAME: "未找到该名称，请重新输入已录入的姓名。",
    RESULT_AMBIGUOUS_NAME: "该名称有歧义，请重新输入。",
    RESULT_INVALID_NAME: "名称无效，请重新输入。",
    RESULT_AWAITING_CONFIRM: "请说“确认”完成归属，或说“取消”。",
    RESULT_AWAITING_NAME: "请说出已录入的姓名。",
    RESULT_CANCELLED: "已取消记忆归属。",
    RESULT_NOT_ACTIVE: "",
    RESULT_NOT_CONFIRM: "请说“确认”完成归属，或说“取消”。",
    RESULT_STALE: "归属已失效，请重新确认。",
    RESULT_ACK_FAILED: "播放未确认，请再说一次。",
    RESULT_SOURCE_UNVERIFIED: "来源无法核实，未建立归属。",
}

CONFIRM_KEYWORDS = frozenset({
    "确认", "确认归属", "是的", "是", "对", "对的", "没错", "就是", "确定", "好的", "好",
})
CANCEL_KEYWORDS = frozenset({
    "取消", "取消归属", "算了", "不要", "不用了", "停止",
})

MAX_NAME_LEN = 64


@dataclass(frozen=True)
class AttributionBinding:
    """One confirmed attribution; everything is captured at confirm time."""

    person_id: str
    person_name: str
    session_token: str
    voice_epoch: int
    connection_generation: int
    confirm_source_row_id: int
    source: str
    confirmed_at: float

    def identity(self) -> tuple[Any, Any, Any]:
        return (self.session_token, self.voice_epoch,
                self.connection_generation)

    def as_dict(self) -> dict[str, Any]:
        """Safe metadata only: no session token, no ESP auth material."""
        return {
            "person_id": self.person_id,
            "person_name": self.person_name,
            "confirm_source_row_id": self.confirm_source_row_id,
            "source": self.source,
            "confirmed_at": round(self.confirmed_at, 3),
            "voice_epoch": self.voice_epoch,
        }


def _norm_text(value: Any) -> str:
    return " ".join(str(value or "").split()).strip()


def resolve_name_unique(name: Any, persons: Any) -> dict[str, Any]:
    """Resolve *name* against real registry rows (exactly one match wins)."""
    cleaned = _norm_text(name)
    if not cleaned or len(cleaned) > MAX_NAME_LEN:
        return {"status": "invalid"}
    try:
        rows = list(persons() or ())
    except Exception:
        return {"status": "unavailable"}
    matches = [row for row in rows
               if isinstance(row, Mapping)
               and _norm_text(row.get("name")) == cleaned
               and isinstance(row.get("person_id"), str)
               and row.get("person_id")]
    if not matches:
        return {"status": "unknown", "name": cleaned}
    if len(matches) > 1:
        return {"status": "ambiguous", "name": cleaned,
                "matches": len(matches)}
    row = matches[0]
    return {"status": "resolved", "name": cleaned,
            "person_id": row["person_id"],
            "person_name": _norm_text(row.get("name")) or cleaned}


def _verifier_accepts_session(verifier: Callable[..., Any] | None) -> bool:
    """True when the verifier wants the originating scope as a second arg."""
    if verifier is None:
        return False
    try:
        signature = inspect.signature(verifier)
    except (TypeError, ValueError):
        return False
    positional = 0
    for parameter in signature.parameters.values():
        if parameter.kind is parameter.VAR_POSITIONAL:
            return True
        if parameter.kind is parameter.VAR_KEYWORD:
            return True
        if parameter.kind in (parameter.POSITIONAL_ONLY,
                              parameter.POSITIONAL_OR_KEYWORD):
            positional += 1
    return positional >= 2


def _verifier_accepts_turn_key(verifier: Callable[..., Any] | None) -> bool:
    """Whether a source verifier can enforce the current turn key."""
    if verifier is None:
        return False
    try:
        signature = inspect.signature(verifier)
    except (TypeError, ValueError):
        return False
    return ("turn_key" in signature.parameters
            or any(p.kind is p.VAR_KEYWORD
                   for p in signature.parameters.values()))


class PersonAttribution:
    """Session-scoped fixed confirmation procedure (thread-safe)."""

    def __init__(self, *, persons_provider: Callable[[], Any],
                 clock: Callable[[], float] = time.monotonic,
                 name_timeout_sec: float = 120.0,
                 source_row_verifier: Callable[..., bool] | None = None) -> None:
        self._persons = persons_provider
        # Trusted check that the cited confirmation row really exists in the
        # conversation log, is a user row and belongs to the *same* session /
        # epoch / connection / turn scope. A binding is never created from a
        # fabricated, guessed or foreign row id.
        self._verify_row = (source_row_verifier
                            if callable(source_row_verifier) else None)
        self._verify_with_session = _verifier_accepts_session(self._verify_row)
        self._verify_with_turn_key = _verifier_accepts_turn_key(self._verify_row)
        self._clock = clock if callable(clock) else time.monotonic
        self._name_timeout = max(5.0, float(name_timeout_sec))
        self._lock = threading.RLock()
        self._state = STATE_IDLE
        self._binding: AttributionBinding | None = None
        self._pending_name: str | None = None
        self._pending_action: str | None = None   # "name" | "confirm"
        self._session: tuple[Any, Any, Any] | None = None
        self._started_at = 0.0
        self._last_result = RESULT_NOT_ACTIVE
        self._last_prompt = ""
        self._owner: str | None = None            # program owner id
        # Trusted live scope reported by the runtime lifecycle. ``_trusted_key``
        # outlives ``_trusted_live`` so a request from a *retired* session can
        # never be mistaken for a brand new one.
        self._trusted_key: tuple[Any, Any, Any] | None = None
        self._trusted_live = False
        # Monotonic procedure sequence: every state mutation bumps it, so a
        # verifier result computed outside the lock can be re-checked cheaply.
        self._seq = 0
        self._counters = {"starts": 0, "confirms": 0, "cancels": 0,
                          "revoked": 0, "unknown_names": 0,
                          "ambiguous_names": 0, "stale_rejected": 0,
                          "timeouts": 0, "verifier_rejected": 0}

    # ------------------------------------------------------------- program

    def acquire(self, owner: str) -> bool:
        """Program ownership inside one session (enrollment vs attribution)."""
        if not isinstance(owner, str) or not owner:
            return False
        with self._lock:
            if self._owner is not None and self._owner != owner:
                return False
            self._owner = owner
            return True

    def release(self, owner: str) -> None:
        with self._lock:
            if self._owner == owner:
                self._owner = None

    def _release_owner_locked(self) -> None:
        """Program ownership ends whenever the procedure leaves its states."""
        self._owner = None

    @property
    def owner(self) -> str | None:
        with self._lock:
            return self._owner

    # --------------------------------------------------------- scope gates

    def _bump_locked(self) -> None:
        self._seq += 1

    def _admit_locked(self, session: tuple[Any, Any, Any]) -> bool:
        """True only for the trusted live scope (or the very first caller)."""
        if self._trusted_key is None:
            # No lifecycle report yet (standalone use / tests): the first
            # coherent request defines the scope it belongs to.
            self._trusted_key = session
            self._trusted_live = True
            return True
        return bool(self._trusted_live and session == self._trusted_key)

    def _stale_snapshot_locked(self) -> dict[str, Any]:
        """Rejection answer that mutates nothing of the live procedure."""
        return {
            "state": self._state,
            "result": RESULT_STALE,
            "prompt": self._last_prompt,
            "person": None,
            "owner": self._owner,
            "counters": dict(self._counters),
        }

    # --------------------------------------------------------- lifecycle

    def on_session_start(self, *, session_token: Any, voice_epoch: Any,
                         connection_generation: Any) -> dict[str, Any]:
        """Trusted: a brand new PC session owns the procedure from now on."""
        session = (session_token, voice_epoch, connection_generation)
        with self._lock:
            self._trusted_key = session
            self._trusted_live = True
            if self._state != STATE_IDLE or self._binding is not None \
                    or self._session is not None:
                self._counters["revoked"] += 1
            self._state = STATE_IDLE
            self._binding = None
            self._pending_name = None
            self._pending_action = None
            self._session = None
            self._started_at = 0.0
            self._release_owner_locked()
            self._bump_locked()
            self._last_result = RESULT_NOT_ACTIVE
            self._last_prompt = ""
            return self._snapshot_locked(RESULT_NOT_ACTIVE)

    def on_session_changed(self, *, session_token: Any, voice_epoch: Any,
                           connection_generation: Any) -> dict[str, Any]:
        """Trusted lifecycle move: revoke binding + abort the procedure.

        ``None`` identities mean "the session ended": the old scope stays
        retired, so a late request carrying it is rejected rather than being
        adopted as a fresh start.
        """
        session = None if session_token is None else (
            session_token, voice_epoch, connection_generation)
        with self._lock:
            ended = session is None
            same = (not ended and self._trusted_live
                    and session == self._trusted_key)
            if same and self._session == session and (
                    self._binding is None
                    or self._binding.identity() == session):
                return self._snapshot_locked(self._last_result)
            if ended:
                self._trusted_live = False
            else:
                self._trusted_key = session
                self._trusted_live = True
            if self._session is None and self._binding is None \
                    and self._state == STATE_IDLE:
                self._bump_locked()
                return self._snapshot_locked(self._last_result)
            self._state = STATE_IDLE
            self._pending_name = None
            self._pending_action = None
            self._session = None
            if self._binding is not None:
                self._binding = None
                self._counters["revoked"] += 1
            self._release_owner_locked()
            self._bump_locked()
            self._last_result = RESULT_STALE
            self._last_prompt = FIXED_PROMPTS[RESULT_STALE]
            return self._snapshot_locked(RESULT_STALE)

    def _expire_locked(self) -> None:
        if self._state in (STATE_AWAIT_NAME, STATE_AWAIT_CONFIRM):
            if self._clock() - self._started_at > self._name_timeout:
                self._state = STATE_IDLE
                self._pending_name = None
                self._pending_action = None
                self._session = None
                self._release_owner_locked()
                self._counters["timeouts"] += 1
                self._bump_locked()

    # ------------------------------------------------------------ routing

    def start(self, *, source: str, session_token: Any, voice_epoch: Any,
              connection_generation: Any) -> dict[str, Any]:
        """Enter AWAIT_NAME for the *trusted live* session (voice or UI)."""
        session = (session_token, voice_epoch, connection_generation)
        with self._lock:
            self._expire_locked()
            if not self._admit_locked(session):
                self._counters["stale_rejected"] += 1
                return self._stale_snapshot_locked()
            if self._state in (STATE_AWAIT_NAME, STATE_AWAIT_CONFIRM):
                return self._snapshot_locked(RESULT_AWAITING_NAME
                                             if self._state == STATE_AWAIT_NAME
                                             else RESULT_AWAITING_CONFIRM)
            if self._binding is not None and self._binding.identity() != session:
                self._binding = None
                self._counters["revoked"] += 1
            self._state = STATE_AWAIT_NAME
            self._pending_name = None
            self._pending_action = None
            self._session = session
            self._started_at = self._clock()
            self._bump_locked()
            self._counters["starts"] += 1
            self._last_result = RESULT_AWAITING_NAME
            self._last_prompt = FIXED_PROMPTS[RESULT_AWAITING_NAME]
            return self._snapshot_locked(self._last_result)

    def cancel(self, reason: str = "user_cancel") -> dict[str, Any]:
        """Trusted runtime entry: cancel whatever the live procedure holds."""
        with self._lock:
            if self._state == STATE_IDLE:
                self._release_owner_locked()
                return self._snapshot_locked(RESULT_NOT_ACTIVE)
            self._state = STATE_IDLE
            self._pending_name = None
            self._pending_action = None
            self._session = None
            if self._binding is not None:
                self._binding = None
                self._counters["revoked"] += 1
            self._release_owner_locked()
            self._bump_locked()
            self._counters["cancels"] += 1
            self._last_result = RESULT_CANCELLED
            self._last_prompt = FIXED_PROMPTS[RESULT_CANCELLED]
            _ = reason
            return self._snapshot_locked(RESULT_CANCELLED)

    def _classify_locked(self, text: str, *, triggered: bool) -> dict[str, Any]:
        """Pure decision for one utterance (no state change).

        A ``triggered`` turn starts/announces the procedure and is NEVER
        consumed as a name answer; name/confirm/cancel turns are consumed and
        carry the fixed prompt the voice output must speak.
        """
        cleaned = _norm_text(text)
        lowered = cleaned.lower()
        if triggered:
            return {"kind": "trigger", "consume": False,
                    "prompt": FIXED_PROMPTS.get(self._last_result, "")
                              or self._state_prompt_locked(),
                    "state": self._state}
        if self._state in (STATE_IDLE, STATE_BOUND):
            return {"kind": "none", "consume": False, "prompt": "",
                    "state": self._state}
        # A cancel word aborts the procedure from ANY waiting state (the user
        # must never be trapped in a name/confirm step).
        if lowered in CANCEL_KEYWORDS:
            return {"kind": "cancel", "consume": True,
                    "prompt": FIXED_PROMPTS[RESULT_CANCELLED],
                    "state": self._state}
        if self._state == STATE_AWAIT_NAME:
            resolution = resolve_name_unique(cleaned, self._persons)
            status = str(resolution.get("status"))
            if status == "resolved":
                return {"kind": "name", "consume": True, "name": cleaned,
                        "prompt": FIXED_PROMPTS[RESULT_AWAITING_CONFIRM],
                        "state": self._state}
            result = {"ambiguous": RESULT_AMBIGUOUS_NAME,
                      "unknown": RESULT_UNKNOWN_NAME}.get(status,
                                                          RESULT_INVALID_NAME)
            return {"kind": "name", "consume": True, "name": cleaned,
                    "prompt": FIXED_PROMPTS[result], "state": self._state,
                    "result": result}
        # AWAIT_CONFIRM
        if lowered in CONFIRM_KEYWORDS:
            # Neutral acknowledgement only: the success wording is spoken
            # after the real source row was verified and the binding exists.
            return {"kind": "confirm", "consume": True,
                    "prompt": PENDING_CONFIRM_PROMPT,
                    "state": self._state}
        resolution = resolve_name_unique(cleaned, self._persons)
        status = str(resolution.get("status"))
        if status == "resolved":
            return {"kind": "name", "consume": True, "name": cleaned,
                    "prompt": FIXED_PROMPTS[RESULT_AWAITING_CONFIRM],
                    "state": self._state}
        result = {"ambiguous": RESULT_AMBIGUOUS_NAME,
                  "unknown": RESULT_UNKNOWN_NAME}.get(status,
                                                      RESULT_INVALID_NAME)
        return {"kind": "name", "consume": True, "name": cleaned,
                "prompt": FIXED_PROMPTS[result], "state": self._state,
                "result": result}

    def _state_prompt_locked(self) -> str:
        return {STATE_AWAIT_NAME: FIXED_PROMPTS[RESULT_AWAITING_NAME],
                STATE_AWAIT_CONFIRM: FIXED_PROMPTS[RESULT_AWAITING_CONFIRM],
                }.get(self._state, "")

    def preview_turn(self, *, text: Any, session_token: Any, voice_epoch: Any,
                     connection_generation: Any,
                     triggered: bool = False) -> dict[str, Any]:
        """What this utterance means for the procedure (never state-changing).

        The caller (real pipeline) uses ``prompt`` as the *fixed* reply this
        turn must speak and ``consume`` to decide whether the utterance is
        procedure material (never auto-maintained as a fact).
        """
        session = (session_token, voice_epoch, connection_generation)
        with self._lock:
            self._expire_locked()
            if not triggered and not self._admit_locked(session):
                # A late utterance from a dead owner can neither consume the
                # live procedure nor speak for it.
                self._counters["stale_rejected"] += 1
                return {"kind": "none", "consume": False, "prompt": "",
                        "state": self._state, "result": RESULT_STALE}
            if self._session is not None and self._session != session \
                    and not triggered:
                self._counters["stale_rejected"] += 1
                return {"kind": "none", "consume": False, "prompt": "",
                        "state": self._state, "result": RESULT_STALE}
            return self._classify_locked(str(text or ""), triggered=triggered)

    def note_text(self, text: Any) -> dict[str, Any]:
        """Pre-reply preview used for routing (procedure text is not memory)."""
        cleaned = _norm_text(text)
        with self._lock:
            self._expire_locked()
            if self._state == STATE_IDLE:
                return {"routed": False, "state": self._state}
            decision = self._classify_locked(cleaned, triggered=False)
            return {"routed": bool(decision.get("consume")),
                    "state": self._state,
                    "pending": decision.get("kind"),
                    "text_len": len(cleaned)}

    # ----------------------------------------------------------- advance

    def _verify_source(self, row_id: Any, session: tuple,
                       turn_key: Any = None) -> bool:
        """Run the trusted source verifier *outside* the state lock."""
        verifier = self._verify_row
        if verifier is None:
            # Standalone FSM (no host): there is no source map to consult. The
            # real service.build path always wires AttributionSourceLedger, so
            # production never runs without a verifier.
            return True
        try:
            if self._verify_with_turn_key:
                if not isinstance(turn_key, str) or not turn_key:
                    return False
                if self._verify_with_session:
                    return bool(verifier(int(row_id), session,
                                         turn_key=turn_key))
                return bool(verifier(int(row_id), turn_key=turn_key))
            if self._verify_with_session:
                return bool(verifier(int(row_id), session))
            return bool(verifier(int(row_id)))
        except Exception:
            return False

    def commit_turn(self, *, text: Any, user_row_id: Any,
                    session_token: Any, voice_epoch: Any,
                    connection_generation: Any,
                    turn_key: Any = None,
                    ack_ok: bool = True,
                    triggered: bool = False) -> dict[str, Any]:
        """Advance the procedure with one completed turn (real row id).

        The advance only happens when this turn's *completed* playback receipt
        succeeded (``ack_ok``); a failed/late receipt leaves the state exactly
        as it was so the user can simply repeat. A turn from another session is
        rejected without touching the live procedure.
        """
        cleaned = _norm_text(text)
        session = (session_token, voice_epoch, connection_generation)
        ticket: dict[str, Any] | None = None
        with self._lock:
            self._expire_locked()
            if self._state == STATE_IDLE:
                return self._snapshot_locked(RESULT_NOT_ACTIVE)
            if not self._admit_locked(session) or self._session != session:
                # Late confirmation from a previous/foreign session must not
                # bind, must not rewrite the live prompt and must not reset the
                # live procedure of the current session.
                self._counters["stale_rejected"] += 1
                return self._stale_snapshot_locked()
            if triggered:
                # The trigger turn only announces the procedure.
                return self._snapshot_locked(self._last_result)
            if not ack_ok:
                self._last_result = RESULT_ACK_FAILED
                self._last_prompt = FIXED_PROMPTS[RESULT_ACK_FAILED]
                return self._snapshot_locked(RESULT_ACK_FAILED)
            if not isinstance(user_row_id, int) or isinstance(user_row_id, bool) \
                    or user_row_id <= 0:
                self._counters["stale_rejected"] += 1
                return self._stale_snapshot_locked()
            decision = self._classify_locked(cleaned, triggered=False)
            kind = decision.get("kind")
            if not decision.get("consume"):
                return self._snapshot_locked(self._last_result)
            if kind == "cancel":
                self._state = STATE_IDLE
                self._pending_name = None
                self._session = None
                self._binding = None
                self._release_owner_locked()
                self._bump_locked()
                self._counters["cancels"] += 1
                self._last_result = RESULT_CANCELLED
                self._last_prompt = FIXED_PROMPTS[RESULT_CANCELLED]
                return self._snapshot_locked(RESULT_CANCELLED)
            if kind == "confirm":
                name = self._pending_name
                if not name:
                    self._state = STATE_AWAIT_NAME
                    self._bump_locked()
                    self._last_result = RESULT_AWAITING_NAME
                    self._last_prompt = FIXED_PROMPTS[RESULT_AWAITING_NAME]
                    return self._snapshot_locked(self._last_result)
                ticket = {"seq": self._seq, "session": session, "name": name,
                          "row": int(user_row_id), "source": "voice",
                      "turn_key": turn_key,
                          "require_state": STATE_AWAIT_CONFIRM}
            else:
                # name (or a fresh name attempt while awaiting confirm)
                return self._accept_name_locked(cleaned, session, user_row_id,
                                                "voice", decision=decision)
        if ticket is not None:
            return self._finish_confirm(ticket)
        return self._snapshot_locked(self._last_result)

    def _finish_confirm(self, ticket: Mapping[str, Any]) -> dict[str, Any]:
        """Verify the cited row outside the lock, then commit atomically."""
        session = ticket["session"]
        verified = self._verify_source(ticket["row"], session,
                                       ticket.get("turn_key"))
        with self._lock:
            if (self._seq != ticket["seq"]
                    or not self._admit_locked(session)
                    or (ticket.get("require_state") is not None
                        and self._state != ticket["require_state"])):
                self._counters["stale_rejected"] += 1
                return self._stale_snapshot_locked()
            if not verified:
                self._counters["verifier_rejected"] += 1
                if ticket.get("source") == "ui":
                    # Explicit rejection: never fabricate a success, and never
                    # disturb the live procedure of the current session.
                    self._last_result = RESULT_SOURCE_UNVERIFIED
                    self._last_prompt = FIXED_PROMPTS[RESULT_SOURCE_UNVERIFIED]
                    snapshot = self._stale_snapshot_locked()
                    snapshot["result"] = RESULT_SOURCE_UNVERIFIED
                    return snapshot
                self._state = STATE_AWAIT_NAME
                self._pending_name = None
                self._bump_locked()
                self._last_result = RESULT_SOURCE_UNVERIFIED
                self._last_prompt = FIXED_PROMPTS[RESULT_SOURCE_UNVERIFIED]
                return self._snapshot_locked(RESULT_SOURCE_UNVERIFIED)
            return self._bind_locked(ticket["name"], session, ticket["row"],
                                     ticket["source"])

    def _accept_name_locked(self, name: str, session: tuple, row_id: int,
                            source: str,
                            decision: Mapping[str, Any] | None = None) -> dict[str, Any]:
        if decision is not None:
            resolution = {"status": str(decision.get("result") or
                                        ("resolved"
                                         if decision.get("prompt") ==
                                         FIXED_PROMPTS[RESULT_AWAITING_CONFIRM]
                                         else "unknown")),
                          "person_name": name}
            if resolution["status"] in (RESULT_AMBIGUOUS_NAME,
                                        RESULT_UNKNOWN_NAME,
                                        RESULT_INVALID_NAME):
                resolution = {"status": {
                    RESULT_AMBIGUOUS_NAME: "ambiguous",
                    RESULT_UNKNOWN_NAME: "unknown",
                    RESULT_INVALID_NAME: "invalid",
                }[resolution["status"]], "name": name}
            elif resolution["status"] == "resolved":
                resolution = resolve_name_unique(name, self._persons)
        else:
            resolution = resolve_name_unique(name, self._persons)
        status = resolution.get("status")
        self._bump_locked()
        if status == "resolved":
            self._pending_name = resolution["person_name"]
            self._state = STATE_AWAIT_CONFIRM
            self._last_result = RESULT_AWAITING_CONFIRM
            self._last_prompt = FIXED_PROMPTS[RESULT_AWAITING_CONFIRM]
            return self._snapshot_locked(self._last_result)
        if status == "ambiguous":
            self._counters["ambiguous_names"] += 1
            self._state = STATE_AWAIT_NAME
            self._pending_name = None
            self._last_result = RESULT_AMBIGUOUS_NAME
        elif status == "unknown":
            self._counters["unknown_names"] += 1
            self._state = STATE_AWAIT_NAME
            self._pending_name = None
            self._last_result = RESULT_UNKNOWN_NAME
        else:
            self._state = STATE_AWAIT_NAME
            self._pending_name = None
            self._last_result = RESULT_INVALID_NAME
        self._last_prompt = FIXED_PROMPTS[self._last_result]
        _ = (session, row_id, source)
        return self._snapshot_locked(self._last_result)

    def _bind_locked(self, name: str, session: tuple, row_id: int,
                     source: str) -> dict[str, Any]:
        resolution = resolve_name_unique(name, self._persons)
        if resolution.get("status") != "resolved":
            # The registry changed under us (person deleted): fixed result.
            self._state = STATE_AWAIT_NAME
            self._pending_name = None
            self._bump_locked()
            self._last_result = RESULT_UNKNOWN_NAME
            self._last_prompt = FIXED_PROMPTS[RESULT_UNKNOWN_NAME]
            return self._snapshot_locked(RESULT_UNKNOWN_NAME)
        binding = AttributionBinding(
            person_id=resolution["person_id"],
            person_name=resolution["person_name"],
            session_token=session[0],
            voice_epoch=session[1],
            connection_generation=session[2],
            confirm_source_row_id=int(row_id),
            source=source,
            confirmed_at=self._clock(),
        )
        self._binding = binding
        self._state = STATE_BOUND
        self._pending_name = None
        self._bump_locked()
        self._release_owner_locked()
        self._counters["confirms"] += 1
        self._last_result = RESULT_CONFIRMED
        self._last_prompt = FIXED_PROMPTS[RESULT_CONFIRMED]
        return self._snapshot_locked(RESULT_CONFIRMED)

    def confirm_ui(self, *, name: Any, session_token: Any, voice_epoch: Any,
                   connection_generation: Any,
                   user_row_id: Any, turn_key: Any = None) -> dict[str, Any]:
        """UI equivalent entry: one-shot name + explicit confirmation.

        ``user_row_id`` must still be a real user conversation row of *this*
        session (the UI writes the confirming utterance through the same store
        log), so the binding carries a verifiable source like the voice path.
        A request whose captured scope is no longer the live one is rejected
        before anything is changed and before any row is trusted.
        """
        session = (session_token, voice_epoch, connection_generation)
        with self._lock:
            self._expire_locked()
            if not self._admit_locked(session):
                self._counters["stale_rejected"] += 1
                return self._stale_snapshot_locked()
            if not isinstance(user_row_id, int) or isinstance(user_row_id, bool) \
                    or user_row_id <= 0:
                self._counters["stale_rejected"] += 1
                return self._stale_snapshot_locked()
            ticket = {"seq": self._seq, "session": session,
                      "name": _norm_text(name), "row": int(user_row_id),
                      "turn_key": turn_key,
                      "source": "ui", "require_state": None}
        return self._finish_confirm(ticket)

    # ------------------------------------------------------------- access

    def current(self, *, session_token: Any, voice_epoch: Any,
                connection_generation: Any) -> AttributionBinding | None:
        """The binding only while its own captured session is still live.

        A stale identity query (an old owner asking) is answered with ``None``
        but NEVER mutates the live binding of the current session.
        """
        session = (session_token, voice_epoch, connection_generation)
        with self._lock:
            self._expire_locked()
            binding = self._binding
            if binding is None:
                return None
            if binding.identity() != session:
                self._counters["stale_rejected"] += 1
                return None
            return binding

    def status(self) -> dict[str, Any]:
        with self._lock:
            self._expire_locked()
            return self._snapshot_locked(self._last_result)

    def _snapshot_locked(self, result: str) -> dict[str, Any]:
        binding = self._binding
        return {
            "state": self._state,
            "result": result,
            "prompt": self._last_prompt,
            "person": binding.as_dict() if binding is not None else None,
            "owner": self._owner,
            "counters": dict(self._counters),
        }
