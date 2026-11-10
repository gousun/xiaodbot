"""Bounded PC-side voice coordinator for ESP PCM capture/playback."""
from __future__ import annotations

import http.client
import inspect
import ipaddress
import json
import queue
import re
import socket
import threading
import time
import uuid
import traceback
from collections import deque
from typing import Any

from mimo_api import MiMoError, build_mimo_asr, build_mimo_tts
from ark_voice import ArkAsr, ArkTTS
from voice_session import VoiceSession
from audio_transport import encode_mulaw, mulaw_available
from voice_limits import (MAX_SPEECH_TURN_SECONDS, SPEECH_SEGMENT_MAX_CHARS,
                          SpeechDeadlineCancel, split_speech_segments)

try:
    from voice_endpointing import EndpointDetector
except Exception:  # The device coordinator remains usable with legacy firmware.
    EndpointDetector = None

MAX_CAPTURE_MS = 8000
MAX_PCM_BYTES = 1_280_000
MAX_TEXT_CHARS = 1200
STREAM_CHUNK_BYTES = 8192
# Negotiate the firmware's limit. Amortize per-request LAN latency while
# retaining exact, sequential acknowledgements and bounded receive deadlines.
DEVICE_STREAM_CHUNK_BYTES = 16384
STREAM_TIMEOUT_SECONDS = 120.0
STREAM_START_BUSY_WAIT_SECONDS = 15.0
STREAM_START_BUSY_BACKOFF_INITIAL_SECONDS = 0.05
STREAM_START_BUSY_BACKOFF_MAX_SECONDS = 0.2
ACTION_HANDOFF_TIMEOUT_SECONDS = 15.0
CAPTURE_MAX_RESPONSE_BYTES = 8000 * 32
AUTO_CAPTURE_MS = 20000
AUTO_CAPTURE_MAX_BYTES = 20000 * 32
EXIT_PHRASES = {"结束对话", "停止对话", "再见"}
SESSION_MODE_BOUNDED = "bounded"
SESSION_MODE_CONTINUOUS = "continuous"
SESSION_MODES = (SESSION_MODE_BOUNDED, SESSION_MODE_CONTINUOUS)
_BUSY_PHASES = {"recording", "recognizing", "thinking", "synthesizing", "playing"}


def _empty_metrics() -> dict:
    return {"capture_bytes": 0, "capture_chunks": 0,
            "asr_ms": None, "asr_input_streaming": False, "asr_upload_bytes": 0,
            "asr_first_partial_ms": None, "asr_stream_ms": None,
            "reply_wait_ms": None, "first_audio_from_asr_ms": None,
            "sent_audio_bytes": 0, "sent_wire_audio_bytes": 0, "audio_encoding": "pcm_s16le", "sent_audio_chunks": 0,
            "speech_segments_total": 0, "speech_segments_completed": 0,
            "first_audio_ms": None, "device_first_play_ms": None, "tts_finished_ms": None,
            "max_chunk_roundtrip_ms": 0, "chunk_roundtrip_total_ms": 0,
            "backpressure_retries": 0, "chunk_ack_reconciled_count": 0, "device_underrun_count": None,
            "device_queue_depth": None, "device_pending_bytes": None,
            "device_buffered_bytes": None,
            "source_gap_ms": 0, "device_stream_chunk_bytes": None, "slow_chunk_requests": [],
            "first_tts_pcm_bytes": 0, "tts_pcm_bytes_produced": 0,
            "stream_start_retries": 0, "stream_start_wait_ms": 0,
            "stream_start_last_http_status": None, "stream_start_error": None,
            "chunk_ack_failure": None, "chunk_ack_http_status": None,
            "chunk_ack_seq": None, "chunk_ack_expected_next_seq": None,
            "chunk_ack_actual_next_seq": None,
            "chunk_ack_expected_accepted_bytes": None,
            "chunk_ack_actual_accepted_bytes": None,
            "chunk_ack_error_code": None, "chunk_ack_response_kind": None,
            "chunk_ack_status_stream_error": None,
            "chunk_ack_status_received_bytes": None,
            "chunk_ack_status_played_bytes": None,
            "chunk_ack_status_received_chunks": None,
            "chunk_ack_status_queue_depth": None,
            "chunk_ack_status_pending_bytes": None,
            "chunk_ack_status_underrun_count": None,
            "chunk_ack_status_busy": None,
            "chunk_ack_status_phase": None,
            "chunk_ack_acked_chunks": 0,
            "chunk_rx_seq": None, "chunk_rx_expected_bytes": None,
            "chunk_rx_received_bytes": None, "chunk_rx_timeouts": None,
            "chunk_rx_stage": None, "chunk_rx_err": None,
            "capture_failure": None, "capture_failure_bytes": None,
            "capture_failure_chunks": None,
            "playback_started_before_tts_eof": False, "played_audio_bytes": 0}


class VoiceError(RuntimeError):
    pass


class _CaptureTransportError(VoiceError):
    """A failed capture transport; never accept its partial ASR result."""


class _NoSpeechRecognized(VoiceError):
    """A successful ASR request produced no usable transcript."""


class _RuntimeTurnCancelled(VoiceError):
    pass


