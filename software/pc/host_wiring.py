"""Host wiring: connect one ``AgentRuntime`` to the real production objects.

Responsibilities (spec A/B/D/E/C):

* **session ownership** — observe the authoritative ``DeviceVoice`` session
  state (wake / key / model end / settings epoch / reconnect) and start/end the
  agent session exactly once per epoch, binding the PC session UUID to the
  DeviceLink connection generation. Frames, results, retrieval and turns all
  fence on that binding.
* **frame fan-out** — every already-validated HTTP/RTC camera frame goes to the
  existing pipeline consumer *and* to ``runtime.on_frame``; standby frames are
  never sent to the face worker.
* **turn completion** — one real ``reply.done`` writes the user+assistant pair
  into the original conversation log, then ``runtime.on_turn_complete`` with the
  *database* user row id so maintenance evidence cites a real row.
* **retrieval** — the pipeline's per-turn hook fills the independent memory
  region before the cloud prompt is composed (passive always, active when the
  typed decision asked for memory).
* **foreground leases** — a running turn/enrollment pauses background
  maintenance; one end never clears another owner.
* **enrollment** — typed decision / UI call into ``runtime.request_enrollment``
  and the FSM is ticked here (single driver), with the same frame results that
  feed presence.

All external I/O happens outside the runtime lock; this module only sequences.
"""
from __future__ import annotations

import inspect
import threading
import uuid
import time
from dataclasses import dataclass
from typing import Any, Callable, Mapping

import agent_runtime
import attribution_sources

__all__ = ["HostWiring", "HostFrame"]

DEFAULT_TICK_INTERVAL_S = 0.1
REASON_SESSION_END = "session_end"
REASON_EPOCH_CHANGED = "epoch_changed"
REASON_DISCONNECTED = "disconnected"


@dataclass(frozen=True)
class HostFrame:
    """One camera frame stamped with the *agent* session identity.

    ``DeviceCamera`` already proved the device identity and the wake gate; this
    wrapper only adds the PC session binding the runtime fences on, keeping the
    original monotonic capture time and sequence untouched.
    """

    jpeg: bytes
    width: int
    height: int
    sequence: int
    frame_age_ms: int
    fetched_at: float
    connection_identity: tuple[str, int]
    source_identity: Any = None
    transport: str = "http_legacy"


