"""Start the isolated, no-memory conversational trial using existing transports."""
from __future__ import annotations

import argparse
import base64
import json
import logging
import os
import signal
import time
import threading
from pathlib import Path

from agent_decider import AgentDecider, DecisionPolicy, TurnToken
from app_runtime import AppRuntime
from device_camera import DeviceCamera
from device_link import DeviceLink
from idle_observer import IdleObserver, ObservationPolicy, adapt_camera_frame, build_questions as build_observation_questions
from device_voice import DeviceVoice
from proxy_env import configure_direct_network_env
from rtc_camera import RtcCameraReceiver, TrialCamera
from trial_pipeline import TrialApiRouter, TrialPipeline, TrialRequestHandlerMixin
from trial_persona import TrialPersonaService
from wake_rtc_session import WakeRtcSessionCoordinator
from ui_server import UiRequestHandler, make_server


class TrialRequestHandler(TrialRequestHandlerMixin, UiRequestHandler):
    router = TrialApiRouter()


def _bind_trial_sources(pipeline: TrialPipeline, device_link: DeviceLink,
                        camera: TrialCamera, voice: DeviceVoice) -> None:
    """Bind the complete trial source set once, including wake-session state."""
    pipeline.bind_sources(device_link=device_link, camera=camera, voice=voice)


class BudgetedClefAdapter:
    """Typed decision adapter whose transport timeout is the *remaining* budget.

    The production ``CloudflareClefAdapter`` fixes its network timeout at
    construction time, so this thin wrapper builds one inner call per decision
    with exactly the caller's remaining budget (>= 0.5 s, the library's floor).
    The token is read through a provider closure: it never enters the process
    environment, never reaches a face subprocess, and never appears in state.
    """

    def __init__(self, account_id: str, token_provider: Any,
                 inner_factory: Any = None) -> None:
        self._account_id = account_id
        self._token_provider = token_provider
        self._inner_factory = inner_factory

    def decide(self, state: Any, questions: Any, *, images: Any = None,
               timeout: float | None = None) -> Any:
        budget = 8.0
        if isinstance(timeout, (int, float)) and not isinstance(timeout, bool):
            # 0.05 s floor (the adapter's own minimum) so small remaining
            # budgets are honoured as transport timeouts.
            budget = max(0.05, min(30.0, float(timeout)))
        if self._inner_factory is not None:
            inner = self._inner_factory(budget)
        else:
            from decision_cloudflare import CloudflareClefAdapter
            inner = CloudflareClefAdapter(self._account_id, timeout_sec=budget,
                                          token_provider=self._token_provider)
        normalized_images = images
        if isinstance(images, (list, tuple)):
            normalized_images = [
                {
                    "content_type": "image/jpeg",
                    "base64": base64.b64encode(bytes(image)).decode("ascii"),
                }
                if isinstance(image, (bytes, bytearray)) else image
                for image in images
            ]
        return inner.decide(state, questions, images=normalized_images)


def build_clef_adapter(timeout_sec: float, *, credential_provider: Any = None,
                       inner_factory: Any = None) -> Any:
    """Construct the typed decision adapter from internal credentials.

    Credentials come from ``windows_cloud_credentials.get_credentials`` (env or
    the Windows DPAPI store) through an injectable ``credential_provider`` so
    offline tests never touch real secrets. Missing/invalid credentials return
    ``None`` and the decider reports ``configured=False`` -- nothing is invented.
    """
    try:
        if credential_provider is None:
            from windows_cloud_credentials import get_credentials
            credential_provider = get_credentials
        credentials = credential_provider()
        account_id = getattr(credentials, "account_id", None)
        if not isinstance(account_id, str) or not account_id:
            return None
        token_provider = getattr(credentials, "token", None)
        if not isinstance(token_provider, str) or not token_provider:
            return None
        holder = credentials
        return BudgetedClefAdapter(account_id,
                                   token_provider=lambda: holder.token,
                                   inner_factory=inner_factory)
    except Exception:
        return None