class DeviceVoice:
    """One bounded worker. Device tokens and PCM never leave this object."""

    def __init__(self, device_link: Any, runtime: Any, config: dict | None = None,
                 config_path: str | None = None) -> None:
        self.link = device_link
        self.runtime = runtime
        cfg = config if isinstance(config, dict) else {}
        speech_cfg = cfg.get("speech") if isinstance(cfg.get("speech"), dict) else {}
        configured_volume = speech_cfg.get("volume_percent", 50)
        if isinstance(configured_volume, bool) or not isinstance(configured_volume, int) or not 0 <= configured_volume <= 100:
            configured_volume = 50
        self._config = cfg
        self._config_path = config_path
        self._volume_lock = threading.RLock()
        self._volume_percent = configured_volume
        self._confirmed_volume: int | None = None
        self._volume_synced = False
        self._volume_generation: int | None = None
        asr_cfg = cfg.get("asr") if isinstance(cfg.get("asr"), dict) else {}
        tts_cfg = cfg.get("tts") if isinstance(cfg.get("tts"), dict) else {}
        self.asr = build_mimo_asr(asr_cfg) if asr_cfg.get("provider", "mimo") == "mimo" and asr_cfg.get("api_key") else None
        self.tts = build_mimo_tts(tts_cfg) if tts_cfg.get("provider", "mimo") == "mimo" and tts_cfg.get("api_key") else None
        if asr_cfg.get("provider") == "ark" and asr_cfg.get("api_key"):
            self.asr = ArkAsr(asr_cfg["api_key"])
        if tts_cfg.get("provider") == "ark" and tts_cfg.get("api_key"):
            self.tts = ArkTTS(tts_cfg["api_key"], tts_cfg.get("voice") or "zh_female_vv_uranus_bigtts")
        self._lock = threading.RLock()
        self._jobs: queue.Queue = queue.Queue(maxsize=1)
        self._control_requests: queue.Queue = queue.Queue(maxsize=1)
        self._events: queue.Queue = queue.Queue(maxsize=64)
        self._trial_speech_states: dict[str, dict[str, Any]] = {}
        self._closed = threading.Event()
        self._closing = threading.Event()
        self._task_done = threading.Event()
        self._task_done.set()
        self._worker_running = False
        self._exclusive = False
        self._enrollment_capture_hold = None
        self._generation = 0
        self._cancel: threading.Event | None = None
        self._active_turn: str | None = None
        self._last_completed_turn_id: str | None = None
        self._active_link_generation: int | None = None
        self._device_maybe_busy = False
        self._state: dict[str, Any] = {
            "phase": "idle", "busy": False, "transcript": "", "reply": "",
            "error": None, "job_id": None, "streaming": True,
            "metrics": _empty_metrics(),
        }
        speech_conversation = speech_cfg.get("conversation") if isinstance(speech_cfg.get("conversation"), dict) else {}
        window_ms = speech_conversation.get("followup_window_ms", 30000)
        if isinstance(window_ms, bool) or not isinstance(window_ms, int) or not 5000 <= window_ms <= 120000:
            window_ms = 30000
        session_mode = speech_conversation.get("session_mode", SESSION_MODE_BOUNDED)
        if session_mode not in (SESSION_MODE_BOUNDED, SESSION_MODE_CONTINUOUS):
            session_mode = SESSION_MODE_BOUNDED
        idle_ms=speech_conversation.get('idle_timeout_ms',120000)
        if type(idle_ms) is not int or not 30000<=idle_ms<=1800000:idle_ms=120000
        self._session = VoiceSession(window_ms / 1000.0, mode=session_mode,idle_timeout_seconds=idle_ms/1000.0)
        self._idle_coordinator = None
        self._session_epoch: int | None = None
        # (token, connection_generation) the active session was started on.
        # Read/written under self._lock so teardown and activation cannot interleave.
        # Optional idle-gap hook: called between a finished no-speech capture
        # and the next one, so the host may take exactly one new frame there.
        self._idle_gap_handler = None
        self._idle_gap_budget_sec = 1.0
        self._idle_gap_calls = 0
        # Proactive (idle-observation) speech slot: at most one pending line,
        # played only by the session worker through the serial playback path.
        self._proactive: dict | None = None
        self._proactive_counts = {"queued": 0, "played": 0, "dropped": 0}
        # Enrollment (guided face registration) prompt slot. One job at a time,
        # played by the same serial session worker through ``_stream_play``, so
        # "done" only ever means the device reported the whole stream played.
        self._prompt_job: dict | None = None
        self._prompt_history: dict[str, dict[str, Any]] = {}
        self._prompt_counts = {"queued": 0, "playing": 0, "played": 0,
                               "failed": 0, "cancelled": 0, "dropped": 0}
        # PC agent-session UUID -> (voice epoch, connection generation, ESP
        # link). The UUID is what face/agent workers may see; the ESP auth token
        # stays inside this object.
        self._agent_sessions: dict[str, tuple[int, int, tuple[str, int] | None]] = {}
        # Real speech-onset signal (set the moment the endpoint detector
        # promotes a speech start inside a capture). Observers need it to give
        # way immediately instead of waiting for ASR/_active_turn to appear.
        self._onset_event = threading.Event()
        self._session_link: tuple[str, int] | None = None
        self._admitted_generation = -1
        self._active_token: str | None = None
        self._endpoint_detector = None
        endpoint_cfg = speech_cfg.get("endpointing") if isinstance(speech_cfg.get("endpointing"), dict) else {}
        if EndpointDetector is not None:
            try: self._endpoint_detector = EndpointDetector(endpoint_cfg)
            except Exception: self._endpoint_detector = None
        self._voice_history: deque[dict] = deque(maxlen=12)
        self._worker = threading.Thread(target=self._run, name="device-voice-worker", daemon=True)
        self._control_worker = threading.Thread(target=self._run_control, name="device-voice-control", daemon=True)
        self._volume_worker = threading.Thread(target=self._sync_saved_volume, name="device-voice-volume", daemon=True)
        self._worker.start()
        self._control_worker.start()
        self._volume_worker.start()
        if runtime is not None:
            # 宿主可能是 legacy stub 或测试里的 fake，没有事件总线。
            # 同项目里 cloud_action_control / service 都用 getattr 兜这一层，
            # 这里硬调用会让构造在中途抛异常、对象只造了一半；之后任何用到
            # self._lock 的地方都变成 AttributeError，真正的原因反而看不见。
            add_listener = getattr(runtime, 'add_event_listener', None)
            if callable(add_listener):
                add_listener(self.on_runtime_event)

    def _call_connection(self, expected_generation: int | None = None,
                         expected_token: str | None = None) -> dict:
        """Call ``_connection`` with whatever the host's version accepts.

        A host may replace ``_connection`` with a legacy stub that only takes the
        generation. Branch on the signature instead of swallowing TypeError, so a
        real programming error inside the call still surfaces.
        """
        method = self._connection
        if expected_token is None:
            return method(expected_generation)
        try:
            parameters = inspect.signature(method).parameters
        except (TypeError, ValueError):
            return method(expected_generation)
        accepts = ("expected_token" in parameters or
                   any(p.kind is inspect.Parameter.VAR_KEYWORD
                       for p in parameters.values()))
        if accepts:
            return method(expected_generation, expected_token=expected_token)
        return method(expected_generation)

    def _session_invalidate_if_current(self, epoch: Any, reason: str) -> bool:
        """Epoch-scoped session invalidation with a legacy fallback.

        Hosts that only implement ``invalidate(reason)`` get the old
        unconditional behaviour; the return value keeps its meaning (True when
        the caller may drop its session bookkeeping).
        """
        scoped = getattr(self._session, "invalidate_if_current", None)
        if callable(scoped):
            try:
                return bool(scoped(epoch, reason))
            except Exception:
                return False
        try:
            self._session.invalidate(reason)
        except Exception:
            return False
        return True

    @staticmethod
    def _valid_identity(identity: Any) -> bool:
        return (isinstance(identity, tuple) and len(identity) == 2
                and isinstance(identity[0], str) and bool(identity[0])
                and isinstance(identity[1], int) and not isinstance(identity[1], bool))

    def _live_identity(self) -> tuple[str, int] | None:
        """Local metadata read (no HTTP); the only way UI/legacy entries learn who
        owns the link. Returns None when the link cannot name itself, in which
        case no device session may be activated."""
        try:
            connection = self.link.ota_connection()
        except Exception:
            return None
        if not isinstance(connection, dict):
            return None
        token = connection.get("token")
        generation = connection.get("connection_generation")
        if (isinstance(token, str) and token and isinstance(generation, int)
                and not isinstance(generation, bool)):
            return (token, generation)
        return None

    @staticmethod
    def _capability(device_status: dict) -> bool:
        device = device_status.get("device") or {}
        return bool(device.get("connected") and "voice" in (device.get("capabilities") or []))

    def _session_status(self) -> dict:
        result = self._session.status()
        device = self.link.status().get("device") or {}
        capabilities = device.get("capabilities") or []
        result.update(device_auto_capture_supported="auto_capture" in capabilities,
                      device_wake_word_supported="wake_word" in capabilities)
        return result

    def status(self) -> dict:
        with self._lock:
            state = dict(self._state)
            state["history"] = list(self._voice_history)
            state["device_playback_busy"] = bool(self._device_maybe_busy)
            state["worker_active"] = bool(self._worker_running or not self._task_done.is_set())
            hold = getattr(self, "_enrollment_capture_hold", None)
            state["enrollment_capture_hold"] = bool(hold and hold.get("ready"))
            state["guided_prompt_diagnostics"] = dict(getattr(self, "_guided_prompt_diagnostics", {}))
            state["guided_prompt_counts"] = dict(getattr(self, "_prompt_counts", {}))
        supported = self._capability(self.link.status())
        state["supported"] = supported
        state["runtime_available"] = self.runtime is not None
        state["streaming"] = True
        state["session"] = self._session_status()
        state["endpoint"] = self._endpoint_detector.status() if self._endpoint_detector is not None else {
            "available": False, "reason": "endpoint detector unavailable"}
        with self._volume_lock:
            state["volume_percent"] = self._confirmed_volume
            state["volume_target_percent"] = self._volume_percent
            state["volume_synced"] = self._volume_synced
        return {"ok": True, "voice": state}

    def get_settings(self) -> dict:
        speech = self._config.get("speech") if isinstance(self._config.get("speech"), dict) else {}
        conversation = speech.get("conversation") if isinstance(speech.get("conversation"), dict) else {}
        endpointing = speech.get("endpointing") if isinstance(speech.get("endpointing"), dict) else {}
        # Report the mode the session object actually runs with, so a legacy
        # config without the field is never displayed as "continuous".
        reported = dict(conversation)
        reported.setdefault("session_mode", self._session.mode)
        return {"ok": True, "speech": {"conversation": reported,
                "endpointing": dict(endpointing)}, "session": self._session_status(),
                "endpoint": self._endpoint_detector.status() if self._endpoint_detector is not None else {"available": False}}

    def set_settings(self, settings: Any) -> tuple[int, dict]:
        """Validate and apply whitelisted voice settings, fencing active work."""
        if not isinstance(settings, dict):
            return 400, {"ok": False, "error": "settings must be an object"}
        speech = settings.get("speech", settings)
        if not isinstance(speech, dict):
            return 400, {"ok": False, "error": "speech settings must be an object"}
        if set(speech) - {"conversation", "endpointing"} or not speech:
            return 400, {"ok": False, "error": "unknown or empty speech settings"}
        conversation = speech.get("conversation")
        endpointing = speech.get("endpointing")
        if conversation is not None:
            if not isinstance(conversation, dict):
                return 400, {"ok": False, "error": "conversation settings must be an object"}
            if set(conversation) - {"enabled", "followup_window_ms", "session_mode"}:
                return 400, {"ok": False, "error": "unknown conversation setting"}
            window = conversation.get("followup_window_ms", 30000)
            enabled = conversation.get("enabled", True)
            mode = conversation.get("session_mode", SESSION_MODE_BOUNDED)
            if (isinstance(window, bool) or not isinstance(window, int) or not 5000 <= window <= 120000 or
                    not isinstance(enabled, bool)):
                return 400, {"ok": False, "error": "invalid conversation settings"}
            if not isinstance(mode, str) or mode not in SESSION_MODES:
                return 400, {"ok": False, "error": "invalid session mode"}
        if endpointing is not None and not isinstance(endpointing, dict):
            return 400, {"ok": False, "error": "endpointing settings must be an object"}
        if endpointing is not None:
            allowed = {"enabled", "backend", "vad_threshold", "vad_silence_ms",
                       "smart_turn_candidate_ms", "long_silence_ms", "pre_roll_ms",
                       "min_speech_ms", "max_duration_ms", "allow_energy_fallback"}
            if set(endpointing) - allowed:
                return 400, {"ok": False, "error": "unknown endpointing setting"}
            if "enabled" in endpointing and not isinstance(endpointing["enabled"], bool):
                return 400, {"ok": False, "error": "endpointing enabled must be boolean"}
            if "allow_energy_fallback" in endpointing and not isinstance(endpointing["allow_energy_fallback"], bool):
                return 400, {"ok": False, "error": "energy fallback must be boolean"}
            if "backend" in endpointing and (not isinstance(endpointing["backend"], str) or
                    endpointing["backend"] not in ("silero_smart_turn", "silero_vad")):
                return 400, {"ok": False, "error": "invalid endpointing backend"}
            ranges = {"vad_threshold": (0.0, 1.0), "vad_silence_ms": (100, 3000),
                      "smart_turn_candidate_ms": (100, 3000), "long_silence_ms": (500, 8000),
                      "pre_roll_ms": (0, 1000), "min_speech_ms": (32, 3000),
                      "max_duration_ms": (1000, AUTO_CAPTURE_MS)}
            for key, (low, high) in ranges.items():
                if key not in endpointing:
                    continue
                value = endpointing[key]
                if (isinstance(value, bool) or not isinstance(value, (int, float)) or
                        not low <= value <= high or (key != "vad_threshold" and not isinstance(value, int))):
                    return 400, {"ok": False, "error": f"invalid endpointing setting: {key}"}
        turn_to_cancel = None
        was_active = False
        cancel_generation = None
        with self._lock:
            self._generation += 1
            cancel_generation = self._generation
            if self._cancel is not None:
                self._cancel.set()
                was_active = bool(self._state.get("busy"))
                turn_to_cancel = self._active_turn
                if self._state.get("busy"):
                    self._state.update(phase="cancelled", busy=True, error=None)
            self._session.invalidate("settings_changed")
            self._session_epoch = None
            self._session_link = None
            if conversation is not None:
                current = {}
                speech_cfg = self._config.get("speech")
                if isinstance(speech_cfg, dict) and isinstance(speech_cfg.get("conversation"), dict):
                    current = dict(speech_cfg["conversation"])
                # Merge instead of replace: sending only session_mode must not
                # drop enabled / followup_window_ms from the stored settings.
                merged = dict(current)
                merged.update(conversation)
                merged.setdefault("session_mode", self._session.mode)
                self._config.setdefault("speech", {})["conversation"] = dict(merged)
                # Keep the same session object so its epoch counter stays
                # monotonic across settings changes; a replacement object would
                # restart at epoch 1 and collide with pre-reconfigure tokens.
                self._session.reconfigure(
                    merged.get("followup_window_ms", 30000) / 1000.0,
                    mode=merged.get("session_mode", SESSION_MODE_BOUNDED))
            if endpointing is not None:
                if self._endpoint_detector is not None:
                    try:
                        self._endpoint_detector.set_settings(endpointing)
                    except Exception:
                        return 503, {"ok": False, "error": "endpoint detector settings could not be applied"}
                elif EndpointDetector is not None:
                    try:
                        self._endpoint_detector = EndpointDetector(endpointing)
                    except Exception:
                        return 503, {"ok": False, "error": "endpoint detector settings could not be applied"}
                self._config.setdefault("speech", {})["endpointing"] = dict(endpointing)
        if cancel_generation is not None and was_active:
            try: self._control_requests.put_nowait({"turn_id": turn_to_cancel,
                                                     "generation": cancel_generation})
            except queue.Full: pass
        return 200, self.get_settings()

    @property
    def volume(self) -> int | None:
        """Last volume confirmed by the connected ESP, if any."""
        with self._volume_lock:
            return self._confirmed_volume

    def set_volume(self, volume: Any) -> tuple[int, dict]:
        if isinstance(volume, bool) or not isinstance(volume, int) or not 0 <= volume <= 100:
            return 400, {"ok": False, "error": "volume must be an integer from 0 to 100"}
        device_state = self.link.status()
        if device_state.get("maintenance", {}).get("active"):
            return 409, {"ok": False, "error": "device maintenance is in progress"}
        if not self._capability(device_state):
            return 503, {"ok": False, "error": "device voice is unavailable; volume was not applied"}
        try:
            connection = self._connection()
        except VoiceError:
            return 503, {"ok": False, "error": "device voice is unavailable; volume was not applied"}
        body = json.dumps({"volume": volume}, separators=(",", ":")).encode("utf-8")
        with self._volume_lock:
            try:
                data = self._device_json_on(connection, "/voice/volume", method="POST",
                                            body=body, timeout=3.0)
            except VoiceError:
                return 502, {"ok": False, "error": "device did not confirm the volume change"}
            confirmed = data.get("volume")
            if isinstance(confirmed, bool) or not isinstance(confirmed, int) or confirmed != volume:
                return 502, {"ok": False, "error": "device returned an invalid volume confirmation"}
            try:
                self._connection(connection["connection_generation"])
            except VoiceError:
                return 503, {"ok": False, "error": "device session changed before volume confirmation"}
            self._confirmed_volume = volume
            self._volume_synced = True
            self._volume_generation = connection["connection_generation"]
        return 200, {"ok": True, "volume": volume}

    def remember_saved_volume(self, volume: int) -> None:
        with self._volume_lock:
            self._volume_percent = volume
            speech = self._config.setdefault("speech", {})
            if isinstance(speech, dict): speech["volume_percent"] = volume
            if self._confirmed_volume == volume and self._volume_generation is not None:
                self._volume_synced = True

    def _sync_saved_volume(self) -> None:
        attempted_generation: int | None = None
        retry_after = 0.0
        while not self._closed.wait(0.25):
            try:
                link_state = self.link.status()
                if (link_state.get("maintenance", {}).get("active") or
                        not self._capability(link_state)):
                    with self._volume_lock:
                        self._volume_synced = False
                        self._volume_generation = None
                        self._confirmed_volume = None
                    attempted_generation = None
                    continue
                connection = self._connection()
            except VoiceError:
                with self._volume_lock:
                    self._volume_synced = False
                    self._volume_generation = None
                    self._confirmed_volume = None
                attempted_generation = None
                continue
            generation = connection["connection_generation"]
            now = time.monotonic()
            if generation == attempted_generation and now < retry_after:
                continue
            with self._volume_lock:
                if self._volume_synced and self._volume_generation == generation:
                    continue
                volume = self._volume_percent
                try:
                    current = self._device_json_on(connection, "/voice/status", timeout=3.0)
                    reported = current.get("volume")
                    if isinstance(reported, int) and not isinstance(reported, bool) and 0 <= reported <= 100:
                        self._confirmed_volume = reported
                    if reported == volume:
                        self._connection(generation)
                        self._volume_synced = True
                        self._volume_generation = generation
                        attempted_generation = generation
                        retry_after = 0.0
                        continue
                    data = self._device_json_on(connection, "/voice/volume", method="POST",
                        body=json.dumps({"volume": volume}, separators=(",", ":")).encode("utf-8"), timeout=3.0)
                    confirmed = data.get("volume")
                    if isinstance(confirmed, int) and not isinstance(confirmed, bool) and confirmed == volume:
                        self._connection(generation)
                        self._confirmed_volume = volume
                        self._volume_synced = True
                        self._volume_generation = generation
                        attempted_generation = generation
                        retry_after = 0.0
                        continue
                except VoiceError:
                    pass
            attempted_generation = generation
            retry_after = time.monotonic() + 2.0

    def _set(self, generation: int, phase: str, **fields: Any) -> bool:
        with self._lock:
            if generation != self._generation or self._closed.is_set():
                return False
            self._state.update(phase=phase, busy=phase in _BUSY_PHASES, **fields)
            return True

    def _update_metrics(self, generation: int, **fields: Any) -> None:
        with self._lock:
            if generation != self._generation or self._closed.is_set():
                return
            metrics = dict(self._state.get("metrics") or _empty_metrics())
            metrics.update(fields)
            self._state["metrics"] = metrics

    def _reset_turn_metrics(self, generation: int) -> None:
        """Start a *new* turn's counters (R19-D).

        Playback and capture counters belong to one turn: a capture that fails
        before playback must not report the previous turn's played bytes, and
        the previous turn's completed receipt keeps its own numbers.
        """
        self._reset_playback_metrics(generation)
        self._update_metrics(generation, capture_bytes=0, capture_chunks=0,
                             capture_failure=None, capture_failure_bytes=None,
                             capture_failure_chunks=None, asr_ms=None,
                             reply_wait_ms=None, first_audio_from_asr_ms=None,
                             played_audio_bytes=None)

    def _record_capture_failure(self, task: dict, generation: int, reason: str,
                                received_bytes: int, received_chunks: int) -> None:
        """Bounded numeric identity of one failed capture (no PCM, no text)."""
        record = task.get("capture")
        if isinstance(record, dict):
            record.update(capture_bytes=int(received_bytes),
                          capture_chunks=int(received_chunks),
                          capture_reason=str(reason)[:32], phase="failed")
        self._update_metrics(generation, capture_failure=str(reason)[:32],
                             capture_failure_bytes=int(received_bytes),
                             capture_failure_chunks=int(received_chunks))

    def _reset_playback_metrics(self, generation: int) -> None:
        """Start fresh stream counters while retaining this turn's capture counts."""
        self._update_metrics(generation, sent_audio_bytes=0, sent_wire_audio_bytes=0, audio_encoding='pcm_s16le', sent_audio_chunks=0,
                             speech_segments_total=0, speech_segments_completed=0,
                             first_audio_ms=None, device_first_play_ms=None, tts_finished_ms=None,
                             max_chunk_roundtrip_ms=0, chunk_roundtrip_total_ms=0,
                             backpressure_retries=0, chunk_ack_reconciled_count=0, device_underrun_count=None,
                             device_queue_depth=None, device_pending_bytes=None,
                             device_buffered_bytes=None,
                               source_gap_ms=0, slow_chunk_requests=[], playback_started_before_tts_eof=False,
                             first_tts_pcm_bytes=0, tts_pcm_bytes_produced=0,
                             stream_start_retries=0, stream_start_wait_ms=0,
                             stream_start_last_http_status=None, stream_start_error=None,
                              chunk_ack_failure=None, chunk_ack_http_status=None,
                              chunk_ack_seq=None, chunk_ack_expected_next_seq=None,
                              chunk_ack_actual_next_seq=None,
                              chunk_ack_expected_accepted_bytes=None,
                              chunk_ack_actual_accepted_bytes=None,
                              chunk_ack_error_code=None, chunk_ack_response_kind=None,
                              chunk_ack_status_stream_error=None,
                              chunk_ack_status_received_bytes=None,
                              chunk_ack_status_played_bytes=None,
                              chunk_ack_status_received_chunks=None,
                              chunk_ack_status_queue_depth=None,
                              chunk_ack_status_pending_bytes=None,
                              chunk_ack_status_underrun_count=None,
                              chunk_ack_status_busy=None, chunk_ack_status_phase=None,
                              chunk_ack_acked_chunks=0,
                             # R2-3: stream receive diagnostics belong to one
                             # stream/turn; a new capture or a new playback
                             # must not inherit the previous failure's numbers.
                             chunk_rx_seq=None, chunk_rx_expected_bytes=None,
                             chunk_rx_received_bytes=None, chunk_rx_timeouts=None,
                             chunk_rx_stage=None, chunk_rx_err=None,
                             played_audio_bytes=0)

    def _playback_metrics(self, generation: int) -> dict[str, Any]:
        with self._lock:
            if generation != self._generation:
                return {}
            metrics = self._state.get("metrics") or {}
            keys = ("asr_ms", "asr_input_streaming", "asr_upload_bytes",
                    "asr_first_partial_ms", "asr_stream_ms", "reply_wait_ms", "first_audio_from_asr_ms",
                    "sent_audio_bytes", "sent_wire_audio_bytes", "audio_encoding", "sent_audio_chunks", "first_audio_ms", "device_first_play_ms",
                    "speech_segments_total", "speech_segments_completed",
                    "tts_finished_ms", "max_chunk_roundtrip_ms", "chunk_roundtrip_total_ms",
                    "backpressure_retries", "chunk_ack_reconciled_count", "device_underrun_count", "device_queue_depth",
                    "device_pending_bytes", "device_buffered_bytes",
                    "source_gap_ms", "slow_chunk_requests", "device_stream_chunk_bytes", "first_tts_pcm_bytes", "tts_pcm_bytes_produced",
                    "stream_start_retries", "stream_start_wait_ms",
                    "stream_start_last_http_status", "stream_start_error",
                     "chunk_ack_failure", "chunk_ack_http_status",
                     "chunk_ack_seq", "chunk_ack_expected_next_seq",
                     "chunk_ack_actual_next_seq",
                     "chunk_ack_expected_accepted_bytes",
                     "chunk_ack_actual_accepted_bytes", "chunk_ack_error_code",
                     "chunk_ack_response_kind", "chunk_ack_status_stream_error",
                     "chunk_ack_status_received_bytes", "chunk_ack_status_played_bytes",
                     "chunk_ack_status_received_chunks",
                     "chunk_ack_status_queue_depth", "chunk_ack_status_pending_bytes",
                     "chunk_ack_status_underrun_count",
                     "chunk_ack_status_busy", "chunk_ack_status_phase",
                     "chunk_ack_acked_chunks", "chunk_rx_seq",
                     "chunk_rx_expected_bytes", "chunk_rx_received_bytes",
                     "chunk_rx_timeouts", "chunk_rx_stage", "chunk_rx_err",
                     "capture_failure", "capture_failure_bytes",
                     "capture_failure_chunks",
                    "playback_started_before_tts_eof", "played_audio_bytes")
            return {key: metrics.get(key) for key in keys}

    def _available(self, mode: str) -> tuple[bool, str]:
        if self._closed.is_set() or self._closing.is_set():
            return False, "voice service is stopping"
        if self._exclusive:
            return False, "voice is paused for device control or maintenance"
        state = self.link.status()
        if not self._capability(state):
            return False, "device voice capability is unavailable"
        if state.get("manual", {}).get("enabled") or state.get("maintenance", {}).get("active"):
            return False, "device control or maintenance is active"
        if mode in ("conversation", "speak") and self.runtime is None and mode == "conversation":
            return False, "conversation runtime is unavailable"
        if mode in ("conversation", "asr") and self.asr is None:
            return False, "ASR is not configured"
        if mode in ("conversation", "speak") and self.tts is None:
            return False, "TTS is not configured"
        return True, ""

    def bind_continuous_actions(self, controller):
        self._continuous_action_controller = controller

    def _run_continuous_camera_window(self, cancel, generation, session_epoch):
        """Yield only BETWEEN fully validated captures; keep this wake epoch."""
        controller = getattr(self, '_continuous_action_controller', None)
        held=False
        try:
            while (controller is not None and not cancel.is_set() and
                   controller.status().get('active') is True):
                if not held:
                    if not self._session.hold_idle(session_epoch,True):break
                    held=True
                if not self._session.is_current(session_epoch):break
                self._set(generation, 'observing')
                cancel.wait(.05)
        finally:
            if held:self._session.hold_idle(session_epoch,False)

    def listen(self, mode: Any, duration_ms: Any) -> tuple[int, dict]:
        if mode not in ("conversation", "asr"):
            return 400, {"ok": False, "error": "mode must be conversation or asr"}
        if isinstance(duration_ms, bool) or not isinstance(duration_ms, int) or not 1000 <= duration_ms <= MAX_CAPTURE_MS:
            return 400, {"ok": False, "error": "duration_ms must be 1000..8000"}
        ok, error = self._available(mode)
        if not ok:
            return 409, {"ok": False, "error": error}
        if mode == "conversation":
            identity = self._live_identity()
            if identity is None:
                return 409, {"ok": False, "error": "device connection identity is unavailable"}
            return self._enqueue({"kind": "session", "mode": mode,
                                  "duration_ms": duration_ms,
                                  "link_identity": identity})
        return self._enqueue({"kind": "listen", "mode": mode, "duration_ms": duration_ms})

    def speak(self, text: Any) -> tuple[int, dict]:
        if not isinstance(text, str) or not text.strip() or len(text) > MAX_TEXT_CHARS:
            return 400, {"ok": False, "error": f"text must contain 1..{MAX_TEXT_CHARS} characters"}
        ok, error = self._available("speak")
        if not ok:
            return 409, {"ok": False, "error": error}
        return self._enqueue({"kind": "speak", "text": text.strip()})

    def _enqueue(self, task: dict) -> tuple[int, dict]:
        coordinator = self._idle_coordinator
        admission = None
        with self._lock:
            if self._state.get("busy") or self._exclusive or not self._task_done.is_set():
                return 409, {"ok": False, "error": "voice is busy"}
            if coordinator is not None:
                admission = coordinator.activity_start("voice_task")
            session_epoch = None
            identity = task.get("link_identity")
            if task.get("kind") == "session":
                # No anonymous sessions: without a real (token, generation) the
                # device link cannot be trusted to keep this session's I/O.
                if not self._valid_identity(identity):
                    return 409, {"ok": False, "error": "voice session identity is unavailable"}
                if identity[1] < self._admitted_generation:
                    return 409, {"ok": False, "error": "stale connection generation"}
                session_epoch = self._session.activate()
                self._session_epoch = session_epoch
                self._session_link = identity
                self._admitted_generation = identity[1]
                task["session_epoch"] = session_epoch
            self._generation += 1
            generation = self._generation
            job_id = uuid.uuid4().hex
            cancel = threading.Event()
            self._cancel = cancel
            task.update(generation=generation, job_id=job_id, cancel=cancel)
            self._state.update(phase="recording" if task["kind"] in ("listen", "session") else "synthesizing",
                               busy=True, transcript="", reply="", error=None, job_id=job_id,
                               streaming=True, metrics=_empty_metrics())
            self._task_done.clear()
            try:
                self._jobs.put_nowait(task)
            except queue.Full:
                self._cancel = None
                self._task_done.set()
                self._state.update(phase="idle", busy=False, job_id=None)
                if session_epoch is not None:
                    if self._session_invalidate_if_current(session_epoch, "enqueue_rejected"):
                        self._session_epoch = None
                        self._session_link = None
                if coordinator is not None:
                    coordinator.activity_end(admission, "voice_enqueue_rejected")
                return 409, {"ok": False, "error": "voice worker is busy"}
        if coordinator is not None:
            coordinator.activity_end(admission, "voice_task_started")
        return 202, {"ok": True, "job_id": job_id}

    def speech_onset_active(self) -> bool:
        """True while the current auto-capture has detected real speech.

        This is the pre-ASR onset signal: background description must give way
        as soon as it fires, not only once a user turn is active.
        """
        return self._onset_event.is_set()

    def user_turn_active(self) -> bool:
        """True while a user voice turn holds the output channels."""
        with self._lock:
            return self._active_turn is not None

    def current_session_epoch(self) -> int | None:
        """The epoch of the live session task, or ``None`` when there is none."""
        with self._lock:
            return self._session_epoch

    def bind_agent_session(self, agent_token: Any, *, session_epoch: Any,
                           connection_generation: Any) -> bool:
        """Bind the PC agent-session UUID to the live voice session.

        Face/enrollment workers only ever receive this non-secret UUID; the ESP
        WS auth token is never handed out. The binding is valid only while the
        same voice session epoch/connection is current.
        """
        if not isinstance(agent_token, str) or not agent_token:
            return False
        if (not isinstance(session_epoch, int) or isinstance(session_epoch, bool)
                or not isinstance(connection_generation, int)
                or isinstance(connection_generation, bool)):
            return False
        with self._lock:
            if self._session_epoch is None or session_epoch != self._session_epoch:
                return False
            link = self._session_link
            if link is not None and link[1] != connection_generation:
                return False
            self._agent_sessions[agent_token] = (session_epoch,
                                                 connection_generation, link)
            while len(self._agent_sessions) > 16:
                self._agent_sessions.pop(next(iter(self._agent_sessions)))
            return True

    def _agent_session_link(self, agent_token: str,
                            connection_generation: int) -> tuple[int, tuple[str, int] | None] | None:
        """(voice epoch, ESP link) for a bound PC UUID, or None when invalid."""
        with self._lock:
            mapped = self._agent_sessions.get(agent_token)
            if mapped is None:
                return None
            epoch, generation, link = mapped
            if epoch != self._session_epoch or generation != connection_generation:
                return None
            if link is not None and self._session_link != link:
                return None
            return epoch, link

    def session_epoch_for(self, session_token: Any,
                          connection_generation: Any) -> int | None:
        """Epoch **of the given identity**, never "whatever is current now".

        Accepts the bound PC agent UUID (production path) or the internal ESP
        link identity (legacy in-process callers). Once the session moved on the
        lookup returns ``None`` so an old owner cannot queue work into it.
        """
        if not self._valid_identity((session_token, connection_generation)):
            return None
        mapped = self._agent_session_link(session_token, connection_generation)
        if mapped is not None:
            return mapped[0]
        with self._lock:
            if self._session_epoch is None:
                return None
            if self._session_link != (session_token, connection_generation):
                return None
            return self._session_epoch

    def _ensure_proactive_state(self) -> None:
        """Lazy defaults so partial test doubles (``__new__``) stay compatible."""
        if not hasattr(self, "_proactive"):
            self._proactive = None
        if not hasattr(self, "_proactive_counts"):
            self._proactive_counts = {"queued": 0, "played": 0, "dropped": 0}
        if not hasattr(self,'_proactive_history'):
            self._proactive_history=deque(maxlen=20)

    def acquire_enrollment_capture_hold(self, session_token: str, connection_generation: int,
                                        *, timeout: float = 8.0) -> tuple[bool, str]:
        """Wait for the serial worker to finish capture and yield its microphone.

        No stream is cut short. The worker acknowledges only after full capture
        EOS/status validation. The bounded hold retains the same session and
        serial speaker; it never permits a motor action during capture.
        """
        epoch = self.session_epoch_for(session_token, connection_generation)
        if epoch is None:
            return False, "stale_session"
        with self._lock:
            if self._active_turn is not None or self._onset_event.is_set():
                return False, "user_turn_active"
            if getattr(self, "_enrollment_capture_hold", None) is not None:
                return False, "capture_hold_busy"
            entry = {"id": uuid.uuid4().hex, "epoch": epoch, "generation": connection_generation,
                "token": session_token, "ready": False, "event": threading.Event(),
                "deadline": time.monotonic() + 150.0}
            self._enrollment_capture_hold = entry
        entry["event"].wait(max(0.0, min(8.0, timeout)))
        with self._lock:
            ready = (self._enrollment_capture_hold is entry and entry["ready"] and
                self._session_epoch == epoch and self._session.is_current(epoch))
        if not ready:
            self.release_enrollment_capture_hold(entry["id"])
            return False, "capture_pause_failed"
        return True, entry["id"]

    def release_enrollment_capture_hold(self, hold_id: str) -> bool:
        with self._lock:
            entry = getattr(self, "_enrollment_capture_hold", None)
            if entry is None or entry["id"] != hold_id:
                return False
            self._enrollment_capture_hold = None
            entry["event"].set()
        return True

    def _capture_hold_for(self, session_epoch: int, link_generation: int) -> dict | None:
        with self._lock:
            entry = getattr(self, "_enrollment_capture_hold", None)
            if entry is None or entry["epoch"] != session_epoch or entry["generation"] != link_generation:
                return None
            if (time.monotonic() >= entry["deadline"] or self._session_epoch != session_epoch or
                    not self._session.is_current(session_epoch) or
                    self.session_epoch_for(entry["token"], link_generation) != session_epoch):
                self.release_enrollment_capture_hold(entry["id"])
                return None
            return entry

    def _run_enrollment_capture_hold(self, cancel: threading.Event, generation: int,
                                     link_generation: int, session_epoch: int) -> None:
        while not cancel.is_set():
            entry = self._capture_hold_for(session_epoch, link_generation)
            if entry is None:
                return
            with self._lock:
                if self._enrollment_capture_hold is not entry:
                    continue
                yieldable = not self._device_maybe_busy and self._active_turn is None
                if yieldable:
                    entry["ready"] = True
                    entry["event"].set()
            if not yieldable:
                cancel.wait(.03)
                continue
            self._set(generation, "enrolling")
            self._maybe_play_enrollment_prompt(cancel, generation, link_generation, session_epoch)
            cancel.wait(.03)

    def proactive_status(self) -> dict:
        self._ensure_proactive_state()
        with self._lock:
            pending = self._proactive is not None
            counts = dict(self._proactive_counts)
        return {"pending": pending, **counts}

    def _ensure_notification_state(self):
        if not hasattr(self, '_notification'):
            self._notification = None
            self._notification_results = {}

    def request_notification_turn(self, event, *, activity_id):
        from external_events import normalize_event
        try:
            event = normalize_event(event)
        except (ValueError, TypeError):
            return False, 'invalid_event'
        with self._lock:
            self._ensure_notification_state()
            if (getattr(self, '_exclusive', False) or getattr(self, '_enrollment_capture_hold', None)
                    or getattr(self, '_prompt_job', None)):
                return False, 'foreground_capture_owner'
            if self._notification is not None or self._active_turn is not None:
                return False, 'user_turn_or_event_pending'
            if self.runtime is None or not self.link.status().get('device', {}).get('connected'):
                return False, 'unavailable'
            active = self._session.status().get('active')
            if not active and self._state.get('busy'):
                return False, 'busy'
            if not active:
                code, result = self._begin_conversation_session()
                if code != 202:
                    return False, result.get('error', 'wake_failed')
            entry = {'event':event, 'activity_id':activity_id, 'session_epoch':self._session_epoch}
            self._notification = entry
            self._notification_results[activity_id] = None
            while len(self._notification_results)>32:
                self._notification_results.pop(next(iter(self._notification_results)))
            return True, 'queued'

    def notification_result(self, activity_id):
        with self._lock:
            self._ensure_notification_state()
            return self._notification_results.get(activity_id)

    def _drop_notification(self, session_epoch=None):
        with self._lock:
            self._ensure_notification_state()
            if self._notification is not None and (session_epoch is None or self._notification['session_epoch']==session_epoch):
                self._notification_results[self._notification['activity_id']] = 'failed'
                self._notification = None

    def _maybe_run_notification(self, task, link_generation):
        from external_events import ExternalEventContext, TRIGGER
        with self._lock:
            self._ensure_notification_state()
            entry = self._notification
            if entry is None:
                return False
            self._notification = None
        activity_id = entry['activity_id']
        if (entry['session_epoch'] != task['session_epoch'] or task['cancel'].is_set()
                or not self._session.is_current(task['session_epoch'])):
            self._notification_results[activity_id] = 'failed'
            return False
        pipeline = self.runtime.pipeline
        context = getattr(pipeline, '_external_event_context', None)
        if context is None:
            context = pipeline._external_event_context = ExternalEventContext()
        context.add(entry['event'])
        self._reset_turn_metrics(task['generation'])
        task['history_capture_id'] = activity_id
        try:
            self._conversation_turn(TRIGGER, task, link_generation, source='event')
            self._notification_results[activity_id] = 'played'
            self._record_proactive_status({'text':self._state.get('reply',''),
                'session_epoch':task['session_epoch'],'activity_id':activity_id}, 'played',
                self._playback_metrics(task['generation']))
        except Exception:
            self._notification_results[activity_id] = 'failed'
            raise
        return True

    def _record_proactive_status(self, entry, status, metrics=None):
        self._ensure_proactive_state()
        with self._lock:
            epoch=entry.get('session_epoch')
            if epoch is not None and epoch==getattr(self,'_session_epoch',None):
                ident=entry.setdefault('_context_id',uuid.uuid4().hex)
                row=next((r for r in self._proactive_history if r['id']==ident),None)
                if row is None:
                    row={'id':ident,'epoch':epoch,'text':str(entry.get('text') or '')[:1000]}
                    self._proactive_history.append(row)
                row['status']=status
        recorder=getattr(getattr(self,'runtime',None),'record_console_activity',None)
        try:
            if callable(recorder):
                ident=recorder(status=status,text=entry.get('text',''),activity_id=entry.get('activity_id'),
                    session_epoch=entry.get('session_epoch'),metrics=metrics)
                if ident:entry['activity_id']=ident
        except Exception:pass

    def proactive_context(self):
        self._ensure_proactive_state()
        with self._lock:
            if getattr(self,'_session_epoch',None) is None:return ''
            rows=[dict(r) for r in self._proactive_history if r['epoch']==self._session_epoch]
        return '\n'.join(('已完整播放：' if r.get('status')=='played' else '已提交但未确认用户听到（'+str(r.get('status'))+'）：')+r['text'] for r in rows)[-6000:]

    def request_proactive_speech(self, text: Any, *, session_epoch: int | None, activity_id: str | None = None) -> tuple[bool, str]:
        """Queue one proactive line for the live session's serial owner.

        The line is *only* ever played by the session worker via the same
        ``_stream_play`` path as turn replies, so playback ownership is never
        violated and nothing plays twice. A user turn that is already in
        progress wins: the request is refused instead of queued behind speech.
        """
        if not isinstance(text, str) or not text.strip() or len(text) > MAX_TEXT_CHARS:
            return False, "invalid_text"
        self._ensure_proactive_state()
        with self._lock:
            if self._session_epoch is None or session_epoch != self._session_epoch:
                return False, "stale_session"
            if self._active_turn is not None:
                return False, "user_turn_active"
            if self._proactive is not None:
                return False, "proactive_pending"
            self._proactive = {"text": text.strip(), "session_epoch": session_epoch, "activity_id": activity_id}
            self._record_proactive_status(self._proactive,'queued')
            self._proactive_counts["queued"] += 1
        return True, "queued"

    def _pop_proactive(self, session_epoch: int, cancel: threading.Event) -> str | None:
        self._ensure_proactive_state()
        with self._lock:
            entry = self._proactive
            self._proactive = None
            self._active_proactive_entry = entry
            if entry is None:
                return None
            if (entry.get("session_epoch") != session_epoch
                    or cancel.is_set()
                    or self._session_epoch != session_epoch):
                self._proactive_counts["dropped"] += 1
                self._record_proactive_status(entry,'dropped')
                return None
            return entry.get("text")

    def _drop_proactive(self, reason: str) -> None:
        self._ensure_proactive_state()
        with self._lock:
            if self._proactive is None:
                return
            self._record_proactive_status(self._proactive,'dropped')
            self._proactive = None
            self._proactive_counts["dropped"] += 1
            _ = reason

    def _maybe_play_proactive(self, cancel: threading.Event, generation: int,
                              link_generation: int, session_epoch: int) -> None:
        self._ensure_proactive_state()
        text = self._pop_proactive(session_epoch, cancel)
        if not text:
            return
        entry=getattr(self,'_active_proactive_entry',None) or {'text':text,'session_epoch':session_epoch}
        if cancel.is_set() or not self._session.is_current(session_epoch):
            with self._lock:
                self._proactive_counts["dropped"] += 1
            self._record_proactive_status(entry,'dropped')
            return
        try:
            self._record_proactive_status(entry,'playing')
            self._stream_play(text, cancel, generation, link_generation)
        except Exception:
            with self._lock:
                self._proactive_counts["dropped"] += 1
            self._record_proactive_status(entry,'failed')
            return
        with self._lock:
            self._proactive_counts["played"] += 1
        try:playback=self._playback_metrics(generation)
        except Exception:playback={}
        self._record_proactive_status(entry,'played',playback)

    # ------------------------------------------------------------------
    # Guided-enrollment prompt slot (queue -> playing -> device ACK done)
    # ------------------------------------------------------------------

    def _ensure_prompt_state(self) -> None:
        if not hasattr(self, "_prompt_job"):
            self._prompt_job = None
        if not hasattr(self, "_prompt_history"):
            self._prompt_history = {}
        if not hasattr(self, "_prompt_counts"):
            self._prompt_counts = {"queued": 0, "playing": 0, "played": 0,
                                   "failed": 0, "cancelled": 0, "dropped": 0}

    def _record_prompt_locked(self, job: dict, state: str) -> dict[str, Any]:
        entry = {"job_id": job.get("job_id"), "state": state,
                 "session_token": job.get("session_token"),
                 "connection_generation": job.get("connection_generation"),
                 "session_epoch": job.get("session_epoch")}
        history = self._prompt_history
        history[str(job.get("job_id"))] = entry
        while len(history) > 32:
            history.pop(next(iter(history)))
        return entry

    def submit_enrollment_prompt(self, text: Any, *, session_token: str,
                                 connection_generation: int,
                                 session_epoch: int,
                                 after_turn_id: str | None = None) -> tuple[bool, str]:
        """Queue one guided-enrollment line for the live session's serial owner.

        Returns ``(True, job_id)`` only when the job was really admitted for
        *this* session token/generation/epoch; a stale caller gets
        ``(False, reason)`` and nothing is queued.
        """
        if not isinstance(text, str) or not text.strip() or len(text) > MAX_TEXT_CHARS:
            return False, "invalid_text"
        if not self._valid_identity((session_token, connection_generation)):
            return False, "invalid_identity"
        if not isinstance(session_epoch, int) or isinstance(session_epoch, bool):
            return False, "invalid_epoch"
        self._ensure_prompt_state()
        mapped = self._agent_session_link(session_token, connection_generation)
        if mapped is not None:
            if mapped[0] != session_epoch:
                return False, "stale_session"
            _, esp_link = mapped
        else:
            esp_link = (session_token, connection_generation)
        with self._lock:
            bound = self._session_link
            if (self._session_epoch is None or session_epoch != self._session_epoch
                    or bound is None or bound != esp_link):
                return False, "stale_session"
            handoff_turn = (isinstance(after_turn_id, str) and bool(after_turn_id) and
                            ((self._active_turn == after_turn_id) or
                             (self._active_turn is None and
                              self._last_completed_turn_id == after_turn_id)))
            if self._active_turn is not None and not handoff_turn:
                return False, "user_turn_active"
            if after_turn_id is not None and not handoff_turn:
                return False, "stale_turn"
            if self._prompt_job is not None:
                return False, "prompt_pending"
            job_id = uuid.uuid4().hex
            self._prompt_job = {
                "job_id": job_id, "text": text.strip(),
                "session_token": session_token,
                "connection_generation": connection_generation,
                "session_epoch": session_epoch, "esp_link": esp_link,
                "after_turn_id": after_turn_id,
                "state": "queued",
                "cancel": threading.Event(), "cancel_requested": False,
            }
            self._prompt_counts["queued"] += 1
            self._record_prompt_locked(self._prompt_job, "queued")
        return True, job_id

    def enrollment_prompt_status(self, job_id: Any) -> dict[str, Any]:
        """State of one prompt job: queued|playing|done|failed|cancelled|dropped."""
        self._ensure_prompt_state()
        if not isinstance(job_id, str) or not job_id:
            return {"job_id": job_id, "state": "unknown"}
        with self._lock:
            job = self._prompt_job
            if job is not None and job.get("job_id") == job_id:
                return {"job_id": job_id, "state": job.get("state")}
            entry = self._prompt_history.get(job_id)
        if entry is None:
            return {"job_id": job_id, "state": "unknown"}
        return dict(entry)

    def cancel_enrollment_prompt(self, job_id: Any, reason: str = "cancelled") -> bool:
        """Cancel only this job; a different/newer prompt owner is untouched."""
        self._ensure_prompt_state()
        if not isinstance(job_id, str) or not job_id:
            return False
        with self._lock:
            job = self._prompt_job
            if job is None or job.get("job_id") != job_id:
                return False
            if job.get("state") == "queued":
                # Not started: nothing was ever sent to the device.
                self._prompt_job = None
                self._prompt_counts["cancelled"] += 1
                self._record_prompt_locked(job, "cancelled")
                return True
            job["cancel_requested"] = True
            job["state"] = "cancelled"
            job["cancel"].set()
            self._prompt_counts["cancelled"] += 1
            self._record_prompt_locked(job, "cancelled")
            return True

    def _claim_enrollment_prompt_locked(self, session_epoch: int,
                                        cancel: threading.Event) -> dict | None:
        job = self._prompt_job
        if job is None:
            return None
        job_id = job.get("job_id")
        if (job.get("session_epoch") != session_epoch
                or self._session_epoch != session_epoch
                or self._session_link != job.get("esp_link")
                or cancel.is_set() or job.get("cancel").is_set()):
            self._prompt_job = None
            state = "cancelled" if job.get("cancel_requested") else "dropped"
            if state == "dropped":
                self._prompt_counts["dropped"] += 1
            self._record_prompt_locked(job, state)
            _ = job_id
            return None
        job["state"] = "playing"
        self._prompt_counts["playing"] += 1
        self._record_prompt_locked(job, "playing")
        return job

    def _maybe_play_enrollment_prompt(self, cancel: threading.Event, generation: int,
                                      link_generation: int, session_epoch: int) -> None:
        """Serial prompt playback through the real device ACK path.

        ``done`` is recorded only after ``_stream_play`` returns normally, which
        happens only when the device reported ``busy=false`` with
        ``played_bytes == received_bytes``. A queued-but-cancelled job never
        reaches the device at all.
        """
        self._ensure_prompt_state()
        with self._lock:
            job = self._claim_enrollment_prompt_locked(session_epoch, cancel)
        if job is None:
            return
        job_cancel = job["cancel"]
        state = "failed"
        try:
            if (cancel.is_set() or job_cancel.is_set()
                    or not self._session.is_current(session_epoch)):
                state = "cancelled" if job_cancel.is_set() else "dropped"
                return
            with self._lock:
                self._guided_prompt_diagnostics = {"stage": "playback", "state": "playing"}
            self._stream_play(job["text"], job_cancel, generation, link_generation)
            state = "done" if not job_cancel.is_set() else "cancelled"
        except Exception as exc:
            frames = traceback.extract_tb(exc.__traceback__)
            with self._lock:
                self._guided_prompt_diagnostics = {"stage": "playback", "state": "failed",
                    "error_class": type(exc).__name__,
                    "function": frames[-1].name if frames else None,
                    "line": frames[-1].lineno if frames else None}
            state = "cancelled" if job_cancel.is_set() else "failed"
        finally:
            with self._lock:
                if self._prompt_job is job:
                    self._prompt_job = None
                counter = {"done": "played", "failed": "failed",
                           "cancelled": "cancelled"}.get(state, "dropped")
                self._prompt_counts[counter] += 1
                self._record_prompt_locked(job, state)

    def _drop_enrollment_prompt(self, reason: str) -> None:
        self._ensure_prompt_state()
        with self._lock:
            job = self._prompt_job
            if job is None:
                return
            if reason == "user_speech" and job.get("after_turn_id") is not None:
                # Confirm/failure feedback is already owned by a completed
                # turn. Keep it queued through a follow-up capture; the voice
                # worker will play it at the next serial boundary.
                return
            self._prompt_job = None
            self._prompt_counts["dropped"] += 1
            self._record_prompt_locked(job, "dropped")
            _ = reason

    def end_session_from_model(self, session_epoch: int, turn_id: str | None = None) -> bool:
        """Honour a model end-suggestion only for its own live session/turn.

        A suggestion that arrives after the user or the button already ended the
        session (or after a newer session started) is dropped: the token fences
        prevent it from killing anything it does not own.
        """
        return bool(self._cancel_conversation(
            "model_end_suggested", busy=None,
            expected_session_epoch=session_epoch,
            expected_turn_id=turn_id))

    def bind_idle_gap_handler(self, handler: Any, *, budget_sec: float = 1.0) -> None:
        """Attach the idle-gap callback (camera sample / observation).

        Runs on the voice worker inside the natural gap between two auto-captures
        (no speech detected); it must respect ``budget_sec`` and return promptly,
        and it must not play audio.
        """
        self._idle_gap_handler = handler if callable(handler) else None
        try:
            budget = float(budget_sec)
        except (TypeError, ValueError):
            budget = 1.0
        self._idle_gap_budget_sec = max(0.2, min(2.0, budget))

    def _idle_gap_window_open(self, generation: Any, session_epoch: int,
                              cancel: threading.Event) -> str | None:
        """Open one bounded, fenced gap window for frame sampling (R19-C).

        The silent capture has already finished and released the capture flag,
        the owning session is still current and nothing is playing, so the
        camera may sample one frame here. The window is named by a token: a
        late close from an older generation/epoch can never restore the phase
        of a newer one, and real capture/playback never runs inside it.
        """
        if cancel.is_set() or generation != self._generation:
            return None
        if not self._session.is_current(session_epoch):
            return None
        status = self._session.status()
        if not isinstance(status, dict) or status.get("capture_active"):
            return None
        with self._lock:
            if generation != self._generation:
                return None
            closed = getattr(self, "_closed", None)
            if closed is not None and closed.is_set():
                return None
            if self._device_maybe_busy:
                return None
            if self._state.get("phase") in ("recognizing", "thinking",
                                            "synthesizing", "playing"):
                return None
            token = uuid.uuid4().hex
            self._idle_gap_token = token
            # Publishing the phase inside the same critical section as the
            # token keeps the window and the phase atomic.
            self._state.update(phase="listening", busy=False)
        return token

    def _idle_gap_window_close(self, token: str, generation: Any,
                               session_epoch: int) -> None:
        """Close the gap window; only the live generation may restore phase."""
        with self._lock:
            if getattr(self, "_idle_gap_token", None) != token:
                return
            self._idle_gap_token = None
        if generation != self._generation:
            return
        if not self._session.is_current(session_epoch):
            return
        with self._lock:
            if generation != self._generation:
                return
            if self._state.get("phase") == "listening":
                self._state.update(phase="recording", busy=True)

    def _run_idle_gap(self, cancel: threading.Event, session_epoch: int) -> None:
        handler = self._idle_gap_handler
        if handler is None or cancel.is_set():
            return
        if not self._session.is_current(session_epoch):
            return
        generation = getattr(self, "_generation", None)
        token = self._idle_gap_window_open(generation, session_epoch, cancel)
        if token is None:
            return
        self._idle_gap_calls += 1
        try:
            import inspect
            try:
                parameters = inspect.signature(handler).parameters
                accepts_any = any(p.kind is inspect.Parameter.VAR_KEYWORD
                                  for p in parameters.values())
                kwargs = {
                    "cancel_event": cancel,
                    "session_epoch": session_epoch,
                }
                kwargs = {key: value for key, value in kwargs.items()
                          if accepts_any or key in parameters}
            except (TypeError, ValueError):
                kwargs = {}
            handler(self._idle_gap_budget_sec, **kwargs)
        except Exception:
            pass
        finally:
            # The window is always closed here, including handler exceptions
            # and an early budget exit, so the phase never sticks.
            self._idle_gap_window_close(token, generation, session_epoch)

    def bind_idle_coordinator(self, coordinator: Any) -> None:
        self._idle_coordinator = coordinator

    def on_runtime_event(self, event: dict) -> None:
        if not isinstance(event, dict):
            return
        kind = event.get("type")
        event_turn = event.get("turn_id")
        if kind == "reply.speech_ready":
            self._accept_trial_speech_ready(event)
            return
        if kind == "reply.done" and isinstance(event_turn, str):
            with self._lock:
                trial_state = getattr(self, "_trial_speech_states", {}).get(event_turn)
                if trial_state is not None and trial_state.get("early"):
                    trial_state["turn_ok"] = True
                    trial_state["terminal"].set()
                    # This is the per-turn serial boundary: the pipeline has
                    # observed the completed playback receipt and published
                    # reply.done. The continuous voice task may keep running,
                    # but no longer owns this user turn's output slot.
                    return  # This turn already played the early reply once.
        if kind in ("turn.error", "turn.cancelled") and isinstance(event_turn, str):
            with self._lock:
                trial_state = getattr(self, "_trial_speech_states", {}).get(event_turn)
                if trial_state is not None:
                    trial_state.update(owner_ok=False, speech_ok=False, turn_ok=False)
                    trial_state["owner_ready"].set()
                    trial_state["speech_done"].set()
                    trial_state["terminal"].set()
        if kind in ("turn.error", "turn.cancelled"):
            if isinstance(event_turn, str) and event_turn:
                item = (event_turn[:80], "", "speech", kind)
                try:
                    self._events.put_nowait(item)
                except queue.Full:
                    try:
                        self._events.get_nowait()
                        self._events.put_nowait(item)
                    except queue.Empty:
                        pass
        if kind in ("stop", "turn.cancelled"):
            with self._lock:
                if not self._state.get("busy") or (event_turn and event_turn != self._active_turn):
                    return
                self._session.invalidate("runtime_stop")
                self._session_epoch = None
                self._session_link = None
                if self._cancel is not None:
                    self._cancel.set()
                self._generation += 1
                generation = self._generation
                self._state.update(phase="cancelled", busy=True, error=None)
            try: self._control_requests.put_nowait({"turn_id": None, "generation": generation})
            except queue.Full: pass
            return
        if kind != "reply.done":
            return
        turn_id = event_turn
        data = event.get("data")
        result = data.get("result") if isinstance(data, dict) else None
        reply = result.get("reply_text") if isinstance(result, dict) else None
        speech_mode = result.get("speech_mode", "speech") if isinstance(result, dict) else "speech"
        if not isinstance(turn_id, str) or not isinstance(reply, str):
            return
        item = (turn_id[:80], reply[:4000], speech_mode if speech_mode == "singing" else "speech")
        try:
            self._events.put_nowait(item)
        except queue.Full:
            try:
                self._events.get_nowait()
                self._events.put_nowait(item)
            except queue.Empty:
                pass

    def _accept_trial_speech_ready(self, event: dict) -> None:
        turn_id = event.get("turn_id")
        data = event.get("data")
        reply = data.get("reply_text") if isinstance(data, dict) else None
        speech_mode = data.get("speech_mode", "speech") if isinstance(data, dict) else "speech"
        if not isinstance(turn_id, str) or not turn_id or not isinstance(reply, str) or not reply.strip():
            return
        with self._lock:
            if (self._active_turn != turn_id or self._cancel is None or self._cancel.is_set() or
                    not self._state.get("busy")):
                return
            if turn_id in getattr(self, "_trial_speech_states", {}):
                return
            state = {"owner_ready": threading.Event(), "speech_done": threading.Event(),
                     "terminal": threading.Event(), "owner_ok": False, "speech_ok": False,
                     "turn_ok": False, "early": False, "owner_id": f"trial-speech:{turn_id}",
                     "link_generation": None}
            if not hasattr(self, "_trial_speech_states"):
                self._trial_speech_states = {}
            self._trial_speech_states[turn_id] = state
            while len(self._trial_speech_states) > 64:
                old_id = next(iter(self._trial_speech_states))
                if old_id == turn_id:
                    break
                self._trial_speech_states.pop(old_id, None)
            generation = self._generation
            expected_link_generation = self._active_link_generation
        owner_acquired = False
        try:
            connection = self._connection()
            link_generation = connection["connection_generation"]
            begin_owner = getattr(self.link, "begin_action_voice_playback", None)
            owner_ok = bool(link_generation == expected_link_generation and callable(begin_owner) and
                            begin_owner(turn_id, state["owner_id"], link_generation))
            owner_acquired = owner_ok
            if owner_ok:
                owner_ok = self._extend_long_speech_owner(
                    turn_id, state["owner_id"], link_generation, reply, speech_mode)
        except Exception:
            owner_ok = False
            if not owner_acquired:
                link_generation = None
        with self._lock:
            stale = (self._trial_speech_states.get(turn_id) is not state or
                     self._active_turn != turn_id or self._generation != generation or
                     self._cancel is None or self._cancel.is_set())
            if not stale:
                state["owner_ok"] = owner_ok
                state["link_generation"] = link_generation
        if stale or not owner_ok:
            with self._lock:
                state.update(early=False, owner_ok=False)
                state["owner_ready"].set()
            if owner_acquired and link_generation is not None:
                end_owner = getattr(self.link, "end_action_voice_playback", None)
                if callable(end_owner):
                    try: end_owner(turn_id, state["owner_id"], link_generation, False)
                    except Exception: pass
            return
        item = (turn_id[:80], reply[:4000], speech_mode if speech_mode == "singing" else "speech",
                "reply.speech_ready")
        state["early"] = True
        try:
            self._events.put_nowait(item)
        except queue.Full:
            with self._lock:
                state.update(early=False, owner_ok=False, speech_ok=False)
                state["owner_ready"].set()
                state["speech_done"].set()
            end_owner = getattr(self.link, "end_action_voice_playback", None)
            if callable(end_owner) and link_generation is not None:
                try: end_owner(turn_id, state["owner_id"], link_generation, False)
                except Exception: pass
            # The owner has already been reserved, but there is no bounded
            # event slot to deliver audio. Cancel the turn explicitly so the
            # pipeline cannot wait for a speech-complete signal or authorize a
            # late action after this failed early-delivery attempt.
            runtime = getattr(self, "runtime", None)
            cancel_turn = getattr(runtime, "cancel", None)
            if callable(cancel_turn):
                try: cancel_turn(turn_id)
                except Exception: pass
        else:
            with self._lock:
                state["owner_ready"].set()

    def wait_for_trial_speech(self, turn_id: str, stage: str,
                              cancel: threading.Event, timeout_sec: float) -> bool:
        with self._lock:
            state = getattr(self, "_trial_speech_states", {}).get(turn_id)
        if state is None:
            return False
        event_key, result_key = {
            "owner": ("owner_ready", "owner_ok"),
            "complete": ("speech_done", "speech_ok"),
            "terminal": ("terminal", "turn_ok"),
        }.get(stage, (None, None))
        if event_key is None:
            return False
        event = state[event_key]
        limit = MAX_SPEECH_TURN_SECONDS if stage == "complete" else 120.0
        deadline = time.monotonic() + max(0.0, min(float(timeout_sec), limit))
        while not event.is_set():
            if cancel.is_set():
                return False
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            event.wait(min(0.05, remaining))
        return bool(state[result_key]) and not cancel.is_set()

    def _finish_trial_speech(self, turn_id: str, playback_complete: bool) -> None:
        with self._lock:
            state = getattr(self, "_trial_speech_states", {}).get(turn_id)
            if state is not None:
                state["speech_ok"] = bool(playback_complete)
                state["speech_done"].set()

    def on_device_request(self, request_id: str, action: str, *, session_id: str | None = None,
                          connection_generation: int | None = None,
                          local_cancel_requested: bool | None = None) -> None:
        # Called by DeviceLink outside its state lock; queue operations are nonblocking.
        if action not in ("toggle", "wake") or not isinstance(request_id, str):
            return
        with self._lock:
            busy = bool(self._state.get("busy"))
            if (session_id is not None and connection_generation is not None):
                connection = self.link.ota_connection()
                if (not isinstance(connection, dict) or connection.get("token") != session_id or
                        connection.get("connection_generation") != connection_generation):
                    return
        link_identity = ((session_id, connection_generation)
                         if isinstance(session_id, str) and session_id
                         and isinstance(connection_generation, int)
                         and not isinstance(connection_generation, bool) else None)
        if local_cancel_requested is True:
            # The firmware already decided this is a cancel. It can only ever
            # cancel: it must never open a session, busy or idle.
            self._cancel_conversation("local_cancel_requested", busy=busy,
                                      identity=link_identity)
            return
        # local_cancel_requested False (explicit not-a-cancel) and None (legacy
        # firmware without the field) keep the original inference.
        if action == "wake":
            if busy:
                return
            self._begin_conversation_session(link_identity=link_identity)
        elif busy:
            self._cancel_conversation("io1_cancel", busy=True, identity=link_identity)
        else:
            if self.runtime is not None:
                self._begin_conversation_session(link_identity=link_identity)
            else:
                self.listen("asr", 3000)

    def _cancel_conversation(self, reason: str, *, busy: bool | None = None,
                             identity: tuple[str, int] | None = None,
                             expected_session_epoch: int | None = None,
                             expected_turn_id: str | None = None) -> bool:
        """Cancel an in-flight turn and/or close the session, idempotently.

        ``identity`` is the caller's expected connection. It must equal the
        session owner recorded at admission; otherwise the caller is talking
        about a dead link and nothing may be cancelled.
        """
        with self._lock:
            # Model suggestions must still own this exact session/turn at the
            # same lock boundary where invalidation occurs. Link identity alone
            # cannot distinguish two sessions on one connection.
            if (expected_session_epoch is not None
                    and self._session_epoch != expected_session_epoch):
                return False
            if (expected_turn_id is not None
                    and self._active_turn not in (None, expected_turn_id)):
                return False
            if identity is not None and self._session_link is not None \
                    and identity != self._session_link:
                return False
            if busy is None:
                busy = bool(self._state.get("busy"))
            session_active = bool(self._session.status().get("active"))
            if not busy and not session_active:
                return False
            if self._cancel is not None:
                self._cancel.set()
            self._session.invalidate(reason)
            self._session_epoch = None
            self._session_link = None
            turn_id = self._active_turn
            self._generation += 1
            generation = self._generation
            self._state.update(phase="cancelled", busy=True, error=None)
        try: self._control_requests.put_nowait({"turn_id": turn_id, "generation": generation})
        except queue.Full: pass
        return True

    def _begin_conversation_session(self, *, link_identity=None) -> tuple[int, dict]:
        self._onset_event.clear()
        ok, error = self._available("conversation")
        if not ok:
            return 409, {"ok": False, "error": error}
        identity = link_identity if self._valid_identity(link_identity) else self._live_identity()
        if identity is None:
            # Unknown connection: refuse instead of sending None through the fence.
            return 409, {"ok": False, "error": "device connection identity is unavailable"}
        return self._enqueue({"kind": "session", "mode": "conversation",
                              "duration_ms": 3000, "link_identity": identity})

    def on_link_disconnected(self, connection_generation: int | None = None,
                             session_id: str | None = None) -> None:
        """Tear down on link loss, but never let a dead link kill a newer one.

        The callback fires outside the link lock, so a reconnect can replace the
        connection between "check" and "teardown". The comparison and the teardown
        therefore happen inside one ownership fence (``self._lock``) against the
        identity recorded when the session was admitted, not against the live
        link: no second read, no window to lose.
        """
        with self._lock:
            bound = self._session_link
            if bound is not None:
                bound_token, bound_generation = bound
                if connection_generation is not None and connection_generation != bound_generation:
                    return
                if session_id is not None and session_id != bound_token:
                    return
                self._session.invalidate("ws_disconnected")
                self._session_epoch = None
                self._session_link = None
                self._drop_enrollment_prompt("ws_disconnected")
            if not self._state.get("busy"):
                return
            if self._cancel is not None:
                self._cancel.set()
            self._generation += 1
            self._state.update(phase="cancelled", busy=True, error=None)

    def _run_control(self) -> None:
        while not self._closed.is_set():
            try:
                request = self._control_requests.get(timeout=0.1)
            except queue.Empty:
                continue
            try:
                with self._lock:
                    if (not isinstance(request, dict) or
                            (request.get("generation") != self._generation and
                             self._state.get("phase") != "cancelled")):
                        continue
                turn_id = request.get("turn_id") if isinstance(request, dict) else None
                if turn_id and self.runtime is not None:
                    try: self.runtime.cancel(turn_id)
                    except Exception: pass
                confirmed = self._stop_device_confirmed(4.0)
                done = self._task_done.wait(4.0)
                with self._lock:
                    if self._state.get("phase") == "cancelled" and confirmed and done:
                        self._state["busy"] = False
            except Exception:
                pass

    def _connection(self, expected_generation: int | None = None, *,
                    expected_token: str | None = None) -> dict:
        connection = self.link.ota_connection()
        if not isinstance(connection, dict):
            raise VoiceError("device voice session is unavailable")
        link_generation = connection.get("connection_generation")
        if (not isinstance(link_generation, int) or isinstance(link_generation, bool) or
                (expected_generation is not None and link_generation != expected_generation)):
            raise VoiceError("device session changed")
        if expected_token is None:
            expected_token = self._active_token
        if expected_token is not None and connection.get("token") != expected_token:
            raise VoiceError("device session changed")
        ip = connection.get("ip")
        try:
            parsed = ipaddress.IPv4Address(ip)
        except (ipaddress.AddressValueError, TypeError):
            raise VoiceError("device address is unavailable") from None
        if not parsed.is_private or parsed.is_loopback or parsed.is_multicast or parsed.is_unspecified:
            raise VoiceError("device address is unavailable")
        return {"ip": str(parsed), "token": connection.get("token"),
                "connection_generation": link_generation}

    @staticmethod
    def _http(connection: dict, method: str, path: str, *, body: bytes = b"",
              content_type: str | None = None, timeout: float = 5.0,
              max_response: int = 8192) -> tuple[int, bytes]:
        token = connection.get("token")
        if not isinstance(token, str) or not token:
            raise VoiceError("device voice session is unavailable")
        conn = http.client.HTTPConnection(connection["ip"], 80, timeout=timeout)
        headers = {"X-OTA-Token": token, "Connection": "close", "Content-Length": str(len(body))}
        if content_type:
            headers["Content-Type"] = content_type
        try:
            conn.request(method, path, body=body, headers=headers)
            response = conn.getresponse()
            deadline = time.monotonic() + max(1.0, timeout)
            sock = getattr(getattr(getattr(response, "fp", None), "raw", None), "_sock", None)
            chunks = bytearray()
            while response.length != 0 and not response.isclosed():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise VoiceError("device voice request timed out")
                if sock is not None:
                    sock.settimeout(remaining)
                block = response.read1(min(65536, max_response + 1 - len(chunks)))
                if not block:
                    break
                chunks.extend(block)
                if len(chunks) > max_response:
                    raise VoiceError("device voice response exceeded the size limit")
            return response.status, bytes(chunks)
        except VoiceError:
            raise
        except Exception as exc:
            raise VoiceError(f"device voice request failed: {type(exc).__name__}") from None
        finally:
            conn.close()

    @staticmethod
    def _stream_http(connection: dict, conn: http.client.HTTPConnection | None,
                     method: str, path: str, *, body: bytes = b"",
                     content_type: str | None = None, timeout: float = 5.0,
                     max_response: int = 8192
                     ) -> tuple[int, bytes, http.client.HTTPConnection | None]:
        """Send one stream-job request, closing its socket after the bounded response."""
        token = connection.get("token")
        if not isinstance(token, str) or not token:
            raise VoiceError("device voice session is unavailable")
        active = conn or http.client.HTTPConnection(connection["ip"], 80, timeout=timeout)
        persistent = connection.get('stream_keep_alive') is True
        encoded = (connection.get('audio_encoding') == 'mulaw' and
                   method == 'POST' and path.split('?', 1)[0] == '/voice/stream/chunk')
        if encoded:
            body = encode_mulaw(body)
        headers = {"X-OTA-Token": token, "Connection": "keep-alive" if persistent else "close",
                   "Content-Length": str(len(body))}
        if encoded:headers['X-Audio-Format'] = 'mulaw'
        if content_type:
            headers["Content-Type"] = content_type
        try:
            active.timeout = timeout
            if active.sock is not None:
                active.sock.settimeout(timeout)
            active.request(method, path, body=body, headers=headers)
            response = active.getresponse()
            deadline = time.monotonic() + max(1.0, timeout)
            sock = getattr(getattr(getattr(response, "fp", None), "raw", None), "_sock", None)
            chunks = bytearray()
            while response.length != 0 and not response.isclosed():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise VoiceError("device voice request timed out")
                if sock is not None:
                    sock.settimeout(remaining)
                block = response.read1(min(65536, max_response + 1 - len(chunks)))
                if not block:
                    break
                chunks.extend(block)
                if len(chunks) > max_response:
                    raise VoiceError("device voice response exceeded the size limit")
            # Reuse only after the upgraded firmware explicitly advertises its
            # async-cleanup barrier, and only after a complete framed response.
            if isinstance(response.length, int) and response.length > 0:
                raise VoiceError('device voice response was incomplete')
            reusable = persistent and not response.will_close and active.sock is not None
            response.close()
            if reusable:
                return response.status, bytes(chunks), active
            active.close()
            return response.status, bytes(chunks), None
        except VoiceError:
            active.close()
            raise
        except Exception as exc:
            active.close()
            # Keep numeric OS codes, never arbitrary socket/HTTP error text.
            codes = []
            for key in ('errno', 'winerror'):
                value = getattr(exc, key, None)
                if isinstance(value, int) and not isinstance(value, bool) and -2147483648 <= value <= 4294967295:
                    codes.append(f'{key}={value}')
            detail = f" ({', '.join(codes)})" if codes else ''
            error = VoiceError(f"device voice request failed: {type(exc).__name__}{detail}")
            error.operation = {"/voice/stream/start":"start", "/voice/stream/chunk":"chunk",
                "/voice/stream/end":"end", "/voice/status":"status"}.get(path.split("?",1)[0], "other")
            error.transport_retryable = isinstance(exc, (OSError, http.client.HTTPException))
            raise error from None

    def device_diagnostics(self) -> dict:
        """On-demand read-only device state; no keys, IDs, bodies or PCM leave here."""
        with self._lock:
            generation = self._generation
            if self._state.get('busy') or getattr(self, '_worker_running', False):
                raise VoiceError('device diagnostics requires idle PC voice')
        connection = self._connection()
        link_generation, token = connection['connection_generation'], connection['token']
        raw = self._device_json_on(connection, '/voice/status', timeout=2.0)
        self._connection(link_generation, expected_token=token)
        with self._lock:
            if generation != self._generation or self._state.get('busy'):
                raise VoiceError('device diagnostics session changed')
        result = {'source':'current_device_status'}
        for key in ('busy','audio_ready','stream_active','producer_done'):
            if isinstance(raw.get(key),bool): result[key]=raw[key]
        phase = raw.get('phase')
        result['phase'] = phase if isinstance(phase,str) and phase in {
            'idle','cancelling','capture_auto','capture_stream','capturing','recording',
            'playing','stream_playing','stream_playback','capture_waiting','capture_recording'} else 'other'
        error = raw.get('stream_error')
        result['stream_error'] = error if error is None or isinstance(error,str) and error in {
            'cancelled','chunk_receive','audio_begin','audio_write','audio_end','ack_send',
            'total_timeout','idle_timeout','slot_state'} else 'other'
        for key in ('received_bytes','played_bytes','received_chunks','queue_depth','pending_bytes',
                    'buffered_bytes','underrun_count','rx_seq','rx_expected_bytes','rx_received_bytes',
                    'rx_timeouts','rx_stage','rx_err'):
            value=raw.get(key)
            if isinstance(value,int) and not isinstance(value,bool) and (-65536 if key=='rx_err' else 0)<=value<=MAX_PCM_BYTES:
                result[key]=value
        return result

    def _device_json(self, path: str, *, method: str = "GET", body: bytes = b"",
                     timeout: float = 5.0) -> dict:
        return self._device_json_on(self._connection(), path, method=method,
                                    body=body, timeout=timeout)

    def _device_json_on(self, connection: dict, path: str, *, method: str = "GET",
                        body: bytes = b"", timeout: float = 5.0) -> dict:
        status, raw = self._http(connection, method, path, body=body,
                                 content_type="application/json" if body else None,
                                 timeout=timeout)
        try:
            data = json.loads(raw.decode("utf-8")) if raw else {}
        except (UnicodeDecodeError, json.JSONDecodeError):
            data = {}
        if status != 200 or not isinstance(data, dict) or data.get("ok") is not True:
            raise VoiceError("device voice operation failed")
        return data

    def _stop_device_confirmed(self, timeout: float) -> bool:
        if timeout <= 0:
            return False
        deadline = time.monotonic() + timeout
        try:
            remaining = max(0.05, deadline - time.monotonic())
            self._device_json("/voice/stop", method="POST", timeout=min(2.0, remaining))
        except Exception:
            return False
        while time.monotonic() < deadline:
            try:
                remaining = max(0.05, deadline - time.monotonic())
                status = self._device_json("/voice/status", timeout=min(1.0, remaining))
                if isinstance(status.get("busy"), bool) and not status["busy"]:
                    with self._lock:
                        self._device_maybe_busy = False
                    return True
            except Exception:
                return False
            time.sleep(min(0.1, max(0.0, deadline - time.monotonic())))
        return False

    def _capture(self, duration_ms: int, cancel: threading.Event,
                 link_generation: int, generation: int) -> bytes:
        if cancel.is_set():
            raise VoiceError("voice task cancelled")
        connection = self._connection(link_generation)
        if cancel.is_set():
            raise VoiceError("voice task cancelled")
        with self._lock:
            self._device_maybe_busy = True
        expected_bytes = duration_ms * 32
        deadline = time.monotonic() + duration_ms / 1000.0 + 8.0
        conn = http.client.HTTPConnection(connection["ip"], 80,
                                          timeout=duration_ms / 1000.0 + 8.0)
        token = connection.get("token")
        if not isinstance(token, str) or not token:
            raise VoiceError("device voice session is unavailable")
        raw = bytearray()
        chunks = 0
        complete_response = False
        try:
            conn.request("POST", f"/voice/capture/stream?duration_ms={duration_ms}",
                         body=b"", headers={"X-OTA-Token": token, "Connection": "close",
                                               "Content-Length": "0"})
            response = conn.getresponse()
            if response.status != 200:
                raise VoiceError("device audio capture failed")
            sock = getattr(getattr(getattr(response, "fp", None), "raw", None), "_sock", None)
            while True:
                if cancel.is_set():
                    raise VoiceError("voice task cancelled")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise VoiceError("device audio capture timed out")
                if sock is not None:
                    sock.settimeout(min(3.0, remaining))
                block = response.read1(min(8192, expected_bytes + 1 - len(raw)))
                if not block:
                    complete_response = True
                    break
                raw.extend(block)
                chunks += 1
                self._update_metrics(generation, capture_bytes=len(raw), capture_chunks=chunks)
                if len(raw) > expected_bytes or len(raw) > CAPTURE_MAX_RESPONSE_BYTES:
                    raise VoiceError("device audio capture length is invalid")
            with self._lock:
                self._device_maybe_busy = not complete_response
        except VoiceError:
            raise
        except Exception as exc:
            raise VoiceError(f"device audio capture failed: {type(exc).__name__}") from None
        finally:
            conn.close()
            if not complete_response:
                self._cancel_stream(connection)
        if cancel.is_set():
            raise VoiceError("voice task cancelled")
        if len(raw) != expected_bytes:
            raise VoiceError("device audio capture length is invalid")
        return bytes(raw)

    def _capture_auto_transcribing(self, cancel, link_generation, generation, session_epoch, task):
        """Upload during capture, but expose no result before matching EOS/status."""
        starter = getattr(getattr(self, "asr", None), "start_stream", None)
        if not callable(starter):
            return self._capture_auto(cancel, link_generation, generation, session_epoch, task)
        stream = starter(cancel_event=cancel)
        def upload(block):
            stream.feed(block)
            self._update_metrics(generation, **stream.metrics)
        try:
            pcm = self._capture_auto(cancel, link_generation, generation, session_epoch, task,
                                     on_pcm=upload)
            if pcm is None:
                stream.close()
                return None
            self._connection(link_generation)
            if (cancel.is_set() or generation != self._generation or
                    not self._session.is_current(session_epoch)):
                raise VoiceError("voice task cancelled")
            task["realtime_asr"] = stream
            return pcm
        except Exception:
            stream.close()
            raise

    def _capture_auto(self, cancel: threading.Event, link_generation: int,
                      generation: int, session_epoch: int, task: dict, on_pcm=None) -> bytes | None:
        """Receive PCM incrementally; endpoint only closes this matching capture."""
        if cancel.is_set() or not self._session.is_current(session_epoch):
            raise VoiceError("voice task cancelled")
        connection = self._connection(link_generation)
        token = connection.get("token")
        if not isinstance(token, str) or not token:
            raise VoiceError("device voice session is unavailable")
        remaining_ms = int(self._session.begin_capture() * 1000)
        if remaining_ms <= 0:
            return None
        self._onset_event.clear()
        capture_deadline = time.monotonic() + remaining_ms / 1000.0
        capture_id = uuid.uuid4().hex
        # R19-D: every capture owns its identity and counters from the very
        # first byte of I/O. A later failure of *this* capture can only ever
        # update this record -- never the previous turn's completed receipt.
        task["capture"] = {"capture_id": capture_id, "capture_bytes": 0,
                           "capture_chunks": 0, "capture_reason": None,
                           "phase": "capturing"}
        endpoint_cfg = ((self._config.get("speech") or {}).get("endpointing") or {})
        configured_max = endpoint_cfg.get("max_duration_ms", AUTO_CAPTURE_MS) if isinstance(endpoint_cfg, dict) else AUTO_CAPTURE_MS
        if isinstance(configured_max, bool) or not isinstance(configured_max, int):
            configured_max = AUTO_CAPTURE_MS
        max_duration = min(AUTO_CAPTURE_MS, max(1000, configured_max))
        speech_wait = min(5000, remaining_ms)
        if self._endpoint_detector is not None:
            try: self._endpoint_detector.reset()
            except Exception: pass
        query = (f"/voice/capture/stream?mode=auto&capture_id={capture_id}"
                 f"&max_duration_ms={max_duration}&speech_wait_ms={speech_wait}")
        conn = http.client.HTTPConnection(connection["ip"], 80, timeout=max_duration / 1000 + 8)
        raw = bytearray()
        chunks = 0
        speech_seen = False
        end_reason: str | None = None
        response_complete = False
        deadline = time.monotonic() + max_duration / 1000 + 8
        decision_lock = threading.Condition(threading.RLock())
        watchdog_stop = threading.Event()
        decision_state = {"end_reason": None, "speech_seen": False,
                          "eligible_candidate_ms": None, "candidate_active": False,
                          "candidate_start_ms": None, "watchdog_http": None}

        def claim_capture_end(reason: str) -> bool:
            with decision_lock:
                if watchdog_stop.is_set():
                    return False
                if decision_state["end_reason"] is not None:
                    return False
                decision_state["end_reason"] = reason
                decision_lock.notify_all()
                return True

        def send_capture_end(reason: str, *, watchdog_request: bool = False) -> None:
            body = json.dumps({"capture_id": capture_id, "reason": reason},
                              separators=(",", ":")).encode()
            end_conn = None
            try:
                self._connection(link_generation)
                if cancel.is_set() or not self._session.is_current(session_epoch):
                    return
                if watchdog_request:
                    end_conn = http.client.HTTPConnection(connection["ip"], 80, timeout=2.0)
                    end_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                    end_sock.settimeout(2.0)
                    end_conn.sock = end_sock
                    with decision_lock:
                        if watchdog_stop.is_set():
                            return
                        decision_state["watchdog_http"] = end_conn
                    end_sock.connect((connection["ip"], 80))
                    if watchdog_stop.is_set():
                        return
                    headers = {"X-OTA-Token": token, "Connection": "close",
                               "Content-Length": str(len(body)),
                               "Content-Type": "application/json"}
                    end_conn.request("POST", "/voice/capture/end", body=body, headers=headers)
                    response = end_conn.getresponse()
                    response.read(8192)
                else:
                    self._http(connection, "POST", "/voice/capture/end", body=body,
                               content_type="application/json", timeout=2.0)
            except Exception:
                # Matching EOS/status remains authoritative; ESP has its own
                # bounded capture limit if the explicit end request fails.
                pass
            finally:
                if end_conn is not None:
                    with decision_lock:
                        if decision_state["watchdog_http"] is end_conn:
                            decision_state["watchdog_http"] = None
                    end_conn.close()

        def request_capture_end(reason: str) -> bool:
            if not claim_capture_end(reason):
                return False
            send_capture_end(reason)
            return True

        def capture_watchdog() -> None:
            if watchdog_stop.wait(max(0.0, capture_deadline - time.monotonic())):
                return
            with decision_lock:
                if watchdog_stop.is_set() or decision_state["end_reason"] is not None:
                    return
                if decision_state["speech_seen"]:
                    return
                candidate_start = decision_state["eligible_candidate_ms"]
                candidate_continues = (candidate_start is not None and
                    decision_state["candidate_active"] and
                    decision_state["candidate_start_ms"] == candidate_start)
                if candidate_continues:
                    grace_deadline = capture_deadline + grace_seconds
                    while (not watchdog_stop.is_set() and
                           decision_state["end_reason"] is None and
                           not decision_state["speech_seen"] and
                           decision_state["candidate_active"] and
                           decision_state["candidate_start_ms"] == candidate_start):
                        wait_for = grace_deadline - time.monotonic()
                        if wait_for <= 0:
                            break
                        decision_lock.wait(min(wait_for, 0.05))
                    if watchdog_stop.is_set() or decision_state["end_reason"] is not None:
                        return
                    if decision_state["speech_seen"]:
                        return
                if watchdog_stop.is_set() or decision_state["end_reason"] is not None:
                    return
                # Claim under the same lock as speech promotion so no valid
                # in-window onset can race with the terminal no-speech result.
                decision_state["end_reason"] = "no_speech"
                decision_lock.notify_all()
            send_capture_end("no_speech", watchdog_request=True)

        min_speech_ms = getattr(self._endpoint_detector, "min_speech_ms", 128)
        if isinstance(min_speech_ms, bool) or not isinstance(min_speech_ms, int):
            min_speech_ms = 128
        grace_seconds = (max(32, min(3000, min_speech_ms)) + 32) / 1000.0
        watchdog: threading.Thread | None = None
        with self._lock:
            self._device_maybe_busy = True
        try:
            conn.request("POST", query, body=b"", headers={"X-OTA-Token": token,
                "Connection": "close", "Content-Length": "0"})
            response = conn.getresponse()
            if response.status != 200:
                raise VoiceError("device auto capture failed")
            if (response.getheader("X-Voice-Capture-Id") != capture_id or
                    response.getheader("X-Voice-Capture-Mode") != "auto" or
                    response.getheader("X-Audio-Rate") != "16000" or
                    response.getheader("X-Audio-Channels") != "1" or
                    response.getheader("Content-Type", "").split(";", 1)[0].strip().lower() !=
                    "application/octet-stream"):
                raise VoiceError("device auto capture identity is invalid")
            watchdog = threading.Thread(target=capture_watchdog,
                                        name=f"voice-capture-deadline-{capture_id[:8]}",
                                        daemon=True)
            watchdog.start()
            sock = getattr(getattr(getattr(response, "fp", None), "raw", None), "_sock", None)
            while True:
                if cancel.is_set() or not self._session.is_current(session_epoch):
                    raise VoiceError("voice task cancelled")
                left = deadline - time.monotonic()
                if left <= 0:
                    raise VoiceError("device auto capture timed out")
                # The firmware's normal speech wait alone can take five seconds.
                # A three-second read deadline must not end the wake session.
                if sock is not None: sock.settimeout(min(max(5.0, speech_wait / 1000.0 + 2.0), left))
                try:
                    block = response.read1(8192)
                except http.client.IncompleteRead as exc:
                    # R19-B: a truncated auto-capture stream is a hard failure
                    # with its own bounded identity. The partial PCM is never
                    # handed to ASR, never counted as a turn and never merged
                    # into a previous turn's history row.
                    partial = getattr(exc, "partial", b"") or b""
                    if partial:
                        raw.extend(partial)
                    self._record_capture_failure(
                        task, generation, "incomplete_read", len(raw), chunks + 1)
                    raise _CaptureTransportError(
                        "device auto capture failed: IncompleteRead") from None
                if not block:
                    response_complete = True
                    break
                raw.extend(block)
                chunks += 1
                record = task.get("capture")
                if isinstance(record, dict):
                    record["capture_bytes"] = len(raw)
                    record["capture_chunks"] = chunks
                self._update_metrics(generation, capture_bytes=len(raw), capture_chunks=chunks)
                if len(raw) > AUTO_CAPTURE_MAX_BYTES or len(raw) > max_duration * 32:
                    raise VoiceError("device auto capture length is invalid")
                if on_pcm is not None:
                    self._connection(link_generation)
                    on_pcm(block)
                if end_reason is None and self._endpoint_detector is not None:
                    try:
                        observation = (self._endpoint_detector.feed(block)
                                       if hasattr(self._endpoint_detector, "feed") else
                                       {"decision": self._endpoint_detector.process(block)})
                    except Exception as exc:
                        raise VoiceError(f"endpoint detector failed: {type(exc).__name__}") from None
                    if not isinstance(observation, dict):
                        raise VoiceError("endpoint detector returned invalid status")
                    decision = observation.get("decision")
                    backend = observation.get("backend")
                    if backend == "unavailable":
                        raise VoiceError("endpoint detector became unavailable")
                    candidate_active = observation.get("speech_candidate_active") is True
                    candidate_start = observation.get("speech_candidate_start_ms")
                    if (isinstance(candidate_start, bool) or not isinstance(candidate_start, int) or
                            candidate_start < 0):
                        candidate_start = None
                    onset_ms = observation.get("speech_start_ms")
                    valid_onset = (isinstance(onset_ms, int) and not isinstance(onset_ms, bool) and
                                   onset_ms >= 0)
                    with decision_lock:
                        received_at = time.monotonic()
                        end_claimed = decision_state["end_reason"] is not None
                        eligible_before = decision_state["eligible_candidate_ms"]
                        if not end_claimed:
                            if received_at <= capture_deadline:
                                if candidate_active:
                                    decision_state["eligible_candidate_ms"] = candidate_start
                                elif observation.get("speech_started") is True and valid_onset:
                                    decision_state["eligible_candidate_ms"] = onset_ms
                                else:
                                    decision_state["eligible_candidate_ms"] = None
                            elif (candidate_active and candidate_start != eligible_before):
                                decision_state["eligible_candidate_ms"] = None
                            elif (not candidate_active and
                                  not (observation.get("speech_started") is True and
                                       valid_onset and onset_ms == eligible_before)):
                                decision_state["eligible_candidate_ms"] = None
                        decision_state["candidate_active"] = candidate_active
                        decision_state["candidate_start_ms"] = candidate_start
                        promoted = (not end_claimed and observation.get("speech_started") is True and
                            valid_onset and (received_at <= capture_deadline or onset_ms == eligible_before))
                        if promoted:
                            decision_state["speech_seen"] = True
                            self._onset_event.set()
                        speech_seen = decision_state["speech_seen"]
                        end_reason = decision_state["end_reason"]
                        decision_lock.notify_all()
                    if promoted:
                        self._session.begin_turn()
                    if end_reason == "no_speech":
                        decision = None
                    elif decision == "no_speech" and candidate_active:
                        # A candidate at the minimum-speech boundary still
                        # needs its bounded confirmation interval.
                        decision = None
                    if decision == "endpoint" and not speech_seen and observation.get("state") == "max_duration":
                        decision = None
                    if decision in ("endpoint", "no_speech"):
                        if request_capture_end(decision):
                            end_reason = decision
            if response_complete:
                # A peer that closes early can look like a clean EOF. With a
                # declared body length (no chunked framing) the remaining
                # length proves truncation: never accept it as a full capture.
                remaining = getattr(response, "length", None)
                if isinstance(remaining, int) and remaining > 0:
                    # R2-1: an incomplete body is NOT a finished capture. The
                    # device may still be streaming, so the device state stays
                    # "maybe busy" and the finally block below must run the
                    # matching, bounded cleanup for *this* connection.
                    response_complete = False
                    self._record_capture_failure(
                        task, generation, "truncated_body", len(raw), chunks)
                    raise VoiceError(
                        "device auto capture stream truncated: body_short")
                with self._lock: self._device_maybe_busy = False
        except VoiceError:
            raise
        except (OSError, http.client.HTTPException) as exc:
            reason = "transport_timeout" if isinstance(exc, TimeoutError) else "transport_error"
            self._record_capture_failure(task, generation, reason, len(raw), chunks)
            error = _CaptureTransportError(f"device auto capture failed: {type(exc).__name__}")
            error.operation = 'capture_transport'
            raise error from None
        except Exception as exc:
            error_number = getattr(exc, "errno", None)
            detail = f" (errno={error_number})" if isinstance(error_number, int) else ""
            raise VoiceError(f"device auto capture failed: {type(exc).__name__}{detail}") from None
        finally:
            watchdog_stop.set()
            with decision_lock:
                decision_lock.notify_all()
                watchdog_http = decision_state["watchdog_http"]
            if watchdog_http is not None:
                try:
                    if watchdog_http.sock is not None:
                        watchdog_http.sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                watchdog_http.close()
            if watchdog is not None and watchdog is not threading.current_thread():
                watchdog.join(timeout=2.5)
            with decision_lock:
                end_reason = end_reason or decision_state["end_reason"]
            conn.close()
            # Fenced by epoch: a delayed capture from an older session must not
            # clear the capture flag of the current one.
            self._session.release_capture(session_epoch)
            if not response_complete:
                self._cancel_stream(connection)
        if cancel.is_set():
            raise VoiceError("voice task cancelled")
        self._connection(link_generation)
        status_query = f"/voice/capture/status?capture_id={capture_id}"
        status = self._device_json_on(connection, status_query, timeout=3.0)
        self._connection(link_generation)
        phase, reason, captured = status.get("phase"), status.get("reason"), status.get("captured_bytes")
        valid_count = (isinstance(captured, int) and not isinstance(captured, bool) and
                       captured == len(raw) and 0 <= captured <= max_duration * 32 and captured % 2 == 0)
        if (status.get("capture_id") != capture_id or phase != "done" or
                reason not in ("endpoint", "no_speech", "max_duration") or not valid_count):
            raise VoiceError("device auto capture status is invalid")
        if (reason == "no_speech" or end_reason == "no_speech" or
                (reason in ("max_duration", "endpoint") and not speech_seen)):
            record = task.get("capture")
            if isinstance(record, dict):
                record.update(capture_bytes=len(raw), capture_chunks=chunks,
                              capture_reason="no_speech", phase="done")
            self._history_event(task, capture_id=capture_id, capture_bytes=len(raw),
                                capture_reason="no_speech", endpoint=self._endpoint_detector.status()
                                if self._endpoint_detector is not None else {})
            return None
        if not raw or len(raw) % 2:
            raise VoiceError("device auto capture audio is invalid")
        task["capture_meta"] = {"capture_id": capture_id, "capture_bytes": len(raw),
                                 "capture_reason": reason,
                                 "endpoint": self._endpoint_detector.status()
                                 if self._endpoint_detector is not None else {}}
        record = task.get("capture")
        if isinstance(record, dict):
            record.update(capture_bytes=len(raw), capture_chunks=chunks,
                          capture_reason=reason, phase="done")
        return bytes(raw)

    def _recover_capture_transport(self, task: dict, link_generation: int,
                                   session_epoch: int, *, playback_operation=None) -> bool:
        """Resume listening after failed I/O only on its still-owned connection."""
        cancel, generation = task['cancel'], task['generation']
        def guard():
            if (cancel.is_set() or generation != self._generation or
                    not self._session.is_current(session_epoch)):
                raise VoiceError('voice task cancelled')
        try:
            guard()
            connection = self._connection(link_generation)
            token = connection['token']
            deadline = time.monotonic() + 3.0
            # Every cleanup request stays pinned to the failed capture's token.
            self._device_json_on(connection, '/voice/stop', method='POST', timeout=1.0)
            while time.monotonic() < deadline:
                guard()
                self._connection(link_generation, expected_token=token)
                status = self._device_json_on(connection, '/voice/status', timeout=1.0)
                guard()
                self._connection(link_generation, expected_token=token)
                if status.get('busy') is False:
                    with self._lock:
                        guard()
                        self._device_maybe_busy = False
                    self._session.release_turn(session_epoch)
                    guard()
                    capture = dict(task.get('capture') or {})
                    self._history_event(task, capture_id=capture.get('capture_id'),
                        capture_bytes=capture.get('capture_bytes', 0), capture=capture,
                        capture_reason='playback_transport_retry' if playback_operation else 'transport_retry',
                        recoverable=True, **({'playback_complete': False,
                            'failure_operation': playback_operation,
                            'playback_metrics': self._playback_metrics(generation)} if playback_operation else {}))
                    self._set(generation, 'recording', transcript='', reply='', error=None)
                    return True
                if cancel.wait(.1):return False
        except Exception:
            return False
        return False

    def _play(self, pcm: bytes, cancel: threading.Event,
              link_generation: int) -> None:
        if cancel.is_set():
            raise VoiceError("voice task cancelled")
        connection = self._connection(link_generation)
        if cancel.is_set():
            raise VoiceError("voice task cancelled")
        with self._lock:
            self._device_maybe_busy = True
        status, raw = self._http(connection, "POST", "/voice/play", body=pcm,
                                 content_type="application/octet-stream", timeout=90.0)
        if cancel.is_set():
            raise VoiceError("voice task cancelled")
        try:
            result = json.loads(raw.decode("utf-8")) if raw else {}
        except (UnicodeDecodeError, json.JSONDecodeError):
            result = {}
        if status != 200 or not isinstance(result, dict) or result.get("ok") is not True:
            raise VoiceError("device playback failed")
        with self._lock:
            self._device_maybe_busy = False

    @staticmethod
    def _json_response(status: int, raw: bytes) -> dict:
        try:
            value = json.loads(raw.decode("utf-8")) if raw else {}
        except (UnicodeDecodeError, json.JSONDecodeError):
            value = {}
        return value if status == 200 and isinstance(value, dict) else {}

    @staticmethod
    def _is_stream_start_busy(status: int, raw: bytes) -> bool:
        """Recognize only the firmware's explicit retryable busy response."""
        if status != 409:
            return False
        try:
            value = json.loads(raw.decode("utf-8")) if raw else {}
        except (UnicodeDecodeError, json.JSONDecodeError):
            return False
        return (isinstance(value, dict) and value.get("ok") is False and
                value.get("error") == "busy")

    def _cancel_stream(self, connection: dict) -> None:
        try:
            self._http(connection, "POST", "/voice/stop", timeout=3.0)
        except Exception:
            pass

    def _reconcile_stream_chunk(self, request, connection, stream_id, expected_bytes,
                                expected_chunks, cancel, generation, link_generation,
                                deadline) -> bool:
        """Prove a lost ACK from device counters; never resend an uncertain body."""
        def guard():
            if cancel.is_set() or generation != self._generation:
                raise VoiceError('voice task cancelled')
            self._connection(link_generation, expected_token=connection['token'])
        try:
            guard()
            remaining = deadline - time.monotonic()
            if remaining <= 0:return False
            code, raw = request('GET', '/voice/status', timeout=min(6.0, remaining))
            guard()
            status = self._json_response(code, raw)
            received, chunks = status.get('received_bytes'), status.get('received_chunks')
            return (code == 200 and status.get('ok') is True and
                    status.get('stream_id') == stream_id and status.get('busy') is True and
                    status.get('producer_done') is False and
                    status.get('stream_error') in (None, '', False) and
                    isinstance(received, int) and not isinstance(received, bool) and
                    isinstance(chunks, int) and not isinstance(chunks, bool) and
                    received == expected_bytes and chunks == expected_chunks)
        except (VoiceError, OSError, http.client.HTTPException):
            return False

    def _sample_stream_status(self, stream_id: str, generation: int,
                              request: Any) -> bool:
        try:
            code, raw = request("GET", "/voice/status", timeout=2.0)
        except Exception:
            return False
        status = self._json_response(code, raw)
        if code != 200 or status.get("ok") is not True:
            return False
        status_metrics = {}
        for source, target in (("underrun_count", "device_underrun_count"),
                               ("queue_depth", "device_queue_depth"),
                               ("pending_bytes", "device_pending_bytes"),
                               ("buffered_bytes", "device_buffered_bytes")):
            value = status.get(source)
            if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                status_metrics[target] = value
        if status_metrics:
            self._update_metrics(generation, **status_metrics)
        first_play = status.get('first_play_ms')
        if (status.get('stream_id') == stream_id and isinstance(first_play, int) and
                not isinstance(first_play, bool) and 0 <= first_play <= 120000):
            self._update_metrics(generation, device_first_play_ms=first_play)
        played = status.get("played_bytes")
        producer_done = status.get("producer_done")
        if (status.get("stream_id") == stream_id and producer_done is False and
                isinstance(played, int) and not isinstance(played, bool) and
                0 < played <= MAX_PCM_BYTES):
            self._update_metrics(generation, playback_started_before_tts_eof=True,
                                 played_audio_bytes=played)
            return True
        if (status.get("stream_id") == stream_id and isinstance(played, int) and
                not isinstance(played, bool) and 0 <= played <= MAX_PCM_BYTES):
            self._update_metrics(generation, played_audio_bytes=played)
        return False

    def _extend_long_speech_owner(self, turn_id, owner_id, link_generation, text, mode):
        if mode == "singing" or len(text) <= SPEECH_SEGMENT_MAX_CHARS:
            return True
        extend = getattr(self.link, "extend_action_voice_playback", None)
        # Old test / legacy links have no extended lease API; real DeviceLink
        # performs the matching owner/session/epoch checks before extension.
        return not callable(extend) or bool(extend(
            turn_id, owner_id, link_generation, MAX_SPEECH_TURN_SECONDS))

    def _stream_play(self, text: str, cancel: threading.Event, generation: int,
                     link_generation: int, speech_mode: str = "speech") -> None:
        parts = ([text[:MAX_TEXT_CHARS]] if speech_mode == "singing" else
                 split_speech_segments(text[:MAX_TEXT_CHARS]))
        if len(parts) <= 1:
            self._stream_play_segment(text, cancel, generation, link_generation, speech_mode)
            self._update_metrics(generation, speech_segments_total=1, speech_segments_completed=1)
            return
        started = time.monotonic()
        bounded_cancel = SpeechDeadlineCancel(cancel, started + MAX_SPEECH_TURN_SECONDS)
        sums = ("sent_audio_bytes", "sent_wire_audio_bytes", "played_audio_bytes", "sent_audio_chunks",
                "tts_pcm_bytes_produced", "backpressure_retries", "chunk_ack_reconciled_count", "device_underrun_count",
                "chunk_roundtrip_total_ms", "stream_start_retries", "stream_start_wait_ms")
        maxima = ("max_chunk_roundtrip_ms", "source_gap_ms")
        totals = {key: 0 for key in (*sums, *maxima)}
        first_audio = None
        first_pcm = 0
        played_early = False
        completed = 0
        for index, part in enumerate(parts):
            if bounded_cancel.is_set() or generation != self._generation:
                raise VoiceError("voice task cancelled" if cancel.is_set() or generation != self._generation
                                 else "speech turn timed out")
            self._connection(link_generation)
            self._reset_playback_metrics(generation)
            self._update_metrics(generation, speech_segments_total=len(parts),
                                 speech_segments_completed=completed)
            segment_offset_ms = max(0, int((time.monotonic() - started) * 1000))
            success = False
            try:
                self._stream_play_segment(part, bounded_cancel, generation, link_generation,
                                          speech_mode, reset_metrics=False)
                metrics = self._playback_metrics(generation)
                if not (isinstance(metrics.get("sent_audio_bytes"), int) and
                        metrics["sent_audio_bytes"] > 0 and
                        metrics.get("played_audio_bytes") == metrics["sent_audio_bytes"]):
                    raise VoiceError("speech segment did not complete")
                success = True
            except (VoiceError, MiMoError):
                if not cancel.is_set() and time.monotonic() >= started + MAX_SPEECH_TURN_SECONDS:
                    raise VoiceError("speech turn timed out") from None
                raise
            finally:
                metrics = self._playback_metrics(generation)
                for key in sums:
                    value = metrics.get(key)
                    if isinstance(value, (int, float)) and not isinstance(value, bool):
                        totals[key] += value
                for key in maxima:
                    totals[key] = max(totals[key], metrics.get(key) or 0)
                if first_audio is None and metrics.get("first_audio_ms") is not None:
                    first_audio = segment_offset_ms + metrics["first_audio_ms"]
                    first_pcm = metrics.get("first_tts_pcm_bytes") or 0
                played_early = played_early or metrics.get("playback_started_before_tts_eof") is True
                completed += int(success)
                self._update_metrics(generation, **totals, first_audio_ms=first_audio,
                    first_tts_pcm_bytes=first_pcm, playback_started_before_tts_eof=played_early,
                    tts_finished_ms=max(0, int((time.monotonic() - started) * 1000)),
                    speech_segments_total=len(parts), speech_segments_completed=completed)

    def _stream_play_segment(self, text: str, cancel: threading.Event, generation: int,
                             link_generation: int, speech_mode: str = "speech", *,
                             reset_metrics: bool = True) -> None:
        # 能不能唱要在产生任何副作用之前判掉。原来这段在 _reset_playback_metrics
        # 之后才检查，等于一次注定被拒的请求先改了播放指标、初始化了流状态，
        # 最后才抛"不支持"——调用方看到的是脏指标，测试则要先补一堆没人设过的字段。
        streaming = hasattr(self.tts, "iter_pcm_chunks")
        if speech_mode == "singing":
            if not streaming:
                raise VoiceError("configured TTS provider does not support singing")
            try:
                params = inspect.signature(self.tts.iter_pcm_chunks).parameters.values()
                supports_mode = any(p.name == "mode" or p.kind == inspect.Parameter.VAR_KEYWORD
                                    for p in params)
            except (TypeError, ValueError):
                supports_mode = False
            if not supports_mode:
                raise VoiceError("configured TTS provider does not support singing")

        if reset_metrics:
            self._reset_playback_metrics(generation)
        if streaming:
            tts_kwargs = {"cancel_event": cancel, "max_output_bytes": MAX_PCM_BYTES,
                          "chunk_bytes": STREAM_CHUNK_BYTES}
            if speech_mode == "singing":
                tts_kwargs["mode"] = "singing"
            iterator = iter(self.tts.iter_pcm_chunks(text[:MAX_TEXT_CHARS], **tts_kwargs))
        else:
            # Legacy adapter compatibility; MiMo uses the incremental path above.
            pcm = self.tts.synthesize_pcm(text[:MAX_TEXT_CHARS], cancel_event=cancel,
                                          max_output_bytes=MAX_PCM_BYTES)
            iterator = iter((pcm,))

        started_at = time.monotonic()
        start_attempted = False
        stream_started = False
        stream_finished = False
        start_rejected_busy_only = False
        stream_id = None
        connection = None
        stream_http = None
        first_tts_pull = True
        tts_pcm_bytes_produced = 0

        def next_tts_chunk():
            nonlocal first_tts_pull, tts_pcm_bytes_produced
            is_first_pull = first_tts_pull
            first_tts_pull = False
            pull_started = time.monotonic()
            try:
                chunk = next(iterator)
                if isinstance(chunk, (bytes, bytearray)):
                    tts_pcm_bytes_produced += len(chunk)
                    fields = {"tts_pcm_bytes_produced": tts_pcm_bytes_produced}
                    if is_first_pull:
                        fields["first_tts_pcm_bytes"] = len(chunk)
                    self._update_metrics(generation, **fields)
                return chunk
            finally:
                if not is_first_pull:
                    gap_ms = max(0, int((time.monotonic() - pull_started) * 1000))
                    with self._lock:
                        prior = (self._state.get("metrics") or {}).get("source_gap_ms", 0)
                    self._update_metrics(generation, source_gap_ms=max(prior, gap_ms))

        try:
            if cancel.is_set():
                raise VoiceError("voice task cancelled")
            try:
                first = next_tts_chunk()
            except StopIteration:
                first = b""
            if not isinstance(first, (bytes, bytearray)) or not first:
                raise VoiceError("synthesized audio is empty")
            if cancel.is_set():
                raise VoiceError("voice task cancelled")
            connection = self._connection(link_generation)

            def stream_request(method: str, path: str, *, body: bytes = b"",
                               content_type: str | None = None,
                               timeout: float = 5.0) -> tuple[int, bytes]:
                nonlocal stream_http
                code, raw, stream_http = self._stream_http(
                    connection, stream_http, method, path, body=body,
                    content_type=content_type, timeout=timeout)
                return code, raw

            deadline = started_at + STREAM_TIMEOUT_SECONDS
            start_wait_started = time.monotonic()
            start_busy_deadline = min(deadline, start_wait_started + STREAM_START_BUSY_WAIT_SECONDS)
            start_backoff = STREAM_START_BUSY_BACKOFF_INITIAL_SECONDS
            start_retries = 0
            start = {}
            status_code = 0
            while True:
                if cancel.is_set() or generation != self._generation:
                    raise VoiceError("voice task cancelled")
                self._connection(link_generation)
                remaining = min(deadline, start_busy_deadline) - time.monotonic()
                if remaining <= 0:
                    self._update_metrics(
                        generation,
                        stream_start_wait_ms=max(0, int((time.monotonic() - start_wait_started) * 1000)),
                        stream_start_error="busy_timeout",
                    )
                    raise VoiceError("device audio stream remained busy")
                start_attempted = True
                start_rejected_busy_only = False
                try:
                    status_code, raw = stream_request("POST", "/voice/stream/start",
                                                      timeout=min(5.0, remaining))
                except VoiceError:
                    self._update_metrics(
                        generation,
                        stream_start_wait_ms=max(0, int((time.monotonic() - start_wait_started) * 1000)),
                        stream_start_error="transport_error",
                    )
                    raise
                retryable_busy = self._is_stream_start_busy(status_code, raw)
                if retryable_busy:
                    # A precise busy response proves that this request did not
                    # acquire playback ownership. Preserve that fact even if a
                    # cancel or reconnect races with the response handling.
                    start_rejected_busy_only = True
                start_wait_ms = max(0, int((time.monotonic() - start_wait_started) * 1000))
                self._update_metrics(generation,
                                     stream_start_last_http_status=status_code,
                                     stream_start_wait_ms=start_wait_ms,
                                     stream_start_retries=start_retries)
                self._connection(link_generation)
                if cancel.is_set() or generation != self._generation:
                    raise VoiceError("voice task cancelled")
                start = self._json_response(status_code, raw)
                if status_code == 200:
                    candidate = start.get("stream_id")
                    max_chunk = start.get("max_chunk_bytes")
                    first_seq = start.get("next_seq")
                    if (start.get("ok") is True and
                            isinstance(candidate, str) and re.fullmatch(r"[0-9a-fA-F]{32}", candidate) and
                            isinstance(max_chunk, int) and not isinstance(max_chunk, bool) and
                            2 <= max_chunk <= DEVICE_STREAM_CHUNK_BYTES and isinstance(first_seq, int) and
                            not isinstance(first_seq, bool) and first_seq == 0):
                        start_rejected_busy_only = False
                        break
                    self._update_metrics(generation, stream_start_error="invalid_response")
                    raise VoiceError("device audio stream could not start")
                if retryable_busy:
                    now = time.monotonic()
                    wait_remaining = start_busy_deadline - now
                    if wait_remaining <= 0:
                        self._update_metrics(generation, stream_start_error="busy_timeout")
                        raise VoiceError("device audio stream remained busy")
                    start_retries += 1
                    self._update_metrics(generation, stream_start_retries=start_retries)
                    if cancel.wait(min(start_backoff, wait_remaining)):
                        raise VoiceError("voice task cancelled")
                    start_backoff = min(STREAM_START_BUSY_BACKOFF_MAX_SECONDS, start_backoff * 2)
                    continue
                self._update_metrics(generation, stream_start_error="http_error")
                raise VoiceError("device audio stream could not start")
            stream_id = candidate
            stream_started = True
            if start.get('persistent_http') is True:
                connection = dict(connection, stream_keep_alive=True)
            pcm_limit = start.get('max_pcm_chunk_bytes')
            use_mulaw = (speech_mode != 'singing' and mulaw_available() and
                         start.get('chunk_encoding') == 'mulaw' and
                         isinstance(pcm_limit, int) and not isinstance(pcm_limit, bool) and
                         pcm_limit == max_chunk * 2 and pcm_limit <= 32768)
            if use_mulaw:
                connection = dict(connection, audio_encoding='mulaw')
                max_chunk = pcm_limit
                self._update_metrics(generation, audio_encoding='mulaw')
            with self._lock:
                self._device_maybe_busy = True
            self._set(generation, "playing")

            max_chunk = min(32768 if use_mulaw else DEVICE_STREAM_CHUNK_BYTES, max_chunk)
            max_chunk -= max_chunk % 2
            self._update_metrics(generation, device_stream_chunk_bytes=max_chunk)
            seq = 0
            accepted_chunks = 0
            accepted_bytes = 0
            wire_bytes = 0
            next_observation = time.monotonic() + 0.5
            pending = bytes(first)
            if len(pending) % 2:
                raise VoiceError("synthesized PCM chunk is invalid")
            eof = False
            while True:
                if cancel.is_set():
                    raise VoiceError("voice task cancelled")
                # Provider frames remain small for provider compatibility. Batch
                # locally up to the negotiated device limit, rather than paying
                # a fresh HTTP request/ACK for every small provider frame.
                while len(pending) < max_chunk and not eof:
                    if cancel.is_set():raise VoiceError("voice task cancelled")
                    if time.monotonic() >= deadline:raise VoiceError("device audio stream timed out")
                    try:
                        provider_part = next_tts_chunk()
                        if (not isinstance(provider_part, (bytes, bytearray)) or
                                len(provider_part) % 2):
                            raise VoiceError("synthesized PCM chunk is invalid")
                        pending += bytes(provider_part)
                    except StopIteration:
                        eof = True
                        self._update_metrics(generation,
                                             tts_finished_ms=max(0, int((time.monotonic() - started_at) * 1000)))
                if pending and len(pending) % 2:
                    raise VoiceError("synthesized PCM chunk is invalid")
                # Coalesce short provider fragments so each accepted ESP slot
                # carries a full chunk where possible; only one short tail remains.
                while pending and len(pending) < max_chunk and not eof:
                    if cancel.is_set():
                        raise VoiceError("voice task cancelled")
                    try:
                        extra = next_tts_chunk()
                    except StopIteration:
                        eof = True
                        self._update_metrics(
                            generation,
                            tts_finished_ms=max(0, int((time.monotonic() - started_at) * 1000)))
                        break
                    if not isinstance(extra, (bytes, bytearray)) or len(extra) % 2:
                        raise VoiceError("synthesized PCM chunk is invalid")
                    pending += bytes(extra)
                if pending:
                    if len(pending) % 2:
                        raise VoiceError("synthesized PCM chunk is invalid")
                    part, pending = pending[:max_chunk], pending[max_chunk:]
                    backpressure_deadline = min(deadline, time.monotonic() + 8.0)
                    # A full queue cannot usually free a whole PCM chunk in
                    # 50ms. Wait one chunk's playback duration before resending
                    # an explicitly rejected (never accepted) body.
                    backoff = max(0.05, min(0.2, len(part) / 32000.0))
                    while True:
                        if cancel.is_set():
                            raise VoiceError("voice task cancelled")
                        remaining = min(deadline, backpressure_deadline) - time.monotonic()
                        if remaining <= 0:
                            raise VoiceError("device audio stream backpressure timed out")
                        path = f"/voice/stream/chunk?stream_id={stream_id}&seq={seq}"
                        chunk_started = time.monotonic()
                        try:
                            code, chunk_raw = stream_request(
                                "POST", path, body=part,
                                content_type="application/octet-stream",
                                timeout=min(8.0, remaining))
                        except VoiceError as exc:
                            if (not getattr(exc, 'transport_retryable', False) or
                                    not self._reconcile_stream_chunk(
                                        stream_request, connection, stream_id,
                                        accepted_bytes + len(part), accepted_chunks + 1,
                                        cancel, generation, link_generation, deadline)):
                                raise
                            # This is a status-confirmed ACK, not a successful
                            # replay: the PCM POST above is never repeated.
                            code, chunk_raw = 200, json.dumps({
                                'ok': True, 'next_seq': seq + 1,
                                'accepted_bytes': len(part)}).encode('utf-8')
                            with self._lock:
                                reconciled = self._state['metrics'].get('chunk_ack_reconciled_count', 0)
                            self._update_metrics(generation, chunk_ack_reconciled_count=reconciled + 1)
                        response_received = time.monotonic()
                        if code == 429:
                            info = self._json_response(200, chunk_raw)
                            retry_seq = info.get("next_seq")
                            if (info.get("error") != "stream_backpressure" or
                                    (retry_seq is not None and
                                     (isinstance(retry_seq, bool) or
                                      not isinstance(retry_seq, int) or retry_seq != seq))):
                                raise VoiceError("device audio stream response was ambiguous")
                            with self._lock:
                                prior = (self._state.get("metrics") or {}).get("backpressure_retries", 0)
                            self._update_metrics(generation, backpressure_retries=prior + 1)
                            time.sleep(min(backoff, remaining))
                            backoff = min(0.3, backoff * 2)
                            continue
                        ack = self._json_response(code, chunk_raw)
                        ack_seq = ack.get("next_seq")
                        accepted = ack.get("accepted_bytes")
                        if code != 200:
                            ack_failure = "http"
                        elif ack.get("ok") is not True:
                            ack_failure = "ok"
                        elif (isinstance(ack_seq, bool) or not isinstance(ack_seq, int)
                              or ack_seq != seq + 1):
                            ack_failure = "sequence"
                        elif (isinstance(accepted, bool) or not isinstance(accepted, int)
                              or accepted != len(part)):
                            ack_failure = "accepted_bytes"
                        else:
                            ack_failure = None
                        if ack_failure is not None:
                            safe_status = (code if isinstance(code, int) and
                                           not isinstance(code, bool) and 100 <= code <= 599
                                           else None)
                            safe_ack_seq = (ack_seq if isinstance(ack_seq, int) and
                                            not isinstance(ack_seq, bool) else None)
                            safe_accepted = (accepted if isinstance(accepted, int) and
                                             not isinstance(accepted, bool) else None)
                            # ESP errors are fixed identifiers. Retain only this
                            # allowlist so an HTTP failure can distinguish route
                            # validation from async body-receive failure without
                            # exposing arbitrary response text or request data.
                            if not chunk_raw:
                                response_kind = "empty"
                                error_payload = {}
                            else:
                                try:
                                    error_payload = json.loads(chunk_raw.decode("utf-8"))
                                    response_kind = "json"
                                except (UnicodeDecodeError, json.JSONDecodeError):
                                    error_payload = {}
                                    response_kind = "non_json"
                            device_error = (error_payload.get("error")
                                            if isinstance(error_payload, dict) else None)
                            known_errors = {
                                "invalid_stream_query", "transfer_encoding_not_allowed",
                                "invalid_pcm_length", "invalid_content_type",
                                "stream_state_or_sequence", "stream_unavailable",
                                "chunk_receive_failed", "busy", "invalid_end_request",
                                "stream_state", "stream_busy", "audio_begin", "cancelled",
                                "total_timeout", "idle_timeout", "slot_state", "audio_write",
                                "audio_end", "ack_send", "chunk_receive",
                            }
                            safe_device_error = (device_error if isinstance(device_error, str)
                                                 and device_error in known_errors else "other")
                            # R19-A: the firmware's chunk-receive failure now
                            # carries bounded *numbers* (seq, expected body
                            # bytes, bytes actually received, timeout count,
                            # stage, errno-ish code). Retain only integers in
                            # range -- never response text, body or PCM.
                            def bounded_count(value: Any, maximum: int) -> int | None:
                                """Non-negative bounded counter, or None."""
                                return (value if isinstance(value, int)
                                        and not isinstance(value, bool)
                                        and 0 <= value <= maximum else None)

                            def bounded_error_code(value: Any) -> int | None:
                                """Signed esp_err_t / httpd code, bounded.

                                ESP_FAIL is ``-1`` and ESP_ERR_TIMEOUT is ``263``:
                                rejecting negatives would throw away exactly the
                                code needed to tell them apart. Only bools,
                                strings and out-of-range values are rejected.
                                """
                                return (value if isinstance(value, int)
                                        and not isinstance(value, bool)
                                        and -65536 <= value <= 65535 else None)

                            rx_metrics = {}
                            if (isinstance(error_payload, dict)
                                    and safe_device_error == "chunk_receive_failed"):
                                # R2-2: attach diagnostics only when this really
                                # is the known chunk-receive failure of *this*
                                # chunk (same seq, same expected length), never
                                # numbers belonging to another request.
                                rx_seq = bounded_count(error_payload.get("seq"), 1 << 20)
                                rx_expected = bounded_count(
                                    error_payload.get("expected_bytes"), MAX_PCM_BYTES)
                                if rx_seq == seq and rx_expected == len(part):
                                    rx_metrics = {
                                        "chunk_rx_seq": rx_seq,
                                        "chunk_rx_expected_bytes": rx_expected,
                                        "chunk_rx_received_bytes": bounded_count(
                                            error_payload.get("received_bytes"),
                                            MAX_PCM_BYTES),
                                        "chunk_rx_timeouts": bounded_count(
                                            error_payload.get("timeouts"), 1 << 16),
                                        "chunk_rx_stage": bounded_count(
                                            error_payload.get("stage"), 8),
                                        "chunk_rx_err": bounded_error_code(
                                            error_payload.get("err")),
                                    }
                            self._update_metrics(
                                generation,
                                **rx_metrics,
                                chunk_ack_failure=ack_failure,
                                chunk_ack_http_status=safe_status,
                                chunk_ack_seq=seq,
                                chunk_ack_expected_next_seq=seq + 1,
                                chunk_ack_actual_next_seq=safe_ack_seq,
                                chunk_ack_expected_accepted_bytes=len(part),
                                chunk_ack_actual_accepted_bytes=safe_accepted,
                                chunk_ack_error_code=safe_device_error,
                                chunk_ack_response_kind=response_kind,
                                chunk_ack_acked_chunks=accepted_chunks)
                            # One bounded, best-effort status read helps tell a
                            # request rejection from a stream that failed after
                            # accepting earlier chunks. Never attach status from
                            # another stream or retain arbitrary firmware text.
                            try:
                                if cancel.is_set() or generation != self._generation:
                                    raise _RuntimeTurnCancelled("voice task cancelled")
                                current_connection = self._connection(link_generation)
                                if current_connection != connection:
                                    raise _RuntimeTurnCancelled("device connection changed")
                                status_code, status_raw = stream_request(
                                    "GET", "/voice/status", timeout=2.0)
                                status = self._json_response(status_code, status_raw)
                                if (not cancel.is_set() and generation == self._generation and
                                        self._connection(link_generation) == connection and
                                        status_code == 200 and status.get("ok") is True and
                                        status.get("stream_id") == stream_id):
                                    stream_error = status.get("stream_error")
                                    stream_error = (
                                        stream_error if isinstance(stream_error, str) and
                                        stream_error in known_errors else
                                        (None if stream_error is None else "other"))
                                    phase = status.get("phase")
                                    phase = (phase if isinstance(phase, str) and phase in {
                                        "idle", "stream_wait", "stream_playing", "draining",
                                        "cancelling"} else "other")
                                    bounded = {}
                                    for source, target, maximum in (
                                            ("received_bytes", "chunk_ack_status_received_bytes", MAX_PCM_BYTES),
                                            ("played_bytes", "chunk_ack_status_played_bytes", MAX_PCM_BYTES),
                                            ("received_chunks", "chunk_ack_status_received_chunks", MAX_PCM_BYTES // 2),
                                            ("queue_depth", "chunk_ack_status_queue_depth", 33),
                                            ("pending_bytes", "chunk_ack_status_pending_bytes", MAX_PCM_BYTES),
                                            ("underrun_count", "chunk_ack_status_underrun_count", MAX_PCM_BYTES // 2)):
                                        value = status.get(source)
                                        if (isinstance(value, int) and not isinstance(value, bool)
                                                and 0 <= value <= maximum):
                                            bounded[target] = value
                                    if isinstance(status.get("busy"), bool):
                                        bounded["chunk_ack_status_busy"] = status["busy"]
                                    bounded["chunk_ack_status_stream_error"] = stream_error
                                    bounded["chunk_ack_status_phase"] = phase
                                    self._update_metrics(generation, **bounded)
                            except Exception:
                                pass
                            raise VoiceError("device audio stream acknowledgement failed")
                        now = response_received
                        roundtrip_ms = max(0, int((response_received - chunk_started) * 1000))
                        with self._lock:
                            prior = (self._state.get("metrics") or {}).get(
                                "max_chunk_roundtrip_ms", 0)
                            roundtrip_total = (self._state.get("metrics") or {}).get(
                                "chunk_roundtrip_total_ms", 0)
                        self._update_metrics(generation,
                                             max_chunk_roundtrip_ms=max(prior, roundtrip_ms),
                                             chunk_roundtrip_total_ms=roundtrip_total + roundtrip_ms)
                        if roundtrip_ms >= 250:
                            with self._lock:
                                slow = list((self._state.get('metrics') or {}).get('slow_chunk_requests', []))
                            slow.append({'seq': seq, 'roundtrip_ms': roundtrip_ms,
                                         'acked_before_bytes': accepted_bytes})
                            self._update_metrics(generation, slow_chunk_requests=slow[-16:])
                        accepted_chunks += 1
                        seq += 1
                        # Count acknowledged bytes only; retries do not advance metrics.
                        accepted_bytes += len(part)
                        wire_bytes += len(part) // 2 if use_mulaw else len(part)
                        self._update_metrics(generation, sent_audio_bytes=accepted_bytes,
                                             sent_audio_chunks=accepted_chunks,
                                             sent_wire_audio_bytes=wire_bytes)
                        if accepted_chunks == 1:
                            self._update_metrics(generation,
                                                 first_audio_ms=max(0, int((now - started_at) * 1000)))
                        if not eof and accepted_chunks >= 2 and now >= next_observation:
                            if self._sample_stream_status(stream_id, generation, stream_request):
                                next_observation = float("inf")
                            else:
                                next_observation = now + 0.5
                        break
                    continue
                if eof:
                    break

            if cancel.is_set():
                raise VoiceError("voice task cancelled")
            # Match radio scheduling tolerance used by the firmware receiver.
            # These requests remain inside the existing whole-stream deadline.
            end_retry_deadline = min(deadline, time.monotonic() + 6.0)
            while True:
                if cancel.is_set():
                    raise VoiceError("voice task cancelled")
                remaining = end_retry_deadline - time.monotonic()
                if remaining <= 0:
                    raise VoiceError("device audio stream end timed out")
                end_code, end_raw = stream_request(
                    "POST", f"/voice/stream/end?stream_id={stream_id}",
                    timeout=min(6.0, remaining))
                if end_code == 503:
                    try:
                        retry_info = json.loads(end_raw.decode("utf-8")) if end_raw else {}
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        retry_info = {}
                    if (isinstance(retry_info, dict) and retry_info.get("ok") is False and
                            retry_info.get("error") == "stream_busy"):
                        remaining = end_retry_deadline - time.monotonic()
                        if remaining <= 0:
                            raise VoiceError("device audio stream end timed out")
                        time.sleep(min(0.05, remaining))
                        continue
                    raise VoiceError("device audio stream did not finish cleanly")
                ended = self._json_response(end_code, end_raw)
                if (end_code != 200 or ended.get("ok") is not True or
                        ended.get("phase") != "draining"):
                    raise VoiceError("device audio stream did not finish cleanly")
                break
            while time.monotonic() < deadline:
                if cancel.is_set():
                    raise VoiceError("voice task cancelled")
                remaining = deadline - time.monotonic()
                status_code, status_raw = stream_request(
                    "GET", "/voice/status", timeout=min(6.0, remaining))
                status = self._json_response(status_code, status_raw)
                if status_code != 200 or status.get("ok") is not True:
                    raise VoiceError("device audio stream status request failed")
                status_metrics = {}
                for source, target in (("underrun_count", "device_underrun_count"),
                                       ("queue_depth", "device_queue_depth"),
                                       ("pending_bytes", "device_pending_bytes"),
                                       ("buffered_bytes", "device_buffered_bytes")):
                    value = status.get(source)
                    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                        status_metrics[target] = value
                if status_metrics:
                    self._update_metrics(generation, **status_metrics)
                first_play = status.get('first_play_ms')
                if (status.get('stream_id') == stream_id and isinstance(first_play, int) and
                        not isinstance(first_play, bool) and 0 <= first_play <= 120000):
                    self._update_metrics(generation, device_first_play_ms=first_play)
                reported_id = status.get("stream_id")
                stream_error = status.get("stream_error")
                received = status.get("received_bytes")
                played = status.get("played_bytes")
                received_chunks = status.get("received_chunks")
                if (reported_id != stream_id or stream_error not in (None, False, "") or
                        not isinstance(status.get("busy"), bool) or
                        status.get("producer_done") is not True or
                        isinstance(received, bool) or not isinstance(received, int) or
                        received != accepted_bytes or
                        isinstance(played, bool) or not isinstance(played, int) or
                        not 0 <= played <= received or received > MAX_PCM_BYTES or
                        isinstance(received_chunks, bool) or not isinstance(received_chunks, int) or
                        received_chunks != accepted_chunks):
                    raise VoiceError("device audio stream status is invalid")
                self._update_metrics(generation, played_audio_bytes=played)
                if status.get("busy") is False:
                    if played != received:
                        raise VoiceError("device audio playback ended early")
                    stream_finished = True
                    with self._lock:
                        self._device_maybe_busy = False
                    return
                time.sleep(min(0.1, max(0.0, deadline - time.monotonic())))
            raise VoiceError("device audio playback timed out")
        finally:
            try:
                iterator.close()
            except Exception:
                pass
            if stream_http is not None:
                stream_http.close()
            if start_attempted and not stream_finished and not start_rejected_busy_only:
                self._cancel_stream(connection)

    def _wait_reply_result(self, turn_id: str, cancel: threading.Event) -> tuple[str, str]:
        deadline = time.monotonic() + 120.0
        while time.monotonic() < deadline:
            if cancel.is_set():
                raise VoiceError("voice task cancelled")
            try:
                item = self._events.get(timeout=0.2)
                event_turn, reply = item[:2]
                speech_mode = item[2] if len(item) > 2 else "speech"
                event_kind = item[3] if len(item) > 3 else "reply.done"
            except queue.Empty:
                if cancel.is_set():
                    raise VoiceError("voice task cancelled")
                continue
            if event_turn == turn_id:
                if event_kind == "turn.error":
                    raise VoiceError("runtime turn failed")
                if event_kind == "turn.cancelled":
                    raise _RuntimeTurnCancelled("runtime turn cancelled")
                if reply.strip():
                    return reply.strip(), speech_mode
                raise VoiceError("runtime returned an empty reply")
        if cancel.is_set():
            raise VoiceError("voice task cancelled")
        raise VoiceError("runtime reply timed out")

    def _wait_reply(self, turn_id: str, cancel: threading.Event) -> str:
        """Compatibility helper for callers that only need reply text."""
        return self._wait_reply_result(turn_id, cancel)[0]

    @staticmethod
    def _is_exact_exit(text: str) -> bool:
        normalized = re.sub(r"[。！？.!?]+$", "", text.strip()).strip()
        return normalized in EXIT_PHRASES

    def _voice_turn(self, pcm: bytes, task: dict, link_generation: int) -> bool:
        generation, cancel = task["generation"], task["cancel"]
        asr_started = time.perf_counter()
        self._set(generation, "recognizing")
        on_delta = lambda value: self._set(generation, "recognizing", transcript=value)
        realtime = task.pop("realtime_asr", None)
        if realtime is not None:
            try:
                self._connection(link_generation)
                transcript = realtime.finish()
                self._connection(link_generation)
                if generation != self._generation or not self._session.is_current(task["session_epoch"]):
                    raise VoiceError("voice task cancelled")
                self._update_metrics(generation, **realtime.metrics)
            finally:
                realtime.close()
        elif hasattr(self.asr, "stream_transcribe"):
            transcript = self.asr.stream_transcribe(pcm, sample_rate=16000,
                cancel_event=cancel, on_delta=on_delta)
        else:
            transcript = self.asr(pcm, sample_rate=16000, cancel_event=cancel)
        if cancel.is_set(): raise VoiceError("voice task cancelled")
        asr_ms = round((time.perf_counter() - asr_started) * 1000, 2)
        self._update_metrics(generation, asr_ms=asr_ms)
        transcript = transcript.strip()[:4000]
        if not transcript: raise _NoSpeechRecognized("no speech was recognized")
        self._set(generation, "recognizing", transcript=transcript)
        capture_meta = task.pop("capture_meta", {})
        history_capture_id = capture_meta.get("capture_id") or uuid.uuid4().hex
        task["history_capture_id"] = history_capture_id
        self._history_event(task, capture_id=history_capture_id,
                            transcript_chars=len(transcript), capture_bytes=len(pcm),
                            capture=capture_meta)
        if task["mode"] == "asr":
            self._set(generation, "done", transcript=transcript, error=None)
            return False
        return self._conversation_turn(transcript, task, link_generation, asr_ms=asr_ms)

    def _conversation_turn(self, transcript, task, link_generation, *, asr_ms=0, source='voice'):
        """Normal runtime/cloud/tools/playback path, shared by speech and events."""
        generation, cancel = task['generation'], task['cancel']
        history_capture_id = task.get('history_capture_id') or uuid.uuid4().hex
        # Spoken conversation exits go through the LLM decision and its exact
        # turn/epoch receipt. The device button and explicit stop API still cancel.
        if cancel.is_set() or generation != self._generation: raise VoiceError("voice task cancelled")
        self._set(generation, "thinking")
        turn_id = self.runtime.submit(transcript, source=source)
        task["pending_delivery_id"] = turn_id
        with self._lock:
            stale = generation != self._generation
            if not stale: self._active_turn = turn_id
        if stale:
            try: self.runtime.cancel(turn_id)
            except Exception: pass
            raise VoiceError("voice task cancelled")
        reply_wait_started = time.perf_counter()
        text, speech_mode = self._wait_reply_result(turn_id, cancel)
        reply_wait_ms = round((time.perf_counter() - reply_wait_started) * 1000, 2)
        self._update_metrics(generation, reply_wait_ms=reply_wait_ms)
        if cancel.is_set(): raise VoiceError("voice task cancelled")
        self._set(generation, "thinking", reply=text)
        self._set(generation, "synthesizing")
        with self._lock:
            early_state = getattr(self, "_trial_speech_states", {}).get(turn_id)
        early_speech = bool(early_state and early_state.get("early"))
        owner_id = (early_state.get("owner_id") if early_speech else
                    f"{task.get('job_id', 'voice')}:{generation}")
        link = getattr(self, "link", None)
        begin_owner = getattr(link, "begin_action_voice_playback", None)
        end_owner = getattr(link, "end_action_voice_playback", None)
        owner_acquired = bool(early_speech and early_state.get("owner_ok") and
                              early_state.get("link_generation") == link_generation)
        playback_complete = False
        try:
            if early_speech and not owner_acquired:
                raise VoiceError("early voice owner was not acquired")
            if not early_speech and callable(begin_owner):
                owner_acquired = bool(begin_owner(turn_id, owner_id, link_generation))
                if not owner_acquired:
                    raise VoiceError("device action and voice ownership could not be acquired")
                if not self._extend_long_speech_owner(
                        turn_id, owner_id, link_generation, text, speech_mode):
                    raise VoiceError("long speech ownership could not be acquired")
            self._stream_play(text, cancel, generation, link_generation, speech_mode=speech_mode)
            playback = self._playback_metrics(generation)
            sent = playback.get("sent_audio_bytes")
            played = playback.get("played_audio_bytes")
            playback_complete = (isinstance(sent, int) and not isinstance(sent, bool) and sent > 0 and
                                 isinstance(played, int) and not isinstance(played, bool) and played == sent and
                                 not cancel.is_set())
        finally:
            if owner_acquired and callable(end_owner):
                try:
                    end_owner(turn_id, owner_id, link_generation, playback_complete)
                except Exception:
                    pass
            if early_speech:
                self._finish_trial_speech(turn_id, playback_complete)
        if early_speech:
            if not self.wait_for_trial_speech(turn_id, "terminal", cancel, 15.0):
                if not cancel.is_set() and self.runtime is not None:
                    try: self.runtime.cancel(turn_id)
                    except Exception: pass
                raise VoiceError("trial action terminal timed out")
        if task.get("session_epoch") is not None:
            self._session.played(task["session_epoch"])
        playback = self._playback_metrics(generation)
        first_audio_ms = playback.get("first_audio_ms")
        if isinstance(first_audio_ms, (int, float)) and not isinstance(first_audio_ms, bool):
            self._update_metrics(generation, first_audio_from_asr_ms=
                                 round(asr_ms + reply_wait_ms + float(first_audio_ms), 2))
            playback = self._playback_metrics(generation)
        sent = playback.get("sent_audio_bytes")
        played = playback.get("played_audio_bytes")
        if (isinstance(sent, int) and not isinstance(sent, bool) and sent > 0 and
                isinstance(played, int) and not isinstance(played, bool) and played == sent and
                not cancel.is_set() and self._idle_coordinator is not None):
            self._idle_coordinator.voice_played(turn_id)
            task["pending_delivery_id"] = None
        else:
            if self._idle_coordinator is not None:
                self._idle_coordinator.voice_failed(turn_id)
            task["pending_delivery_id"] = None
        task["completed_turn_id"] = turn_id
        self._history_event(task, capture_id=history_capture_id, turn_id=turn_id,
                            playback_complete=True,
                            playback_metrics=playback)
        with self._lock:
            if self._active_turn == turn_id:
                self._active_turn = None
                self._last_completed_turn_id = turn_id
        return False

    def _wait_for_action_handoff(self, task: dict, cancel: threading.Event,
                                 link_generation: int) -> str:
        """Give a confirmed pending action time to settle before voice recaptures."""
        wait = getattr(self.link, "wait_for_action_handoff", None)
        try:
            if not callable(wait):
                result = "unavailable"
            else:
                kwargs = {"timeout": ACTION_HANDOFF_TIMEOUT_SECONDS}
                try:
                    params = inspect.signature(wait).parameters.values()
                    supports_turn_id = any(
                        parameter.name == "turn_id" or
                        parameter.kind == inspect.Parameter.VAR_KEYWORD
                        for parameter in params
                    )
                except (TypeError, ValueError):
                    supports_turn_id = False
                if supports_turn_id and isinstance(task.get("completed_turn_id"), str):
                    kwargs["turn_id"] = task["completed_turn_id"]
                result = wait(cancel, link_generation, **kwargs)
        except Exception:
            result = "error"
        allowed = {"no_pending", "completed", "dropped", "timeout", "cancelled", "disconnected"}
        if result not in allowed:
            result = "invalid_result"
        capture_id = task.get("history_capture_id")
        self._history_event(
            task,
            capture_id=capture_id,
            turn_id=task.get("completed_turn_id"),
            action_handoff_status=result,
        )
        if result in ("timeout", "disconnected", "unavailable", "error", "invalid_result"):
            self._session.invalidate("action_handoff_" + result)
        return result

    def _history_event(self, task: dict, **fields: Any) -> None:
        row = {"at": round(time.time(), 3), "job_id": task.get("job_id"), **fields}
        with self._lock:
            capture_id = fields.get("capture_id")
            if isinstance(capture_id, str):
                for prior in reversed(self._voice_history):
                    if prior.get("capture_id") != capture_id:
                        continue
                    # A completed turn's receipt is immutable history: a later
                    # failure of *another* capture must never rewrite it.
                    if (prior.get("playback_complete") is True
                            and fields.get("playback_complete") is False):
                        break
                    prior.update(fields)
                    prior["updated_at"] = row["at"]
                    return
            self._voice_history.append(row)

    def _do_task(self, task: dict) -> None:
        generation, cancel = task["generation"], task["cancel"]
        identity = task.get("link_identity")
        identity = identity if self._valid_identity(identity) else None
        try:
            # First I/O of the task carries the identity admitted at enqueue time:
            # a wake admitted on gen 7 can never record on gen 8.
            link_generation = self._call_connection(
                identity[1] if identity else None,
                expected_token=identity[0] if identity else None)["connection_generation"]
            with self._lock:
                self._active_link_generation = link_generation
                self._active_token = identity[0] if identity else None
            if task["kind"] == "speak":
                self._set(generation, "synthesizing")
                self._stream_play(task["text"], cancel, generation, link_generation)
                self._set(generation, "done", error=None)
                return
            if task["kind"] != "session":
                self._reset_turn_metrics(generation)
                self._set(generation, "recording")
                pcm = self._capture(task["duration_ms"], cancel, link_generation, generation)
                self._voice_turn(pcm, task, link_generation)
                return
            session_epoch = task["session_epoch"]
            self._maybe_run_notification(task, link_generation)
            auto_capable = "auto_capture" in (self.link.status().get("device", {}).get("capabilities") or [])
            endpoint_status = self._endpoint_detector.status() if self._endpoint_detector is not None else {}
            detector_ready = bool(endpoint_status.get("enabled") and
                                   (endpoint_status.get("ready") or endpoint_status.get("backend") in
                                    ("silero_vad", "energy_fallback")))
            conversation_cfg = (self._config.get("speech") or {}).get("conversation", {})
            followups_enabled = not (isinstance(conversation_cfg, dict) and conversation_cfg.get("enabled") is False)
            continuous = auto_capable and detector_ready and followups_enabled
            if auto_capable and detector_ready and not followups_enabled:
                pcm = self._capture_auto_transcribing(cancel, link_generation, generation, session_epoch, task)
                if pcm is None:
                    self._session.invalidate("no_speech")
                    self._set(generation, "done", error=None)
                    return
                exited = self._voice_turn(pcm, task, link_generation)
                if not exited:
                    self._session.invalidate("followups_disabled")
                    self._set(generation, "done", error=None)
                return
            if not auto_capable or not detector_ready:
                # Fixed-duration one-turn fallback for legacy firmware or a
                # missing detector; never loop blind captures into ASR.
                if not self._session.begin_turn():
                    self._set(generation, "done", error=None)
                    return
                self._reset_turn_metrics(generation)
                self._set(generation, "recording")
                pcm = self._capture(task["duration_ms"], cancel, link_generation, generation)
                exited = self._voice_turn(pcm, task, link_generation)
                if not exited:
                    self._session.invalidate("auto_capture_unavailable")
                    self._set(generation, "done", error=None)
                return
            while not cancel.is_set() and self._session.is_current(session_epoch):
                self._maybe_run_notification(task, link_generation)
                enrollment_busy=self._capture_hold_for(session_epoch,link_generation) is not None
                if enrollment_busy:self._session.hold_idle(session_epoch,True)
                try:
                    self._run_enrollment_capture_hold(cancel, generation, link_generation, session_epoch)
                finally:
                    if enrollment_busy:self._session.hold_idle(session_epoch,False)
                self._run_continuous_camera_window(cancel, generation, session_epoch)
                if cancel.is_set() or not self._session.is_current(session_epoch):
                    break
                self._reset_turn_metrics(generation)
                self._set(generation, "recording")
                try:
                    pcm = self._capture_auto_transcribing(cancel, link_generation, generation, session_epoch, task)
                except _CaptureTransportError:
                    if self._recover_capture_transport(task, link_generation, session_epoch):
                        # Do not submit partial PCM or reset the two-minute idle
                        # deadline. Only a new, fully completed capture may run.
                        cancel.wait(.25)
                        continue
                    state = self._session.status()
                    if not state.get('active') and state.get('reason') == 'idle_timeout':
                        break
                    raise
                if pcm is None:
                    if not self._session.is_current(session_epoch): break
                    if self._capture_hold_for(session_epoch, link_generation) is not None:
                        continue
                    # No speech: this is the only safe window to grab one frame
                    # and, if the observation queued one, play the proactive
                    # line through this worker's serial playback ownership.
                    # A guided-enrollment prompt owns this window first: it is
                    # time-critical for the user and its completion is what
                    # opens frame sampling for the next pose.
                    self._maybe_play_enrollment_prompt(cancel, generation,
                                                       link_generation, session_epoch)
                    self._run_idle_gap(cancel, session_epoch)
                    self._maybe_play_proactive(cancel, generation, link_generation,
                                               session_epoch)
                    continue
                if cancel.is_set() or not self._session.is_current(session_epoch):
                    raise VoiceError("voice task cancelled")
                # The user spoke first: their turn wins, the proactive line dies.
                hold = self._capture_hold_for(session_epoch, link_generation)
                if hold is not None:
                    self.release_enrollment_capture_hold(hold["id"])
                self._drop_proactive("user_speech")
                self._drop_enrollment_prompt("user_speech")
                try:
                    exited = self._voice_turn(pcm, task, link_generation)
                except _NoSpeechRecognized:
                    # VAD can accept noise/breathing that ASR cannot transcribe.
                    # Only this automatic follow-up loop may retry an empty
                    # successful result; transport/provider errors still fail.
                    if (cancel.is_set() or generation != self._generation or
                            not self._session.is_current(session_epoch)):
                        raise VoiceError("voice task cancelled")
                    self._connection(link_generation)
                    capture_meta = task.pop("capture_meta", {}) or {}
                    capture_id = capture_meta.get("capture_id") or uuid.uuid4().hex
                    self._history_event(task, capture_id=capture_id,
                                        capture_bytes=len(pcm), transcript_chars=0,
                                        capture_reason="asr_empty", recoverable=True,
                                        capture=capture_meta)
                    self._session.release_turn(session_epoch)
                    self._set(generation, "recording", transcript="", reply="", error=None)
                    cancel.wait(0.1)
                    continue
                except VoiceError as exc:
                    operation = getattr(exc, 'operation', None)
                    if (not getattr(exc, 'transport_retryable', False) or
                            operation not in ('chunk', 'end', 'status') or
                            not self._recover_capture_transport(
                                task, link_generation, session_epoch,
                                playback_operation=operation)):
                        raise
                    # The reply failed: never repeat its dialogue/tool actions.
                    # Release only this turn, then accept a fresh user utterance.
                    pending_delivery = task.pop('pending_delivery_id', None)
                    if pending_delivery and self._idle_coordinator is not None:
                        self._idle_coordinator.voice_failed(pending_delivery)
                    with self._lock:
                        failed_turn = self._active_turn
                        self._active_turn = None
                    if failed_turn and self.runtime is not None:
                        try:self.runtime.cancel(failed_turn)
                        except Exception:pass
                    cancel.wait(.1)
                    continue
                if exited: break
                # Program feedback may have been admitted behind this exact
                # completed turn. Drain it before the next capture, on this
                # same worker and through the normal device ACK path.
                self._maybe_play_enrollment_prompt(
                    cancel, generation, link_generation, session_epoch)
                handoff = self._wait_for_action_handoff(task, cancel, link_generation)
                if handoff not in ("no_pending", "completed", "dropped"):
                    break
            if cancel.is_set(): raise VoiceError("voice task cancelled")
            if generation == self._generation and self._state.get("phase") not in ("done", "error"):
                self._set(generation, "done", error=None)
        except Exception as exc:
            failure_phase = self._state.get("phase")
            failed_turn_id = task.get("pending_delivery_id")
            if failed_turn_id and self._idle_coordinator is not None:
                self._idle_coordinator.voice_failed(failed_turn_id)
            frames = traceback.extract_tb(exc.__traceback__)
            failure_location = None
            if frames:
                frame = frames[-1]
                failure_location = {"file": frame.filename.rsplit("/", 1)[-1],
                                    "line": frame.lineno, "function": frame.name[:80]}
            runtime_cancelled = isinstance(exc, _RuntimeTurnCancelled)
            task_cancelled = (cancel.is_set() or runtime_cancelled or
                              isinstance(exc, MiMoError) and "cancelled" in str(exc))
            if task_cancelled:
                self._set(generation, "cancelled", error=None)
            elif isinstance(exc, VoiceError):
                self._set(generation, "error", error=str(exc)[:120])
            elif isinstance(exc, MiMoError):
                self._set(generation, "error", error="speech service request failed")
            else:
                self._set(generation, "error", error="voice task failed")
            if not cancel.is_set() and task.get("kind") == "session":
                capture_meta = task.pop("capture_meta", {}) or {}
                capture_state = task.get("capture") or {}
                # Only *this* capture's identity may be cited. Falling back to
                # task["history_capture_id"] here is what rewrote the previous
                # turn's receipt (R19-D): a brand new capture id is honest.
                capture_id = (capture_state.get("capture_id")
                              if isinstance(capture_state.get("capture_id"), str)
                              else None) or (
                    capture_meta.get("capture_id")
                    if isinstance(capture_meta.get("capture_id"), str) else None
                ) or uuid.uuid4().hex
                capture_record = dict(capture_meta) or dict(capture_state)
                capture_record.setdefault(
                    "capture_bytes",
                    capture_state.get("capture_bytes") if isinstance(
                        capture_state.get("capture_bytes"), int) else 0)
                self._history_event(task, capture_id=capture_id,
                                    turn_id=failed_turn_id, capture=capture_record,
                                    capture_bytes=capture_record.get("capture_bytes"),
                                    failure_phase=failure_phase, playback_complete=False,
                                    error_class=type(exc).__name__[:60],
                                    failure_location=failure_location,
                                    failure_operation=getattr(exc, "operation", None),
                                    playback_metrics=self._playback_metrics(generation))
            self._drop_proactive("task_end")
            self._drop_enrollment_prompt("task_end")
            task_session_epoch = task.get("session_epoch")
            if task_session_epoch is not None:
                # Late cleanup is scoped to the task's own session generation.
                if runtime_cancelled:
                    if self._session_invalidate_if_current(task_session_epoch, "runtime_stop"):
                        with self._lock:
                            self._session_epoch = None
                            self._session_link = None
                elif not task_cancelled:
                    if self._session_invalidate_if_current(task_session_epoch, "turn_failed"):
                        with self._lock:
                            self._session_epoch = None
                            self._session_link = None
        finally:
            realtime = task.pop("realtime_asr", None)
            if realtime is not None:
                realtime.close()
            if task.get('session_epoch') is not None:
                self._drop_notification(task['session_epoch'])
            with self._lock:
                hold = getattr(self, "_enrollment_capture_hold", None)
                if hold is not None and hold["epoch"] == task.get("session_epoch"):
                    self.release_enrollment_capture_hold(hold["id"])
            with self._lock:
                if self._cancel is cancel:
                    self._cancel = None
                    self._active_turn = None
                    self._active_link_generation = None
                    self._active_token = None

    def _run(self) -> None:
        while not self._closed.is_set():
            with self._lock:
                try:
                    task = self._jobs.get_nowait()
                    self._worker_running = True
                except queue.Empty:
                    task = None
            if task is None:
                self._closed.wait(0.05)
                continue
            self._do_task(task)
            with self._lock:
                self._worker_running = False
                if self._jobs.empty():
                    self._task_done.set()
                    if self._state.get("phase") == "cancelled":
                        self._state["busy"] = False
            if self._idle_coordinator is not None:
                self._idle_coordinator.notify_state("voice_session_ended")

    def stop(self, timeout: float = 4.0) -> bool:
        self._drop_notification()
        self._session.invalidate("stopped")
        self._session_epoch = None
        self._session_link = None
        self._drop_enrollment_prompt("stopped")
        deadline = time.monotonic() + max(0.0, timeout)
        with self._lock:
            self._generation += 1
            generation = self._generation
            cancel = self._cancel
            turn_id = self._active_turn
            if cancel is not None:
                cancel.set()
            while True:
                try:
                    self._jobs.get_nowait()
                except queue.Empty:
                    break
            if not self._worker_running:
                self._task_done.set()
            self._state.update(phase="cancelled", busy=not self._task_done.is_set(), error=None)
        if turn_id and self.runtime is not None:
            try:
                self.runtime.cancel(turn_id)
            except Exception:
                pass
        # No voice endpoint exists on devices without the capability. Otherwise
        # always confirm stop, including idle state, before entering a new mode.
        if not self._capability(self.link.status()):
            done = self._task_done.wait(timeout)
            with self._lock:
                if generation == self._generation and done: self._state["busy"] = False
                device_idle = not self._device_maybe_busy
            if done and self._idle_coordinator is not None:
                self._idle_coordinator.notify_state("voice_session_ended")
            return done and device_idle
        remaining = max(0.0, deadline - time.monotonic())
        confirmed = self._stop_device_confirmed(remaining) if remaining > 0 else False
        done = self._task_done.wait(max(0.0, deadline - time.monotonic()))
        with self._lock:
            if generation == self._generation and done: self._state["busy"] = False
        if done and self._idle_coordinator is not None:
            self._idle_coordinator.notify_state("voice_session_ended")
        return confirmed and done

    def block_and_cancel(self, timeout: float = 4.0) -> bool:
        with self._lock:
            self._exclusive = True
        return self.stop(timeout=timeout)

    def unblock(self) -> None:
        with self._lock:
            if not self._closed.is_set():
                self._exclusive = False

    def close(self) -> None:
        with self._lock:
            if self._closing.is_set() or self._closed.is_set():
                return
            self._closing.set()
            self._exclusive = True
        if self.runtime is not None:
            try:
                self.runtime.remove_event_listener(self.on_runtime_event)
            except Exception:
                pass
        self.stop(timeout=2.0)
        self._closed.set()
        if self._worker.is_alive():
            self._worker.join(timeout=2.0)
        if self._control_worker.is_alive():
            self._control_worker.join(timeout=1.0)
        if self._volume_worker.is_alive():
            self._volume_worker.join(timeout=1.0)