class HostWiring:
    """One place where events, frames, turns and enrollment meet."""

    def __init__(
        self,
        *,
        runtime: agent_runtime.AgentRuntime,
        pipeline: Any = None,
        voice: Any = None,
        link: Any = None,
        event_bus: Any = None,
        conversation_log: Any = None,
        clock: Callable[[], float] = time.monotonic,
        tick_interval_s: float = DEFAULT_TICK_INTERVAL_S,
        max_turn_leases: int = 8,
        source_ledger: Any = None,
    ) -> None:
        self._runtime = runtime
        self._face_registry = None
        self._enrollment_audio_hold = None
        self._enrollment_hold_preparing = False
        self._pipeline = pipeline
        self._voice = voice
        self._link = link
        # The production AppRuntime owns the event bus (turn.started/reply.done).
        self._event_bus = event_bus
        self._conversation_log = conversation_log
        self._clock = clock
        self._tick_interval = max(0.02, float(tick_interval_s))
        self._max_turn_leases = max(1, int(max_turn_leases))

        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._ticker: threading.Thread | None = None
        self._attached = False
        self._turn_leases: dict[str, str] = {}
        # Turn ownership captured at ``turn.started``: a reply that completes
        # after the session moved on can never be bound to the new session.
        self._turn_bindings: dict[str, dict[str, Any]] = {}
        self._cancelled_turns: set[str] = set()
        self._stale_turn_results = 0
        self._turns_started = 0
        # Async person-profile extraction (single slot, never per-frame).
        self._profile_busy = False
        self._profile_key: tuple | None = None
        self._profile_refreshes = 0
        self._profile_drops = 0
        self._frames_forwarded = 0
        self._frames_dropped = 0
        self._turn_writes = 0
        self._turn_write_errors = 0
        self._session_starts = 0
        self._session_ends = 0
        self._last_reason: str | None = None
        self._last_epoch: int | None = None
        self._enroll_requests = 0
        # Bounded map of the *only* conversation rows the attribution procedure
        # may cite: every entry is written here by this host right after its
        # real conversation logger produced the row, together with the identity
        # captured before the write. A fabricated / foreign / late row fails
        # verification instead of binding.
        self._source_ledger = (source_ledger if source_ledger is not None
                               else attribution_sources.AttributionSourceLedger())
        self._profile_window_value: int | None = None
        self._profile_probe_turn: int | None = None
        self._stale_ui_requests = 0
        self._attribution_results = 0
        self._attribution_speech = 0

    @property
    def source_ledger(self) -> Any:
        return self._source_ledger

    # --------------------------------------------------------------- attach

    def attach(self) -> None:
        """Subscribe to the AppRuntime event bus (idempotent)."""
        with self._lock:
            if self._attached:
                return
            self._attached = True
        bus = self._event_bus
        add = getattr(bus, "add_event_listener", None)
        if callable(add):
            try:
                add(self.on_event)
            except Exception:
                pass
        # The independent regions are owned by the runtime, not by the legacy
        # store hooks, so the cloud prompt always sees this session's data.
        # The person region is bound here in the *production* attach path --
        # never patched in by tests.
        context_binder = getattr(self._pipeline, "bind_context_hooks", None)
        if callable(context_binder):
            try:
                try:
                    parameters = inspect.signature(context_binder).parameters.values()
                    supports_person = any(
                        parameter.name == "person" or
                        parameter.kind == inspect.Parameter.VAR_KEYWORD
                        for parameter in parameters)
                except (TypeError, ValueError):
                    # Some extension/builtin callables have no inspectable
                    # signature. Preserve the original two-hook contract.
                    supports_person = False
                hooks = {"presence": self._runtime.presence_text,
                         "retrieval": self._runtime.retrieval_region_text}
                if supports_person:
                    hooks["person"] = self._runtime.person_region_text
                context_binder(**hooks)
            except Exception:
                pass
        # Host hooks: per-turn retrieval and the typed enrollment decision.
        for binder, hook in (
            ("bind_presence_metadata", self._presence_for_prompt),
            ("bind_turn_query_hook", self._on_turn_query),
            ("bind_enroll_hook", self._on_enroll_decision),
            ("bind_enrollment_state_hook", lambda: self._runtime.status().get("enrollment") is not None),
            ("bind_attribution_hook", self._on_attribution_decision),
            ("bind_attribution_turn_hook", self._on_attribution_turn),
        ):
            method = getattr(self._pipeline, binder, None)
            if callable(method):
                try:
                    method(hook)
                except Exception:
                    pass

    def detach(self) -> None:
        with self._lock:
            if not self._attached:
                return
            self._attached = False
        bus = self._event_bus
        remove = getattr(bus, "remove_event_listener", None)
        if callable(remove):
            try:
                remove(self.on_event)
            except Exception:
                pass

    def _event_bus_ref(self) -> Any:
        return self._event_bus

    # -------------------------------------------------------------- lifecycle

    def start(self) -> None:
        self.attach()
        with self._lock:
            if self._ticker is not None and self._ticker.is_alive():
                return
            self._stop.clear()
            ticker = threading.Thread(target=self._tick_loop,
                                      name="agent-host-wiring", daemon=True)
            self._ticker = ticker
        ticker.start()

    def stop(self, timeout: float = 2.0) -> None:
        self._stop.set()
        ticker = self._ticker
        if ticker is not None and ticker.is_alive():
            ticker.join(timeout=max(0.05, float(timeout)))
        with self._lock:
            self._ticker = None
        self.detach()

    def _tick_loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.poll()
            except Exception:
                pass
            self._stop.wait(self._tick_interval)

    def poll(self) -> dict[str, Any]:
        """One lifecycle + enrollment step (also called directly by tests)."""
        session = self._session_state()
        result = self._sync_session(session)
        enroll = self._runtime.tick()
        with self._lock:
            hold = self._enrollment_audio_hold
            preparing = self._enrollment_hold_preparing
        should_release = hold is not None and not preparing and (
            self._runtime.binding != hold[1] or self._runtime.status().get("enrollment") is None)
        with self._lock:
            release = should_release and self._enrollment_audio_hold is hold and not self._enrollment_hold_preparing
            if release:
                self._enrollment_audio_hold = None
        if release:
            self._voice.release_enrollment_capture_hold(hold[0])
        profile = self._maybe_refresh_person_profile()
        return {"session": session, "sync": result, "enrollment": enroll,
                "profile": profile}

    def _session_state(self) -> dict[str, Any]:
        if self._voice is None:
            return {"active": False, "epoch": None, "token": None,
                    "connection_generation": None, "reason": "no_voice"}
        try:
            status = self._voice.status()
        except Exception:
            return {"active": False, "epoch": None, "token": None,
                    "connection_generation": None, "reason": "voice_error"}
        voice = status.get("voice") if isinstance(status, Mapping) else None
        session = voice.get("session") if isinstance(voice, Mapping) else None
        if not isinstance(session, Mapping):
            return {"active": False, "epoch": None, "token": None,
                    "connection_generation": None, "reason": "no_session"}
        connection = None
        if self._link is not None:
            try:
                connection = self._link.ota_connection()
            except Exception:
                connection = None
        token = connection.get("token") if isinstance(connection, Mapping) else None
        generation = (connection.get("connection_generation")
                      if isinstance(connection, Mapping) else None)
        epoch = session.get("epoch")
        active = session.get("active") is True
        if not active or not isinstance(token, str) or not token \
                or not isinstance(generation, int) or isinstance(generation, bool) \
                or not isinstance(epoch, int) or isinstance(epoch, bool):
            return {"active": False, "epoch": epoch if isinstance(epoch, int) else None,
                    "token": token, "connection_generation": generation,
                    "reason": str(session.get("reason") or "inactive")}
        return {"active": True, "epoch": epoch, "token": token,
                "connection_generation": generation,
                "reason": str(session.get("reason") or "active")}

    def _bind_agent_session(self, binding: Any) -> None:
        """Publish the PC UUID -> voice session binding (ESP token stays inside).

        Enrollment prompts are addressed by the PC UUID; without this mapping
        the real DeviceVoice would reject every prompt.
        """
        if self._voice is None or binding is None:
            return
        binder = getattr(self._voice, "bind_agent_session", None)
        if not callable(binder):
            return
        try:
            binder(binding.token, session_epoch=binding.epoch,
                   connection_generation=binding.connection_generation)
        except Exception:
            pass

    def _sync_session(self, session: Mapping[str, Any]) -> dict[str, Any]:
        binding = self._runtime.binding
        if not session.get("active"):
            if binding is not None:
                self._runtime.end_session(
                    str(session.get("reason") or REASON_SESSION_END),
                    session_token=binding.token)
                with self._lock:
                    self._session_ends += 1
                    self._last_reason = str(session.get("reason") or REASON_SESSION_END)
                return {"action": "end", "reason": self._last_reason}
            return {"action": "none", "reason": "idle"}
        epoch = int(session["epoch"])
        generation = int(session["connection_generation"])
        if binding is None:
            binding = self._runtime.start_session(epoch=epoch,
                                                  connection_generation=generation)
            if self._runtime.binding is not binding:
                return {"action": "stale", "epoch": epoch,
                        "generation": generation}
            self._bind_agent_session(binding)
            with self._lock:
                self._session_starts += 1
                self._last_epoch = epoch
            return {"action": "start", "epoch": epoch, "generation": generation}
        if binding.epoch != epoch:
            self._runtime.end_session(REASON_EPOCH_CHANGED,
                                      session_token=binding.token)
            binding = self._runtime.start_session(
                epoch=epoch, connection_generation=generation)
            if self._runtime.binding is not binding:
                return {"action": "stale", "epoch": epoch,
                        "generation": generation}
            self._bind_agent_session(binding)
            with self._lock:
                self._session_ends += 1
                self._session_starts += 1
                self._last_epoch = epoch
                self._last_reason = REASON_EPOCH_CHANGED
            return {"action": "restart", "epoch": epoch, "generation": generation}
        if binding.connection_generation != generation:
            rebound = self._runtime.bind_connection_generation(
                generation, epoch=epoch, session_token=binding.token)
            if rebound is None:
                return {"action": "stale", "epoch": epoch,
                        "generation": generation}
            # Publish the NEW PC UUID to the voice controller with the real
            # voice epoch (never an invented one).
            self._bind_agent_session(rebound)
            with self._lock:
                self._last_reason = REASON_DISCONNECTED
            return {"action": "rebind", "epoch": epoch, "generation": generation}
        return {"action": "none", "epoch": epoch}

    # ---------------------------------------------------------------- frames

    def on_camera_frame(self, frame: Any) -> dict[str, Any]:
        """Fan one validated camera frame to pipeline + runtime exactly once."""
        binding = self._runtime.binding
        if binding is None:
            with self._lock:
                self._frames_dropped += 1
            return {"submitted": False, "reason": "no_session"}
        source_identity = getattr(frame, "connection_identity", None)
        # Fence on the identity the *camera* captured, never on a re-read
        # "current" binding: a frame from the previous connection may not be
        # re-stamped with the new PC session UUID.
        if isinstance(source_identity, (tuple, list)) and len(source_identity) == 2:
            source_token, source_generation = source_identity
            if (isinstance(source_generation, int)
                    and not isinstance(source_generation, bool)
                    and source_generation != binding.connection_generation):
                with self._lock:
                    self._frames_dropped += 1
                return {"submitted": False, "reason": "stale_source"}
        elif isinstance(source_identity, tuple) and len(source_identity) == 4:
            # Production DeviceCamera identities are (ip, boot_id,
            # connection_generation, token_fingerprint). Compare the complete captured identity
            # to the live DeviceLink snapshot; never re-stamp another device's
            # frame as belonging to the current PC binding.
            try:
                snapshot = self._link.camera_snapshot() if self._link is not None else None
                connection_snapshot = (snapshot.get("connection")
                                       if isinstance(snapshot, Mapping) else None)
                if not isinstance(connection_snapshot, Mapping):
                    raise ValueError("no_connection_snapshot")
                from device_camera import DeviceCamera
                current_identity = DeviceCamera._connection_identity(dict(connection_snapshot))
            except Exception:
                current_identity = None
            if current_identity is None or tuple(source_identity) != tuple(current_identity):
                with self._lock:
                    self._frames_dropped += 1
                return {"submitted": False, "reason": "stale_source"}
            wake_epoch = getattr(frame, "wake_epoch", None)
            if (not isinstance(wake_epoch, int) or isinstance(wake_epoch, bool) or
                    not isinstance(binding.epoch, int) or isinstance(binding.epoch, bool) or
                    wake_epoch != binding.epoch or
                    self._current_voice_epoch() != wake_epoch):
                with self._lock:
                    self._frames_dropped += 1
                return {"submitted": False, "reason": "stale_wake"}
        else:
            with self._lock:
                self._frames_dropped += 1
            return {"submitted": False, "reason": "unknown_source"}
        live_token = None
        live_generation = None
        if self._link is not None:
            try:
                connection = self._link.ota_connection()
            except Exception:
                connection = None
            if isinstance(connection, Mapping):
                live_token = connection.get("token")
                live_generation = connection.get("connection_generation")
        if (isinstance(live_generation, int) and not isinstance(live_generation, bool)
                and live_generation != binding.connection_generation):
            with self._lock:
                self._frames_dropped += 1
            return {"submitted": False, "reason": "session_moved"}
        if (isinstance(source_identity, (tuple, list)) and len(source_identity) == 2
                and isinstance(live_token, str) and source_identity[0] != live_token):
            with self._lock:
                self._frames_dropped += 1
            return {"submitted": False, "reason": "stale_source"}
        jpeg = getattr(frame, "jpeg", None)
        sequence = getattr(frame, "sequence", None)
        stamped = HostFrame(
            jpeg=jpeg if isinstance(jpeg, (bytes, bytearray)) else b"",
            width=int(getattr(frame, "width", 0) or 0),
            height=int(getattr(frame, "height", 0) or 0),
            sequence=sequence if isinstance(sequence, int) else -1,
            frame_age_ms=int(getattr(frame, "frame_age_ms", 0) or 0),
            fetched_at=float(getattr(frame, "fetched_at", time.monotonic())),
            connection_identity=(binding.token, binding.connection_generation),
            source_identity=source_identity,
            transport=str(getattr(frame, "transport", "http_legacy")),
        )
        # The cloud pipeline and face worker are independent consumers. After
        # host source/wake fences pass, retain the frame even if face is
        # disabled or backpressured; TrialPipeline applies a live epoch fence
        # again when this frame is selected for a turn.
        if self._pipeline is not None:
            try:
                self._pipeline.on_frame(frame)
            except Exception:
                pass
        if self._runtime.binding is not binding:
            with self._lock:
                self._frames_dropped += 1
            return {"submitted": False, "reason": "session_moved"}
        if (isinstance(source_identity, tuple) and len(source_identity) == 4 and
                self._current_voice_epoch() != getattr(frame, "wake_epoch", None)):
            with self._lock:
                self._frames_dropped += 1
            return {"submitted": False, "reason": "stale_wake"}
        result = self._runtime.on_frame(stamped)
        if result.get("submitted"):
            with self._lock:
                self._frames_forwarded += 1
        else:
            with self._lock:
                self._frames_dropped += 1
        return result

    def _current_voice_epoch(self) -> int | None:
        voice = self._voice
        if voice is None:
            return None
        try:
            provider = getattr(voice, "current_session_epoch", None)
            if callable(provider):
                epoch = provider()
            else:
                result = voice.status()
                state = result.get("voice") if isinstance(result, Mapping) else None
                session = state.get("session") if isinstance(state, Mapping) else None
                if not isinstance(session, Mapping) or session.get("active") is not True:
                    return None
                epoch = session.get("epoch")
            return epoch if isinstance(epoch, int) and not isinstance(epoch, bool) else None
        except Exception:
            return None

    # ---------------------------------------------------------------- events

    def on_event(self, event: Any) -> None:
        if not isinstance(event, Mapping):
            return
        kind = event.get("type")
        turn_id = event.get("turn_id")
        if kind == "turn.started":
            self._begin_turn_lease(turn_id)
        elif kind == "reply.done":
            self._complete_turn(turn_id, event.get("data"))
        elif kind in ("turn.cancelled", "turn.error"):
            self._mark_turn_cancelled(turn_id)
            self._end_turn_lease(turn_id)
        elif kind == "turn.done":
            self._end_turn_lease(turn_id)

    def _begin_turn_lease(self, turn_id: Any) -> None:
        if not isinstance(turn_id, str) or not turn_id:
            return
        lease = "turn:" + turn_id
        binding = self._runtime.binding
        session = self._session_state()
        with self._lock:
            if lease in self._turn_leases:
                return
            if len(self._turn_leases) >= self._max_turn_leases:
                return
            self._turn_leases[lease] = turn_id
            self._turn_bindings[turn_id] = {
                "token": binding.token if binding is not None else None,
                "epoch": binding.epoch if binding is not None else None,
                "connection_generation": (binding.connection_generation
                                          if binding is not None else None),
                "voice_epoch": session.get("epoch"),
                "started_at": self._clock(),
            }
            self._turns_started += 1
        self._runtime.begin_foreground(lease)

    def _mark_turn_cancelled(self, turn_id: Any) -> None:
        if not isinstance(turn_id, str) or not turn_id:
            return
        with self._lock:
            self._cancelled_turns.add(turn_id)
            while len(self._cancelled_turns) > self._max_turn_leases * 4:
                self._cancelled_turns.pop()

    def _end_turn_lease(self, turn_id: Any) -> None:
        if not isinstance(turn_id, str) or not turn_id:
            return
        lease = "turn:" + turn_id
        with self._lock:
            if self._turn_leases.pop(lease, None) is None:
                return
            self._turn_bindings.pop(turn_id, None)
        self._runtime.end_foreground(lease)

    def _turn_owner(self, turn_id: str) -> dict[str, Any] | None:
        """Decide whether this completion still belongs to its own session."""
        with self._lock:
            recorded = self._turn_bindings.get(turn_id)
            cancelled = turn_id in self._cancelled_turns
            if cancelled:
                self._cancelled_turns.discard(turn_id)
        if cancelled:
            return {"ok": False, "reason": "turn_cancelled"}
        binding = self._runtime.binding
        session = self._session_state()
        if recorded is None:
            # No start observed (e.g. wiring attached mid-turn): accept only a
            # currently live session, still session-fenced.
            if binding is None:
                return {"ok": False, "reason": "no_session"}
            return {"ok": True, "token": binding.token,
                    "reason": "unrecorded_start"}
        recorded_epoch = recorded.get("voice_epoch")
        if (isinstance(recorded_epoch, int) and isinstance(session.get("epoch"), int)
                and recorded_epoch != session.get("epoch")):
            return {"ok": False, "reason": "session_moved"}
        if recorded.get("token") is not None:
            if binding is None or recorded["token"] != binding.token:
                return {"ok": False, "reason": "session_moved"}
            return {"ok": True, "token": binding.token, "reason": "same_session"}
        if binding is None:
            return {"ok": False, "reason": "no_session"}
        return {"ok": True, "token": binding.token, "reason": "session_adopted"}

    def _complete_turn(self, turn_id: Any, data: Any) -> None:
        result = data.get("result") if isinstance(data, Mapping) else None
        if not isinstance(result, Mapping):
            self._end_turn_lease(turn_id)
            return
        user_text = result.get("input_text")
        reply_text = result.get("reply_text")
        if not isinstance(user_text, str) or not user_text.strip():
            self._end_turn_lease(turn_id)
            return
        if not isinstance(reply_text, str):
            reply_text = ""
        owner = self._turn_owner(str(turn_id))
        if not owner.get("ok"):
            with self._lock:
                self._stale_turn_results += 1
            self._end_turn_lease(turn_id)
            return
        token = owner.get("token")
        key = "turn:" + str(turn_id)
        recorded = None
        with self._lock:
            recorded = self._turn_bindings.get(str(turn_id))
        voice_epoch = recorded.get("voice_epoch") if isinstance(recorded, Mapping) else None
        connection_generation = (recorded.get("connection_generation")
                                if isinstance(recorded, Mapping) else None)
        source_row_id = None
        if self._conversation_log is not None:
            try:
                written = self._conversation_log.write_turn(
                    key=key, user_text=user_text, reply_text=reply_text)
            except Exception:
                written = {"error": "write_failed"}
            if isinstance(written, Mapping):
                source_row_id = written.get("user_row_id")
                if isinstance(source_row_id, int) and not isinstance(source_row_id, bool):
                    with self._lock:
                        self._turn_writes += 1
                else:
                    with self._lock:
                        self._turn_write_errors += 1
        # Memory attribution: advance the fixed procedure with the *real*
        # user row id, only when this turn's playback receipt succeeded and
        # only for turns the procedure actually owns. The trigger turn is
        # never consumed as a name; procedure inputs stay in the conversation
        # log and the 50-turn count but are never auto-maintained.
        metrics = result.get("metrics")
        metrics = metrics if isinstance(metrics, Mapping) else {}
        attribution_kind = metrics.get("attribution_kind")
        # Fail closed: a receipt that is absent or anything but True never
        # advances the procedure. "Owner acquired" is not "played to the end".
        attribution_ack_ok = metrics.get("attribution_ack_ok") is True
        procedure_input = bool(metrics.get("enrollment_console_required")) or attribution_kind in (
            "trigger", "name", "confirm", "cancel")
        if attribution_kind is None and not procedure_input:
            # The spoken cancel ("取消") is swallowed by the global stop
            # request path before the pipeline runs. While the fixed procedure
            # is waiting for a name/confirm that turn still cancels it, so the
            # user is never stuck -- and the cancel word is never maintained.
            try:
                fsm_state = self._runtime.attribution_status().get("state")
            except Exception:
                fsm_state = None
            if (fsm_state in ("await_name", "await_confirm")
                    and result.get("route_reason") == "stop_request"):
                try:
                    self._runtime.cancel_attribution("voice_cancel")
                except Exception:
                    pass
                procedure_input = True
        person_id = person_name = None
        if isinstance(source_row_id, int) and not isinstance(source_row_id, bool) \
                and source_row_id > 0 and isinstance(voice_epoch, int) \
                and isinstance(connection_generation, int):
            # Register *this* host-written row with the identity captured for
            # the turn. Only such rows may ever be cited as a source.
            try:
                self._source_ledger.record(
                    source_row_id, session_token=token, voice_epoch=voice_epoch,
                    connection_generation=connection_generation, turn_key=key)
            except Exception:
                pass
            try:
                attribution = self._runtime.handle_turn_attribution(
                    text=user_text, user_row_id=source_row_id,
                    session_token=token, voice_epoch=voice_epoch,
                    connection_generation=connection_generation,
                    turn_key=key,
                    ack_ok=attribution_ack_ok, kind=attribution_kind,
                    triggered=(attribution_kind == "trigger"))
                person_id = attribution.get("person_id")
                person_name = attribution.get("person_name")
                self._speak_attribution_result(
                    attribution_kind, attribution,
                    scope={"session_token": token, "voice_epoch": voice_epoch,
                           "connection_generation": connection_generation},
                    after_turn_id=str(turn_id))
            except Exception:
                person_id = person_name = None
        if person_id is None:
            try:
                person_id, person_name = self._runtime.attribution_person(
                    session_token=token,
                    voice_epoch=voice_epoch if isinstance(voice_epoch, int) else -1,
                    connection_generation=(connection_generation
                                           if isinstance(connection_generation, int)
                                           else -1))
            except Exception:
                person_id = person_name = None
        self._runtime.on_turn_complete(
            user_text=user_text, reply_text=reply_text,
            person_id=person_id, person_name=person_name,
            session_token=token, source_turn_id=source_row_id,
            maintain=not procedure_input and not getattr(self._pipeline, '_automatic_memory_writer', False))
        self._end_turn_lease(turn_id)

    def _on_turn_query(self, text: str, memory_intent: bool = False, *, defer: bool = False, cancel_event=None):
        """Pipeline hook: bounded retrieval before the cloud prompt is built.

        The same hook carries the next explicit user utterance to a running
        enrollment (name collection). A text consumed as a name is *not* turned
        into memory material, so no retrieval runs for it.
        """
        routed = False
        if self._runtime.status().get("enrollment") is not None:
            return
        try:
            routed = bool(self._runtime.on_user_text(text, allow_enrollment=False).get("routed"))
        except Exception:
            routed = False
        if routed:
            return
        _ = memory_intent  # passive + active share one backend call per turn
        # A confirmed presence identity adds that person's related memories;
        # presence alone never decides who is speaking.
        person_ids = ()
        try:
            person_ids = tuple(self._runtime.presence_region().get("person_ids") or ())
        except Exception:
            person_ids = ()
        if defer:
            # Route enrollment text now; perform the costly retrieval once the
            # action worker has started, before composing any cloud prompt.
            return lambda: self._runtime.prepare_turn_query(text, person_ids=person_ids, cancel_event=cancel_event)
        self._runtime.prepare_turn_query(text, person_ids=person_ids)

    def _presence_for_prompt(self) -> dict:
        region = self._runtime.presence_region()
        rows = {}
        if self._face_registry is not None:
            try: rows = {p['person_id']:p for p in self._face_registry.management_persons()}
            except Exception: pass
        people = []
        for p in region.get('people', [])[:3]:
            if not isinstance(p,dict) or not p.get('person_id') or not p.get('name'): continue
            registered = rows.get(p['person_id'], {})
            people.append({'person_id':str(p['person_id'])[:64], 'name':str(p['name'])[:80],
                'relationship':str(registered.get('relationship') or '')[:80],
                'source':region.get('source') or 'confirmed_face_presence', 'speaker_confirmed':False})
        if people:
            region = dict(region)
            region['text'] = ('最近5秒画面识别：' if region.get('source')=='recent_face_presence' else '在场：') + '、'.join(p['name'] +
                (f"（与主人关系：{p['relationship']}）" if p['relationship'] else '') for p in people)
        return {**region,'people':people}

    def _on_enroll_decision(self) -> None:
        with self._lock:
            self._enroll_requests += 1
        return {"started": False, "reason": "console_required"}

    def _on_attribution_decision(self) -> None:
        """Voice path: the typed decision starts the fixed procedure."""
        try:
            self._runtime.request_attribution("decision")
        except Exception:
            pass

    def _on_attribution_turn(self, text: str, *, turn_id: Any = None,
                             source: str = "text",
                             triggered: bool = False) -> dict[str, Any]:
        """Fixed prompt for this turn (pure preview; no state advance here)."""
        try:
            return self._runtime.preview_attribution_turn(
                text=text, turn_id=turn_id, source=source, triggered=triggered)
        except Exception:
            return {"kind": "none", "consume": False, "prompt": ""}

    # ------------------------------------------------------------------- api

    def attribution_status(self) -> dict[str, Any]:
        status = self._runtime.attribution_status()
        region = self._runtime.person_region_state()
        # UI sees explicit state only: no session token, no ESP auth material.
        return {"attribution": status,
                "person_region": {
                    "person_id": region.get("person_id"),
                    "person_name": region.get("person_name"),
                    "revision": region.get("revision"),
                    "refresh_needed": region.get("refresh_needed"),
                    "has_text": bool(region.get("text")),
                }}

    def request_attribution(self, source: str = "ui") -> dict[str, Any]:
        return self._runtime.request_attribution(source)

    def _runtime_scope(self) -> dict[str, Any] | None:
        """The identity a request belongs to, captured *before* any write."""
        binding = self._runtime.binding
        if binding is None:
            return None
        return {"session_token": binding.token, "voice_epoch": binding.epoch,
                "connection_generation": binding.connection_generation}

    def _speak_attribution_result(self, kind: Any,
                                  attribution: Mapping[str, Any], *,
                                  scope: Mapping[str, Any],
                                  after_turn_id: str) -> None:
        """Speak the *real* confirmation outcome after the commit happened.

        The pre-commit prompt is neutral ("正在确认…"), so success wording can
        only ever reach the user once the source row was verified and the
        binding exists. ``begin_say`` proves the program voice slot accepted
        the prompt; it is not a hardware playback ACK.
        """
        if kind != "confirm" or not isinstance(attribution, Mapping):
            return
        prompt = str(attribution.get("prompt") or "").strip()
        if not prompt:
            return
        try:
            spoken = self._runtime.speak_program_prompt(
                prompt, scope=scope, after_turn_id=after_turn_id)
        except Exception:
            return
        with self._lock:
            self._attribution_results += 1
            if isinstance(spoken, Mapping) and spoken.get("spoken"):
                self._attribution_speech += 1

    def confirm_attribution(self, name: str) -> dict[str, Any]:
        """UI one-shot confirm: log a real user row, then bind to its id.

        The scope is captured *before* the row is written; after the write the
        request is re-checked against it. A session switch during the write
        rejects the request and forgets the row it just wrote, instead of
        re-reading the newer binding and adopting it.
        """
        if not isinstance(name, str) or not name.strip() or len(name) > 64:
            return {"started": False, "reason": "invalid_name"}
        if self._conversation_log is None:
            return {"started": False, "reason": "no_conversation_log"}
        scope = self._runtime_scope()
        if scope is None:
            return {"started": False, "reason": "no_session"}
        turn_key = "attribution:%s" % uuid.uuid4().hex
        written = self._conversation_log.write_turn(
            key=turn_key,
            user_text="记忆归属确认：%s" % name.strip(),
            reply_text="")
        row_id = written.get("user_row_id") if isinstance(written, Mapping) else None
        if not isinstance(row_id, int) or isinstance(row_id, bool) or row_id <= 0:
            return {"started": False, "reason": "no_source_row"}
        try:
            self._source_ledger.record(
                row_id, session_token=scope["session_token"],
                voice_epoch=scope["voice_epoch"],
                connection_generation=scope["connection_generation"],
                turn_key=turn_key)
        except Exception:
            pass
        result = self._runtime.confirm_attribution(
            name.strip(), source="ui", user_row_id=row_id,
            turn_key=turn_key, scope=scope)
        if not result.get("started") and result.get("reason") == "stale_scope":
            with self._lock:
                self._stale_ui_requests += 1
            # The row belongs to a retired scope: never citable afterwards.
            try:
                self._source_ledger.forget(row_id)
            except Exception:
                pass
        return result

    def cancel_attribution(self, reason: str = "user_cancel",
                           scope: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """Cancel through the same captured-scope rule as confirm.

        An old UI request that arrives after the session moved on is rejected
        and leaves the newer session's procedure untouched.
        """
        captured = scope if isinstance(scope, Mapping) else self._runtime_scope()
        return self._runtime.cancel_attribution(reason, scope=captured)

    def set_face_registry(self, registry: Any) -> None:
        self._face_registry = registry

    def face_persons(self) -> dict[str, Any]:
        if self._face_registry is None:
            return {"ok": False, "error": "not_available"}
        return {"ok": True, "persons": self._face_registry.management_persons()}

    def update_face_person(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        if self._face_registry is None:
            return {"ok": False, "error": "not_available"}
        try:
            person = self._face_registry.update_person(payload.get("person_id"),payload.get("name"),
                payload.get("relationship"),payload.get("expected_updated_at"))
        except Exception as exc:
            return {"ok": False, "error": getattr(exc, "code", "update_failed")}
        # Drop a cached person profile; future frames resolve the same stable ID.
        self._runtime.clear_person_profile("person_updated")
        with self._lock:
            self._profile_key = None
        return {"ok": True, "person": person}

    def request_enrollment(self, source: str = "ui", *, name: str = "", relationship: str = "",
                           role: str = "member") -> dict[str, Any]:
        if source != "ui":
            return {"started": False, "reason": "console_required"}
        from face_registry import validate_name, RegistryError
        try:
            name = validate_name(name)
            relationship = "主人" if role == "owner" else validate_name(relationship)
            if role not in ("owner", "member"): raise RegistryError("invalid_role")
        except RegistryError as exc:
            return {"started": False, "reason": exc.code}
        if self._face_registry is None:
            return {"started": False, "reason": "not_available"}
        persons = self._face_registry.management_persons()
        if any(p["name"] == name for p in persons):
            return {"started": False, "reason": "duplicate_name"}
        if role == "owner" and any(p["role"] == "owner" for p in persons):
            return {"started": False, "reason": "owner_exists"}
        if self._voice is not None:
            if self._voice.user_turn_active() or self._voice.speech_onset_active():
                return {"started": False, "reason": "user_turn_active"}
            if self._runtime.binding is None:
                return {"started": False, "reason": "wake_required"}
        with self._lock:
            self._enroll_requests += 1
            if self._enrollment_hold_preparing or self._enrollment_audio_hold is not None:
                return {"started": False, "reason": "already_running"}
            self._enrollment_hold_preparing = True
        binding = self._runtime.binding
        acquired = None
        result = {"started": False, "reason": "capture_pause_failed"}
        try:
            if self._voice is not None:
                if binding is None:
                    return {"started": False, "reason": "no_session"}
                ok, value = self._voice.acquire_enrollment_capture_hold(binding.token, binding.connection_generation)
                if not ok:
                    return {"started": False, "reason": value}
                acquired = value
                with self._lock:
                    self._enrollment_audio_hold = (acquired, binding)
                if self._runtime.binding != binding:
                    return {"started": False, "reason": "stale_session"}
            result = self._runtime.request_enrollment(source,
                registration_details={"name": name, "relationship": relationship, "role": role})
            return result
        finally:
            with self._lock:
                self._enrollment_hold_preparing = False
                if not result.get("started"):
                    self._enrollment_audio_hold = None
            if acquired is not None and not result.get("started"):
                self._voice.release_enrollment_capture_hold(acquired)

    def submit_name(self, text: str) -> dict[str, Any]:
        return self._runtime.on_user_text(text)

    def cancel_enrollment(self, reason: str = "user_cancel") -> dict[str, Any]:
        return self._runtime.cancel_enrollment(reason)

    # ------------------------------------------------------- person profile

    def _profile_target(self) -> dict[str, Any]:
        """The one person the automatic person region may describe right now.

        The automatic profile follows **only** a stable single-person presence:
        unknown / multi-face / person-switch clears it at once. An explicit
        attribution is not a presence identity -- it only decides whose facts
        get written -- so it never overrides what the camera sees and never
        hides another present person's profile.
        """
        runtime = self._runtime
        binding = runtime.binding
        if binding is None:
            return {"person_id": None, "person_name": None, "source": "none"}
        presence = runtime.presence_region()
        ids = list(presence.get("person_ids") or [])
        names = list(presence.get("names") or [])
        if len(ids) == 1:
            return {"person_id": ids[0],
                    "person_name": names[0] if names else ids[0],
                    "source": "auto_presence"}
        return {"person_id": None, "person_name": None,
                "source": "multi_face" if len(ids) > 1 else "no_identity"}

    def _maybe_refresh_person_profile(self) -> dict[str, Any]:
        """One async profile extraction when identity/revision/window changed.

        The query runs in a single background slot and its result is published
        only inside the request's immutable scope (session + person + request
        generation + revision). Identity changes, unknown/multi-face and
        session ends revoke the readable material *and* every in-flight
        request immediately -- never "at the next poll".
        """
        runtime = self._runtime
        binding = runtime.binding
        if binding is None:
            return {"state": "no_session"}
        memory = getattr(runtime, "memory_backend", None)
        if memory is None:
            return {"state": "no_memory"}
        target = self._profile_target()
        person_id = target.get("person_id")
        person_name = target.get("person_name")
        region = runtime.person_region_state()
        if not person_id:
            # Unknown / multi-face: revoke old material at once so a stale
            # profile can never masquerade as the current person.
            if region.get("text") or region.get("person_id") is not None:
                runtime.clear_person_profile(str(target.get("source")))
                with self._lock:
                    self._profile_key = None
            return {"state": str(target.get("source") or "no_identity")}
        if region.get("person_id") not in (None, person_id):
            runtime.clear_person_profile("identity_changed")
            with self._lock:
                self._profile_key = None
            region = runtime.person_region_state()
        turn_index = int(runtime.status().get("turn_index", 0) or 0)
        # The dedup window is static for the backend's lifetime: read it once.
        with self._lock:
            window = self._profile_window_value
        if window is None:
            window = 50
            try:
                budget = memory.status().get("budget") or {}
                window = int(budget.get("dedup_window_turns",
                                        budget.get("dedup_window", 50)) or 50)
            except Exception:
                window = 50
            with self._lock:
                self._profile_window_value = window
        # Steady state: a published profile anchored inside its window answers
        # the prompt already. The poll runs many times per second, so it must
        # not issue a SQLite query per tick -- the revision is re-probed once
        # per *turn* (a revision can only move when a turn was committed) and
        # immediately whenever the region asks for a refresh.
        with self._lock:
            busy_now = self._profile_busy
            probe_turn = self._profile_probe_turn
            settled = (not busy_now
                       and region.get("person_id") == person_id
                       and bool(region.get("text"))
                       and not region.get("refresh_needed")
                       and isinstance(region.get("turn_index"), int)
                       and (turn_index - int(region["turn_index"])) <= window)
            probe_due = (probe_turn is None or turn_index > int(probe_turn)
                         or region.get("refresh_needed")
                         or not region.get("text"))
            if settled and not probe_due:
                return {"state": "fresh", "person_id": person_id}
            self._profile_probe_turn = turn_index
        try:
            snapshot = memory.profile_for_prompt(
                binding.token, person_id, turn_index)
        except Exception:
            snapshot = {}
        revision = snapshot.get("revision")
        # One host entry answers exactly the same turn window the backend
        # query cache serves (``tidx - cached_turn <= dedup_window``): the
        # entry is anchored at the turn it was computed at and expires when
        # the live turn index has moved past that window -- never on an
        # absolute ``turn // 50`` bucket boundary that ignores the fetch
        # point. Crossing the window therefore costs exactly one SQL.
        key = (person_id, revision, turn_index)
        with self._lock:
            cached = self._profile_key
            fresh = (cached is not None
                     and cached[0] == person_id
                     and cached[1] == revision
                     and turn_index - int(cached[2]) <= window
                     and region.get("person_id") == person_id
                     # A cached key with no readable text is not fresh: a
                     # clear / read-fence drop must re-query, never be
                     # answered from the key alone.
                     and bool(region.get("text"))
                     and not region.get("refresh_needed"))
            if fresh:
                return {"state": "fresh", "person_id": person_id}
            if self._profile_busy:
                return {"state": "busy"}
            self._profile_busy = True
        session_token = binding.token

        def run() -> None:
            # The immutable scope is captured BEFORE the query runs, naming
            # exactly which session/person/revision/window the result may
            # answer. Any clear or identity switch kills it.
            scope = runtime.begin_profile_request(
                person_id=person_id, person_name=person_name or "",
                revision=revision, turn_index=turn_index,
                source=target.get("source") or "auto", window=window)
            if scope is None:
                with self._lock:
                    self._profile_busy = False
                    self._profile_drops += 1
                return
            text = ""
            result_revision = None
            degraded = False
            try:
                result = memory.retrieve(
                    "", session_token=session_token, turn_index=turn_index,
                    mode="profile", person_ids=(person_id,))
                degradation = getattr(result, "degradation", None)
                items = getattr(result, "items", ()) or ()
                result_revision = getattr(result, "revision", None)
                degraded = bool(degradation) and degradation not in (
                    "empty_query", None)
                lines = []
                if person_name:
                    # The cloud reply must see the confirmed name next to that
                    # person's real linked memories.
                    lines.append("人物：%s" % person_name)
                for item in items:
                    label = getattr(item, "person_id", person_id)
                    body = " ".join(str(getattr(item, "text", "")).split())
                    if body:
                        lines.append("[person:%s] %s" % (label, body))
                text = "\n".join(lines)[:1200]
            except Exception:
                degraded = True
            published = False
            # A live identity change since the request started is re-checked
            # here as well (the poll may not have observed it yet).
            current = self._profile_target()
            if current.get("person_id") != person_id:
                runtime.clear_person_profile("identity_changed")
            else:
                # The live revision is a SQLite SELECT: read it here, outside
                # the runtime lock, and hand the value in. The publish still
                # re-checks the whole scope atomically inside the lock.
                live_revision = None
                try:
                    live_revision = memory.status().get("revision")
                except Exception:
                    live_revision = None
                try:
                    published = bool(runtime.set_person_profile(
                        scope=scope, text=text, revision=result_revision,
                        degraded=degraded, live_revision=live_revision))
                except Exception:
                    published = False
            with self._lock:
                self._profile_busy = False
                self._profile_refreshes += 1
                if published:
                    self._profile_key = key
                else:
                    # Errors and dropped results must never look fresh.
                    self._profile_drops += 1
                    if self._profile_key == key:
                        self._profile_key = None

        threading.Thread(target=run, name="person-profile", daemon=True).start()
        return {"state": "refreshing", "person_id": person_id}
    def status(self) -> dict[str, Any]:
        runtime_status = self._runtime.status()
        with self._lock:
            return {
                "agent": runtime_status,
                "wiring": {
                    "attached": self._attached,
                    "ticker": bool(self._ticker and self._ticker.is_alive()),
                    "session_starts": self._session_starts,
                    "session_ends": self._session_ends,
                    "last_reason": self._last_reason,
                    "turns_started": self._turns_started,
                    "turn_writes": self._turn_writes,
                    "turn_write_errors": self._turn_write_errors,
                    "stale_turn_results": self._stale_turn_results,
                    "pending_turn_bindings": len(self._turn_bindings),
                    "frames_forwarded": self._frames_forwarded,
                    "frames_dropped": self._frames_dropped,
                    "enroll_requests": self._enroll_requests,
                    "profile_refreshes": self._profile_refreshes,
                    "profile_drops": self._profile_drops,
                    "profile_busy": bool(self._profile_busy),
                    "attribution_results": self._attribution_results,
                    "attribution_speech": self._attribution_speech,
                    "stale_ui_requests": self._stale_ui_requests,
                    "source_ledger": self._source_ledger.status(),
                    "foreground": sorted(self._turn_leases),
                },
            }