def build_agent_capabilities(config: dict, *, pipeline: Any, voice: Any,
                             camera: Any, store: Any = None,
                             clock: Any = None,
                             adapter_factory: Any = None,
                             credential_provider: Any = None) -> dict:
    """Construct the stage-2 agent capabilities and wire them into the trial.

    Called from ``main`` (never at import). ``adapter_factory`` /
    ``credential_provider`` make the construction fully injectable for offline
    integration tests -- the real main path uses ``windows_cloud_credentials``
    and the Cloudflare adapter. Everything degrades to no-ops when a piece is
    missing: no credentials -> decision degrades, no camera -> the observer
    skips, no store -> the context hooks stay silent.
    """
    agent_cfg = config.get("agent") if isinstance(config.get("agent"), dict) else {}
    policy = DecisionPolicy(
        timeout_sec=float(agent_cfg.get("decision_timeout_sec", 2.5)),
        camera_threshold=float(agent_cfg.get("camera_threshold", 0.6)),
        action_threshold=float(agent_cfg.get("action_threshold", 0.6)),
        memory_threshold=float(agent_cfg.get("memory_threshold", 0.6)),
        end_threshold=float(agent_cfg.get("end_threshold", 0.75)),
    ).normalized()
    if adapter_factory is not None:
        adapter = adapter_factory(policy.timeout_sec)
    else:
        adapter = build_clef_adapter(policy.timeout_sec,
                                     credential_provider=credential_provider)
    decider = AgentDecider(adapter=adapter, policy=policy, clock=clock,
        excluded_questions=("use_camera", "face_enroll", "eye_expression", "end_session", "memory_attribution"))
    from parallel_emotion import ParallelEmotion
    from dataclasses import replace
    emotion = ParallelEmotion(adapter, replace(policy, timeout_sec=8.0), clock)
    if callable(getattr(pipeline, "bind_emotion_selector", None)):
        pipeline.bind_emotion_selector(emotion)
    observation_policy = ObservationPolicy(
        interval_sec=float(agent_cfg.get("observation_interval_sec", 10.0)),
        cooldown_sec=float(agent_cfg.get("proactive_cooldown_sec", 20.0)),
        max_frame_age_sec=float(agent_cfg.get("max_frame_age_sec", 5.0)),
        min_speak_confidence=float(agent_cfg.get("proactive_min_confidence", 0.55)),
    ).normalized()
    questions = build_observation_questions()

    frame_state = {"last_sequence": -1, "epoch": None}

    def request_frame(budget: float, *, session_epoch=None, cancel_event=None,
                      deadline=None):
        # Real camera request with a bounded wait for a *newer* frame: the
        # camera worker keeps its 0.5 s cadence; the observer keeps its own
        # 10 s decision cadence. Budget comes from the idle gap (<= 1 s).
        epoch = session_epoch
        if epoch is None or (cancel_event is not None and cancel_event.is_set()):
            return None
        if epoch != frame_state["epoch"]:
            frame_state.update(last_sequence=-1, epoch=epoch)
        local_deadline = min(time.monotonic() + max(0.05, float(budget)),
                             deadline if deadline is not None else float("inf"))
        while True:
            remaining = local_deadline - time.monotonic()
            if (remaining <= 0 or voice.current_session_epoch() != epoch
                    or (cancel_event is not None and cancel_event.is_set())):
                return None
            try:
                frame, meta = pipeline.vision_snapshot()
            except Exception:
                return None
            if frame is not None:
                sequence = getattr(frame, "sequence", None)
                if isinstance(sequence, int) and sequence > frame_state["last_sequence"]:
                    sample = adapt_camera_frame(frame, clock=clock)
                    if (sample is not None and time.monotonic() < local_deadline
                            and voice.current_session_epoch() == epoch
                            and (cancel_event is None or not cancel_event.is_set())):
                        frame_state["last_sequence"] = sequence
                        return sample
            remaining = local_deadline - time.monotonic()
            if (remaining <= 0 or voice.current_session_epoch() != epoch
                    or (cancel_event is not None and cancel_event.is_set())):
                return None
            time.sleep(min(0.05, remaining))

    def decide(question_set, frame, deadline=None, *, session_epoch=None,
               cancel_event=None):
        epoch = session_epoch
        if (epoch is None or voice.current_session_epoch() != epoch
                or (cancel_event is not None and cancel_event.is_set())):
            return None
        token = TurnToken(epoch, f"idle-{frame.sequence}")
        if (voice.current_session_epoch() != epoch
                or (cancel_event is not None and cancel_event.is_set())):
            return None
        result = decider.decide(token, "空闲观察", has_image=True,
                                images=[frame.image], questions=question_set,
                                deadline=deadline, cancel_event=cancel_event)
        if (not result.available or voice.current_session_epoch() != epoch
                or (cancel_event is not None and cancel_event.is_set())):
            return None
        return result.confidence

    def describe(frame, *, session_epoch=None, cancel_event=None, deadline=None):
        if (session_epoch is None or voice.current_session_epoch() != session_epoch
                or (cancel_event is not None and cancel_event.is_set())):
            return None
        try:
            import inspect
            callback = pipeline.describe_frame
            try:
                params = inspect.signature(callback).parameters
                any_kw = any(p.kind is inspect.Parameter.VAR_KEYWORD
                             for p in params.values())
                kwargs = {key: value for key, value in {
                    "cancel_event": cancel_event, "deadline": deadline
                }.items() if any_kw or key in params}
            except (TypeError, ValueError):
                kwargs = {"cancel_event": cancel_event}
            return callback(frame.image, **kwargs)
        except Exception:
            return None

    def speak(text: str, session_epoch: int) -> bool:
        # The epoch comes from the observation that produced the text -- never
        # a re-read "current" identity, so a stale observation can only land on
        # its own session (and is refused there if that session ended).
        ok, _reason = voice.request_proactive_speech(text,
                                                    session_epoch=session_epoch)
        return ok

    def busy() -> bool:
        # Real speech onset (pre-ASR) must preempt description immediately;
        # waiting for user_turn_active() would let a describe/tail run into the
        # user's sentence.
        try:
            if bool(voice.user_turn_active()):
                return True
        except Exception:
            return False
        onset = getattr(voice, "speech_onset_active", None)
        if callable(onset):
            try:
                return bool(onset())
            except Exception:
                return False
        return False

    def is_current(epoch: int) -> bool:
        try:
            return voice.current_session_epoch() == epoch
        except Exception:
            return False

    # The typed decision runs in the observer's single background job, so it
    # gets a real budget of its own instead of the 1 s idle-gap budget.
    def direct_reply(frame, *, session_epoch=None, cancel_event=None, deadline=None,
                     previous_utterance=None):
        if (session_epoch is None or voice.current_session_epoch()!=session_epoch or
                (cancel_event is not None and cancel_event.is_set())):return None
        result=pipeline.observe_frame(frame.image,cancel_event=cancel_event,deadline=deadline,
            previous_utterance=previous_utterance)
        if voice.current_session_epoch()!=session_epoch:return None
        return result

    observer = IdleObserver(
        request_frame=request_frame, decide=decide, describe=describe, speak=speak,
        policy=observation_policy, clock=clock, busy=busy, is_current=is_current,
        direct_reply=direct_reply,
        decision_budget_sec=max(1.5, policy.timeout_sec + 1.0))

    def on_end_suggested(decision) -> None:
        # Token fences live in the voice: a stale suggestion is dropped there.
        try:
            voice.end_session_from_model(decision.token.session_epoch,
                                         decision.token.turn_id)
        except Exception:
            pass

    pipeline.bind_decider(decider, on_end_suggested=on_end_suggested)
    routing_binder = getattr(pipeline, 'bind_program_routing', None)
    if callable(routing_binder): routing_binder('memory_search')
    pipeline.bind_session_epoch_provider(voice.current_session_epoch)

    def presence_hook():
        provider = getattr(store, "presence_summary", None)
        return provider() if callable(provider) else None

    def retrieval_hook():
        provider = getattr(store, "context_snippets", None)
        return provider() if callable(provider) else None

    pipeline.bind_context_hooks(presence=presence_hook, retrieval=retrieval_hook)

    def idle_gap_handler(budget: float, *, cancel_event=None,
                         session_epoch=None) -> None:
        epoch = session_epoch if session_epoch is not None else voice.current_session_epoch()
        if epoch is None:
            return
        # Thread the gap's remaining budget through fetch + decision; the slow
        # describe/speak tail runs in the observer's background daemon, so the
        # voice worker resumes capture promptly.
        deadline = time.monotonic() + max(0.05, float(budget))
        # The gap only samples/delivers one bounded frame; decision + describe
        # finish in the observer's single-slot background job.
        observer.tick_async(session_epoch=epoch, active=True, deadline=deadline,
                            cancel_event=cancel_event)

    # ``AgentDecider.status()["worker_busy"]`` describes whether an observation
    # decision is still in flight. Since the decision and its description now
    # run in one single-slot job, the slot stays busy until the job finishes;
    # report both so callers/ops never see "idle" while a describe is running.
    decider_status = decider.status

    def status_with_observation() -> dict:
        snapshot = decider_status()
        decider_busy = bool(snapshot.get("worker_busy"))
        snapshot["decider_worker_busy"] = decider_busy
        try:
            observation_busy = observer.busy_slot()
        except Exception:
            observation_busy = False
        snapshot["worker_busy"] = decider_busy or observation_busy
        return snapshot

    decider.status = status_with_observation

    gap_budget = float(agent_cfg.get("idle_gap_budget_sec", 1.0))
    voice.bind_idle_gap_handler(idle_gap_handler, budget_sec=gap_budget)
    from memory_search_assistant import MemorySearchAssistant, LocalTypedMemoryAdapter
    from local_assistant_extensions import LocalAssistant
    def memory_client():
        endpoint = getattr(pipeline, '_assistant_endpoint', None)
        return endpoint.client() if endpoint is not None else LocalAssistant(
            base_url=pipeline.action_base_url, model=pipeline.action_model_name)
    memory_policy = replace(policy, timeout_sec=float(agent_cfg.get("memory_search_timeout_sec", 5))).normalized()
    memory_adapter = LocalTypedMemoryAdapter(memory_client)
    memory_decider = AgentDecider(adapter=memory_adapter, policy=memory_policy, clock=clock,
                     excluded_questions=("use_camera", "face_enroll", "eye_expression", "end_session", "memory_attribution"))
    return {"memory_search": MemorySearchAssistant(memory_decider, budget_sec=memory_policy.timeout_sec), "memory_decider": memory_decider,
            "decider": decider, "observer": observer, "adapter": adapter, "emotion": emotion,
            "decider_configured": adapter is not None,
            "idle_gap_handler": idle_gap_handler}


def close_agent_capabilities(caps: Any) -> None:
    """Bounded shutdown of everything ``build_agent_capabilities`` started."""
    if not isinstance(caps, dict):
        return
    memory_decider = caps.get("memory_decider")
    if memory_decider is not None and memory_decider is not caps.get("decider"):
        try: memory_decider.close(timeout=0.2)
        except Exception: pass
    emotion = caps.get("emotion")
    if emotion is not None:
        try: emotion.close(timeout=0.2)
        except Exception: pass
    observer = caps.get("observer")
    if observer is not None:
        try:
            observer.close(timeout=0.2)
        except Exception:
            pass
    decider = caps.get("decider")
    if decider is not None:
        try:
            decider.close()
        except Exception:
            pass


def _read_config(path: Path) -> dict:
    with path.open("r", encoding="utf-8") as stream:
        config = json.load(stream)
    if not isinstance(config, dict):
        raise ValueError("config root must be an object")
    return config


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="No-memory cloud vision/local action trial")
    parser.add_argument("--config", default="config.json")
    parser.add_argument("--persona-file", default=None,
                        help="trial persona override JSON (default: persona.local.json beside config)")
    parser.add_argument("--host", default=None)
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--action-base-url", default="http://127.0.0.1:8081/v1")
    parser.add_argument("--action-model", default="xiaod-action")
    parser.add_argument("--camera-transport", choices=("http", "rtc"), default="http",
                        help="camera transport for the trial (default: authenticated HTTP JPEG)")
    parser.add_argument("--camera-rotation", choices=(0, 180), type=int, default=180,
                        help="normalize the trial camera JPEG orientation (default: 180 degrees)")
    parser.add_argument("--session-mode", choices=("continuous", "bounded"), default="continuous",
                        help="voice session lifetime for this trial (default: continuous)")
    args = parser.parse_args(argv)

    os.environ.setdefault("PYTHONUTF8", "1")
    os.environ.setdefault("PYTHONIOENCODING", "utf-8")
    configure_direct_network_env()
    config_path = Path(args.config).resolve()
    config = _read_config(config_path)
    # In-memory only: the trial decides the default mode, the config file on disk
    # is never rewritten here.
    speech_cfg = config.setdefault("speech", {})
    if isinstance(speech_cfg, dict):
        conversation_cfg = speech_cfg.setdefault("conversation", {})
        if isinstance(conversation_cfg, dict):
            conversation_cfg["session_mode"] = args.session_mode
    persona_service = TrialPersonaService.from_config(
        config, config_path.parent, local_path=args.persona_file)
    ui = config.get("ui") if isinstance(config.get("ui"), dict) else {}
    device = config.get("device") if isinstance(config.get("device"), dict) else {}
    host = str(args.host or ui.get("host") or "127.0.0.1")
    port = int(args.port if args.port is not None else ui.get("port", 8080))

    pipeline = TrialPipeline(config, action_base_url=args.action_base_url,
                             action_model_name=args.action_model)
    pipeline.bind_persona(persona_service)
    cloud_client_prepare = pipeline.prepare_cloud_client()
    runtime = AppRuntime(pipeline)
    from conversation_journal import ConversationJournal
    runtime.bind_conversation_journal(ConversationJournal())
    link = DeviceLink(runtime, host=str(device.get("host") or "0.0.0.0"),
                      port=int(device.get("port", 8765)), ws_url=device.get("ws_url"),
                      lease_ms=int(device.get("manual_lease_ms", 300)),
                      device_timeout_ms=int(device.get("device_timeout_ms", 6000)))
    voice = DeviceVoice(link, runtime, config, config_path=None)
    link.bind_voice_controller(voice)
    runtime.add_event_listener(link.on_runtime_event)
    legacy_camera = DeviceCamera(link, voice, runtime, interval_sec=0.5,
                                 accepted_dimensions=((640, 480), (160, 120)),
                                 on_frame=pipeline.on_frame, require_wake_session=True,
                                 jpeg_rotation_deg=args.camera_rotation)
    rtc_receiver = None
    if args.camera_transport == "rtc":
        rtc_receiver = RtcCameraReceiver(link, on_frame=legacy_camera.accept_rtc_frame,
                                         esp_peer_sctp_compat=True)
        link.bind_rtc_camera_receiver(rtc_receiver)
    camera = TrialCamera(link, legacy_camera, rtc_receiver,
                         transport=args.camera_transport)
    _bind_trial_sources(pipeline, link, camera, voice)
    agent_caps = build_agent_capabilities(config, pipeline=pipeline, voice=voice,
                                          camera=camera, store=None)
    wake_rtc = WakeRtcSessionCoordinator(
        voice, link, camera, rtc_receiver, pipeline, transport=args.camera_transport)
    camera.bind_wake_session_coordinator(wake_rtc)

    ctx = {
        "config": config, "runtime": runtime, "pipeline": pipeline,
        "device_link": link, "device_voice": voice, "device_camera": camera,
        "wake_rtc_session_coordinator": wake_rtc,
        "persona_service": persona_service,
        "store": None, "agent": agent_caps.get("decider"),
        "agent_observer": agent_caps.get("observer"),
        "agent_capabilities": agent_caps,
        "idle_coordinator": None,
        "builtins": {}, "config_path": None,
        "auto_shutdown_on_close": False,
    }
    server = make_server(host, port, ctx)
    server.RequestHandlerClass = TrialRequestHandler
    link.start()
    wake_rtc.start()
    print(f"trial mode={pipeline.__class__.__name__}; memory=disabled; camera={args.camera_transport}; http={host}:{port}; ws={device.get('port', 8765)}; action={args.action_model}; cloud_client={cloud_client_prepare['state']}; cloud_client_prepare_ms={cloud_client_prepare['prepare_ms']}; cloud_client_error={cloud_client_prepare['error_code'] or 'none'}", flush=True)

    stopping = threading.Event()
    def request_stop(_signum: int, _frame: object) -> None:
        stopping.set()
        threading.Thread(target=server.shutdown, daemon=True).start()
    for sig in (signal.SIGINT, getattr(signal, "SIGTERM", signal.SIGINT)):
        try:
            signal.signal(sig, request_stop)
        except (ValueError, OSError):
            pass
    try:
        server.serve_forever(poll_interval=0.25)
    finally:
        server.server_close()
        close_agent_capabilities(agent_caps)
        wake_rtc.close()
        camera.close()
        link.close()
        runtime.close(timeout=10)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
