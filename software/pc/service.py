"""Real PC service entry: construct the complete architecture and serve it.

This module is the **only** place that assembles the full host. ``run_agent
--serve`` calls :func:`main` here; the one-click launcher's ``pc_service`` child
points at exactly this entry, so the launcher never re-enters itself.

The assembly is explicit and injectable:

* production (no ``components``): imports the real modules from the deployed
  working directory -- ``TrialPipeline``, ``AppRuntime``, ``DeviceLink``,
  ``DeviceVoice``, ``DeviceCamera``/``TrialCamera``, ``WakeRtcSessionCoordinator``,
  ``TrialPersonaService``, ``ui_server.make_server``, the face worker client /
  registry, the memory backend / local maintenance / local LLM client and the
  stage-2 agent capabilities;
* tests: pass pre-built fakes through ``components`` so the *same* assembly code
  runs without ports, models, a database or a device.

The service does not download models or send model requests during assembly.
Memory defaults to a new LocalAppData namespace; ``config.memory.db_path`` is
only a legacy-path refusal reference and is never opened as the default store.
``--no-memory`` disables database creation. A configured explicit memory path
is accepted only when it is distinct from that known legacy path. Face support
without deployment configuration is reported as disabled with a reason.
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import sqlite3
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.parse import unquote, urlsplit

import agent_decider
import agent_runtime
import one_click
import host_ports
import host_wiring

__all__ = ["Service", "ServiceConfig", "build_service", "main", "parse_args"]

SERVICE_ID = "xiaod-pc-agent"
SERVICE_PROTOCOL = "xiaod.final.service/2"
DEFAULT_API_PORT = 8080
DEFAULT_DEVICE_PORT = 8765
DEFAULT_MODEL_URL = "http://127.0.0.1:8081/v1"
DEFAULT_MODEL_NAME = "xiaod-action"
MAX_CLEANUP_TIMEOUT_S = 8.0


def _load(module_name: str) -> Any:
    """Import a production module by name (lazy: tests never need it)."""
    return __import__(module_name)


@dataclass
class ServiceConfig:
    """Everything the service needs, all explicit (no hidden defaults)."""

    config_path: str = "config.json"
    project_dir: str = "."
    host: str = "127.0.0.1"
    port: int = DEFAULT_API_PORT
    device_host: str = "0.0.0.0"
    device_port: int = DEFAULT_DEVICE_PORT
    camera_transport: str = "http"
    camera_rotation: int = 180
    session_mode: str = "continuous"
    memory_mode: str = "fresh"
    enable_face: bool = True
    enable_memory: bool = True
    face_runtime_file: str | None = None
    face_db_path: str | None = None
    memory_db_path: str | None = None
    model_base_url: str = DEFAULT_MODEL_URL
    model_name: str = DEFAULT_MODEL_NAME
    action_planner_backend: str | None = None
    local_coordinated_emotion: bool = False
    web_root: str | None = None
    persona_file: str | None = None
    backup_dir: str | None = None
    auto_migrate: bool = True

    def as_dict(self) -> dict[str, Any]:
        return {
            "config_path": self.config_path,
            "project_dir": self.project_dir,
            "host": self.host,
            "port": self.port,
            "device_host": self.device_host,
            "device_port": self.device_port,
            "camera_transport": self.camera_transport,
            "camera_rotation": self.camera_rotation,
            "session_mode": self.session_mode,
            "memory_mode": self.memory_mode,
            "enable_face": self.enable_face,
            "enable_memory": self.enable_memory,
            "face_runtime_file": self.face_runtime_file,
            "face_db_path": self.face_db_path,
            "memory_db_path": self.memory_db_path,
            "model_base_url": self.model_base_url,
            "model_name": self.model_name,
            "action_planner_backend": self.action_planner_backend,
            "local_coordinated_emotion": self.local_coordinated_emotion,
            "web_root": self.web_root,
            "persona_file": self.persona_file,
            "backup_dir": self.backup_dir,
            "auto_migrate": self.auto_migrate,
        }


class Service:
    """Owns every constructed component and closes them in a fixed order."""

    def __init__(self, config: ServiceConfig) -> None:
        self.config = config
        self.objects: dict[str, Any] = {}
        self.features: dict[str, Any] = {"face": False, "memory": False,
                                         "maintenance": False}
        self.reasons: dict[str, str] = {}
        self._memory_rejection_reason: str | None = None
        self._closed = False
        self._lock = threading.RLock()

    # -------------------------------------------------------------- access

    def __getitem__(self, key: str) -> Any:
        return self.objects.get(key)

    def get(self, key: str, default: Any = None) -> Any:
        return self.objects.get(key, default)

    # --------------------------------------------------------------- build

    def build(self, components: Mapping[str, Any] | None = None,
              *, config_data: Mapping[str, Any] | None = None) -> "Service":
        given = dict(components or {})
        self._apply_deployment_overrides()
        config = _resolve_config(self.config, config_data)
        config = self._project_fresh_memory_namespace(config)
        self.objects["config"] = config
        self.objects["service_config"] = self.config

        pipeline = given.get("pipeline")
        if pipeline is None:
            pipeline = self._build_pipeline(config)
        self.objects["pipeline"] = pipeline

        persona = given.get("persona")
        if persona is not None:
            binder = getattr(pipeline, "bind_persona", None)
            if callable(binder):
                binder(persona)
            self.objects["persona"] = persona
        elif self.objects.get("persona") is None:
            self.objects["persona"] = None
        # else: keep the real provider created by _build_pipeline; overwriting
        # it with ``None`` used to disable /api/persona on the served ctx.

        app_runtime = given.get("app_runtime")
        if app_runtime is None:
            module = _load("app_runtime")
            app_runtime = module.AppRuntime(pipeline)
        self.objects["app_runtime"] = app_runtime
        if given.get("app_runtime") is None and callable(getattr(app_runtime, 'bind_conversation_journal', None)):
            journal_module = _load('conversation_journal')
            app_runtime.bind_conversation_journal(journal_module.ConversationJournal())

        link = given.get("link")
        if link is None:
            module = _load("device_link")
            device_cfg = _device_config(config)
            link = module.DeviceLink(
                app_runtime, host=str(device_cfg.get("host") or self.config.device_host),
                port=int(device_cfg.get("port", self.config.device_port)),
                ws_url=device_cfg.get("ws_url"),
                lease_ms=int(device_cfg.get("manual_lease_ms", 300)),
                device_timeout_ms=int(device_cfg.get("device_timeout_ms", 6000)))
        self.objects["link"] = link
        bridge = given.get("ble_bridge")
        if bridge is None:
            bridge = _load("ble_bridge").BleBridge(link)
        self.objects["ble_bridge"] = bridge

        face = self._build_face(given)
        self.objects.update({key: face.get(key) for key in
                             ("face_client", "face_registry", "face_presence")})
        self.features["face"] = bool(face.get("face_client"))

        voice = given.get("voice")
        if voice is None:
            module = _load("device_voice")
            voice = module.DeviceVoice(link, app_runtime, config, config_path=None)
        self.objects["voice"] = voice
        reminder_module = _load('reminders')
        import os
        reminder_path = Path(os.environ['LOCALAPPDATA']) / 'spheribot/reminders/reminders.sqlite'
        features = _load('integration_features').IntegrationFeatures()
        self.objects['integration_features'] = features
        pipeline._integration_features = features
        notification_delivery = _load('notification_delivery').NotificationDelivery(voice, features=features)
        self.objects['notification_delivery'] = notification_delivery
        reminders = reminder_module.Reminders(reminder_path, voice=voice, delivery=notification_delivery)
        self.objects['reminders'] = reminders
        pipeline.reminders = reminders
        binder = getattr(link, "bind_voice_controller", None)
        if callable(binder):
            try:
                binder(voice)
            except Exception:
                pass
        add_listener = getattr(app_runtime, "add_event_listener", None)
        on_event = getattr(link, "on_runtime_event", None)
        if callable(add_listener) and callable(on_event):
            try:
                add_listener(on_event)
            except Exception:
                pass

        wiring_holder: dict[str, Any] = {}

        def frame_sink(frame: Any) -> None:
            wiring = wiring_holder.get("wiring")
            if wiring is None:
                try:
                    pipeline.on_frame(frame)
                except Exception:
                    pass
                return
            wiring.on_camera_frame(frame)

        camera = given.get("camera")
        if camera is None:
            camera = self._build_camera(config, link, voice, app_runtime, frame_sink)
        self.objects["camera"] = camera

        wake = given.get("wake")
        if wake is None:
            module = _load("wake_rtc_session")
            wake = module.WakeRtcSessionCoordinator(
                voice, link, camera, self.objects.get("rtc_receiver"), pipeline,
                transport=self.config.camera_transport)
        self.objects["wake"] = wake
        bind_wake = getattr(camera, "bind_wake_session_coordinator", None)
        if callable(bind_wake):
            try:
                bind_wake(wake)
            except Exception:
                pass
        bind_sources = getattr(pipeline, "bind_sources", None)
        if callable(bind_sources):
            try:
                bind_sources(device_link=link, camera=camera, voice=voice)
            except Exception:
                pass

        memory = self._build_memory(given, config)
        self.objects.update(memory)
        self.features["memory"] = bool(memory.get("memory"))
        self.features["maintenance"] = bool(memory.get("maintenance"))

        caps = given.get("caps")
        if caps is None:
            caps = self._build_caps(config, pipeline, voice, camera)
        self.objects["caps"] = caps
        search_binder = getattr(memory.get("memory"), "bind_search_assistant", None)
        if callable(search_binder) and isinstance(caps, Mapping):
            search_binder(caps.get("memory_search"))

        enrollment = given.get("enrollment_factory")
        if enrollment is None:
            enrollment = self._build_enrollment_factory(face.get("face_registry"))

        head_port = given.get("head_port")
        if head_port is None and self.features["face"]:
            dispatcher = given.get("action_dispatcher")
            if dispatcher is None:
                from device_ports import DeviceLinkActionDispatcher
                dispatcher = DeviceLinkActionDispatcher(link)
            head_port = host_ports.HeadActionPort(dispatcher)
            set_owner = getattr(dispatcher, "set_owner_check", None)
            if callable(set_owner):
                set_owner(lambda token, generation: (
                    head_port.owned() == (token, generation)))
        self.objects["action_dispatcher"] = given.get("action_dispatcher")

        async_voice = given.get("async_voice")
        if async_voice is None and self.features["face"]:
            from device_ports import DeviceVoicePromptSpeaker
            async_voice = host_ports.serial_voice_from_speaker(
                DeviceVoicePromptSpeaker(voice))
        self.objects["head_port"] = head_port
        self.objects["async_voice"] = async_voice

        sink = host_ports.EnrollmentFrameSink() if head_port is not None else None
        self.objects["enrollment_frame_sink"] = sink

        resolver = given.get("identity_resolver")
        if resolver is None:
            resolver = _registry_resolver(face.get("face_registry"))
        self.objects["identity_resolver"] = resolver

        # Trusted source-row ledger: the only conversation rows the fixed
        # attribution procedure may cite are the ones this host wrote itself
        # for the same session / epoch / connection / turn. The verifier is
        # wired here -- on the real construction path -- so a fabricated or
        # foreign row id is rejected by production code, not by a test hook.
        source_ledger = given.get("source_ledger")
        if source_ledger is None:
            sources_module = _load("attribution_sources")
            store = memory.get("store")
            row_reader = None
            if store is not None and callable(getattr(store, "conversation_row", None)):
                row_reader = store.conversation_row
            source_ledger = sources_module.AttributionSourceLedger(
                row_reader=row_reader)
        self.objects["source_ledger"] = source_ledger

        attribution = given.get("attribution")
        if attribution is None:
            attribution_module = _load("person_attribution")
            registry = face.get("face_registry")
            if registry is not None:
                persons_provider = lambda: registry.list_persons()  # noqa: E731
            else:
                persons_provider = lambda: ()  # noqa: E731
            attribution = attribution_module.PersonAttribution(
                persons_provider=persons_provider,
                source_row_verifier=source_ledger.verify)
        self.objects["attribution"] = attribution

        runtime = given.get("runtime")
        if runtime is None:
            runtime = agent_runtime.AgentRuntime(
                attribution=attribution,
                face_client=face.get("face_client"),
                memory=memory.get("memory"),
                maintenance=memory.get("maintenance"),
                enrollment_factory=enrollment,
                head_port=head_port,
                async_voice=async_voice,
                enrollment_frame_sink=sink,
                presence=face.get("face_presence"),
                identity_resolver=resolver)
        self.objects["runtime"] = runtime

        conversation_log = given.get("conversation_log")
        if conversation_log is None and memory.get("store") is not None:
            from device_ports import StoreConversationLog
            conversation_log = StoreConversationLog(memory["store"])
        self.objects["conversation_log"] = conversation_log

        wiring = host_wiring.HostWiring(
            runtime=runtime, pipeline=pipeline, voice=voice, link=link,
            event_bus=app_runtime, conversation_log=conversation_log,
            source_ledger=source_ledger)
        wiring.set_face_registry(face.get("face_registry"))
        self.objects["wiring"] = wiring
        wiring_holder["wiring"] = wiring
        # Fully wired at construction time: subscriptions + pipeline hooks.
        # ``run()`` then only starts the lifecycle ticker.
        wiring.attach()
        # Production voice and console turns use one foreground tool loop.
        # The independent local action planner and all host fences remain wired.
        if (config.get("pipeline") or {}).get("unified_agent_enabled", True) is not False:
            continuous = _load('cloud_action_control').CloudActionController(pipeline, link, runtime, app_runtime=app_runtime, voice=voice)
            pipeline._continuous_actions = continuous
            self.objects['continuous_actions'] = continuous
            conversation_agent = given.get("conversation_agent")
            if conversation_agent is None:
                conversation_agent = _load("conversation_agent").ConversationAgent(
                    runtime=runtime,memory=memory.get("memory"),reminders=reminders,
                    volume=_load("volume_tools").VolumeTools(voice, self.config.config_path),
                    music=_load("music_tools").MusicTools(features=features))
            binder=getattr(pipeline,"bind_conversation_agent",None)
            if callable(binder):binder(conversation_agent)
            self.objects["conversation_agent"]=conversation_agent


        if (self.objects.get('conversation_agent') is not None and hasattr(pipeline,'action_base_url')):
            endpoint=_load('assistant_endpoint').AssistantEndpoint(pipeline,
                Path(self.config.project_dir)/'assistant_model.local.json',runtime=app_runtime,voice=voice)
            pipeline._assistant_endpoint=endpoint
            self.objects['assistant_endpoint']=endpoint
            candidates=(_load('automatic_memory').AutomaticMemory(pipeline,app_runtime,runtime,memory['memory'])
                        if memory.get('memory') is not None else
                        _load('memory_candidates').MemoryCandidates(pipeline,app_runtime,runtime))
            pipeline._automatic_memory_writer = memory.get('memory') is not None
            pipeline._memory_candidates=candidates
            self.objects['memory_candidates']=candidates

        if hasattr(pipeline,'action_base_url') and Path(self.config.config_path).is_file():
            settings=_load('runtime_settings').RuntimeSettings(self.config.config_path)
            pipeline._runtime_settings=settings
            self.objects['runtime_settings']=settings

        self.objects['device_ota']=_load('device_ota').DeviceOta(link)
        # 独立模式下设备直连云端，凭据由控制台设置页维护；密钥只落本地文件，
        # 通过设备状态帧里的指纹判断要不要重新下发。
        self.objects['cloud_endpoint']=_load('cloud_endpoint').CloudEndpoint()

        notification_delivery.controller = self.objects.get("continuous_actions")
        notifications = _load("codex_notifications").CodexNotifications(voice, delivery=notification_delivery, features=features)
        self.objects["codex_notifications"] = notifications
        pipeline._codex_notifications = notifications
        iot = _load("iot_devices").IoTDevices(
            Path(os.environ['LOCALAPPDATA'])/'spheribot/iot/devices.sqlite', link, notification_delivery, features=features)
        self.objects['iot_devices'] = iot
        pipeline._iot_devices = iot

        router = given.get("router")
        if router is None:
            from final_api import FinalApiRouter
            router = FinalApiRouter(wiring=wiring)
        self.objects["router"] = router

        server = given.get("server")
        if server is None:
            server = self._build_server(router, wiring)
        self.objects["server"] = server
        return self

    # ------------------------------------------------------------- builders

    def _build_pipeline(self, config: Mapping[str, Any]) -> Any:
        module = _load("trial_pipeline")
        if self.config.action_planner_backend is not None:
            config = dict(config)
            config['pipeline'] = {**(config.get('pipeline') or {}),
                                  'action_planner_backend':self.config.action_planner_backend}
        # Hybrid is the only product mode: cloud dialogue/speech, local coordination.
        if (config.get('pipeline') or {}).get('action_planner_backend','local') == 'local':
            config = dict(config)
            config['pipeline'] = {**(config.get('pipeline') or {}), 'local_coordinated_emotion':True}
        pipeline = module.TrialPipeline(config,
                                        action_base_url=self.config.model_base_url,
                                        action_model_name=self.config.model_name)
        try:
            pipeline.prepare_cloud_client()
        except Exception:
            pass
        persona_module = _load("trial_persona")
        service = persona_module.TrialPersonaService.from_config(
            dict(config), Path(self.config.config_path).resolve().parent,
            local_path=self.config.persona_file)
        binder = getattr(pipeline, "bind_persona", None)
        if callable(binder):
            binder(service)
        self.objects["persona"] = service
        return pipeline

    def _apply_deployment_overrides(self) -> None:
        """Fill deployment paths from the ignored, non-secret local file.

        Explicit constructor/CLI values always win; the file only supplies what
        would otherwise stay ``None`` (which used to leave face/memory disabled
        forever on a default start).
        """
        overrides = load_deployment_overrides(self.config.project_dir)
        self.objects["deployment_overrides"] = overrides
        apply_deployment_overrides(self.config, overrides)

    def _project_fresh_memory_namespace(
        self, config: Mapping[str, Any]
    ) -> dict[str, Any]:
        """Select a new namespace and project it before persona construction.

        ``config.memory.db_path`` is only a legacy-path refusal reference. It
        is never the default read/write path in fresh mode.
        """
        result = dict(config)
        raw_memory = result.get("memory")
        memory_cfg = dict(raw_memory) if isinstance(raw_memory, Mapping) else {}
        if self.config.memory_mode != "fresh":
            self._memory_rejection_reason = "unsupported_memory_mode"
            self.reasons["memory"] = "unsupported_memory_mode"
            selected = self._default_fresh_memory_path()
        else:
            legacy_value = memory_cfg.get("db_path")
            legacy_path = None
            if (isinstance(legacy_value, (str, Path)) and
                    str(legacy_value).strip() not in ("", ":memory:")):
                legacy_path = self._resolve_memory_path(
                    legacy_value, base=Path(self.config.config_path).resolve().parent
                )
            explicit_value = self.config.memory_db_path
            if explicit_value:
                explicit_path = self._resolve_memory_path(explicit_value)
                if legacy_path is not None and explicit_path == legacy_path:
                    self._memory_rejection_reason = "legacy_path_rejected"
                    self.reasons["memory"] = "legacy_path_rejected"
                    selected = self._default_fresh_memory_path()
                else:
                    selected = explicit_path
            else:
                selected = self._default_fresh_memory_path()
                if legacy_path is not None and selected == legacy_path:
                    self._memory_rejection_reason = "legacy_path_rejected"
                    self.reasons["memory"] = "legacy_path_rejected"

        self.config.memory_db_path = selected
        if self._memory_rejection_reason is not None:
            # Refuse before pipeline/persona construction: the persona provider
            # also receives memory.db_path and can otherwise open it read-only.
            raise ValueError(self._memory_rejection_reason)
        memory_cfg["db_path"] = selected
        result["memory"] = memory_cfg
        return result

    @staticmethod
    def _resolve_memory_path(value: str | Path, *, base: Path | None = None) -> str:
        path = Path(value).expanduser()
        if not path.is_absolute():
            path = (base or Path.cwd()) / path
        return str(path.resolve())

    @staticmethod
    def _default_fresh_memory_path() -> str:
        local_app_data = os.environ.get("LOCALAPPDATA")
        if not local_app_data:
            local_app_data = str(Path.home() / "AppData" / "Local")
        return str((Path(local_app_data) / "spheribot" / "agent-memory-v1" /
                    "memory.db").resolve())

    def _build_face(self, given: Mapping[str, Any]) -> dict[str, Any]:
        if given.get("face_client") is not None:
            return {"face_client": given.get("face_client"),
                    "face_registry": given.get("face_registry"),
                    "face_presence": given.get("face_presence")}
        if not self.config.enable_face:
            self.reasons["face"] = "disabled_by_flag"
            return {}
        runtime_file = self.config.face_runtime_file
        if runtime_file is None:
            candidate = Path(self.config.project_dir) / "face_runtime.local.json"
            if candidate.is_file():
                runtime_file = str(candidate)
        face_db = self.config.face_db_path
        if runtime_file is None or not face_db:
            self.reasons["face"] = "no_deployment_config"
            return {}
        try:
            Path(face_db).expanduser().parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            self.reasons["face"] = "registry_parent_unavailable"
            return {}
        client_module = _load("face_worker_client")
        registry_module = _load("face_registry")
        presence_module = _load("face_presence")
        runtime_config = client_module.load_runtime_config(runtime_file)
        # Camera frames and FrameRequest.captured_at are monotonic; the client
        # must judge frame age on the same clock (wall-clock here made every
        # fresh frame look hours old).
        client = client_module.FaceWorkerClient(
            runtime_config,
            worker_script=str(Path(__file__).resolve().parent / "face_worker.py"),
            now_fn=time.monotonic)
        registry = registry_module.FaceRegistry(face_db, required_angles=("front",))
        presence = presence_module.FacePresence(now_fn=time.monotonic)
        return {"face_client": client, "face_registry": registry,
                "face_presence": presence}

    def _build_camera(self, config: Mapping[str, Any], link: Any, voice: Any,
                      app_runtime: Any, on_frame: Callable[[Any], None]) -> Any:
        camera_module = _load("device_camera")
        legacy = camera_module.DeviceCamera(
            link, voice, app_runtime, interval_sec=0.5,
            accepted_dimensions=((640, 480), (160, 120)),
            on_frame=on_frame, require_wake_session=True,
            jpeg_rotation_deg=self.config.camera_rotation)
        receiver = None
        if self.config.camera_transport == "rtc":
            rtc_module = _load("rtc_camera")
            receiver = rtc_module.RtcCameraReceiver(
                link, on_frame=legacy.accept_rtc_frame, esp_peer_sctp_compat=True)
            binder = getattr(link, "bind_rtc_camera_receiver", None)
            if callable(binder):
                binder(receiver)
        self.objects["rtc_receiver"] = receiver
        # ``TrialCamera`` lives in rtc_camera (the trial's camera facade).
        rtc_module = _load("rtc_camera")
        return rtc_module.TrialCamera(link, legacy, receiver,
                                      transport=self.config.camera_transport)

    def _build_memory(self, given: Mapping[str, Any], config: Mapping[str, Any]) -> dict[str, Any]:
        memory = given.get("memory")
        maintenance = given.get("maintenance")
        store = given.get("store")
        local_client = given.get("local_client")
        if memory is not None:
            # Injected backend (offline tests or a host-provided deployment).
            if store is None:
                store = given.get("store") or getattr(memory, "store", None)
            if not self.config.enable_memory:
                self.reasons["memory"] = "disabled_by_flag"
                return {"memory": None, "maintenance": None, "store": None,
                        "local_client": None}
            return {"memory": memory, "maintenance": maintenance,
                    "store": store, "local_client": local_client}
        if not self.config.enable_memory:
            self.reasons["memory"] = "disabled_by_flag"
            return {"memory": None, "maintenance": None, "store": None,
                    "local_client": None}
        db_path = self.config.memory_db_path
        if not db_path:
            self.reasons["memory"] = "no_db_path"
            return {"memory": None, "maintenance": None, "store": None,
                    "local_client": None}
        if self._memory_rejection_reason is not None:
            self.reasons["memory"] = self._memory_rejection_reason
            return {"memory": None, "maintenance": None, "store": None,
                    "local_client": None}
        try:
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self.reasons["memory"] = f"initialize_failed:{type(exc).__name__}"
            return {"memory": None, "maintenance": None, "store": None,
                    "local_client": None}
        if memory is None:
            memory_module = _load("agent_memory")
            try:
                memory = memory_module.AgentMemoryBackend(db_path)
                memory.initialize()
                migrate = getattr(memory, "migrate", None)
                if callable(migrate):
                    migrate()
                if not bool(getattr(memory, "migrated", False)):
                    raise RuntimeError("migration_not_applied")
            except Exception as exc:
                self.reasons["memory"] = f"migrate_failed:{type(exc).__name__}"
                closer = getattr(memory, "close", None)
                if callable(closer):
                    try:
                        closer()
                    except Exception:
                        pass
                return {"memory": None, "maintenance": None, "store": None,
                        "local_client": None}
        if store is None:
            store = getattr(memory, "store", None)
        self.features["memory_namespace"] = "fresh"
        local_client = given.get("local_client")
        if maintenance is None:
            maintenance_module = _load("local_memory_maintenance")
            completion = given.get("completion")
            if completion is None:
                client_module = _load("local_llm_client")
                # Structured chat mode is required for the strict JSON prompt.
                completion = client_module.create_completion_fn(
                    self.config.model_base_url, model=self.config.model_name,
                    api_mode="chat")
                local_client = getattr(completion, "client", None)
            maintenance = maintenance_module.LocalMemoryMaintenance(
                db_path, completion=completion,
                revision_provider=_revision_provider(db_path),
                candidate_provider=_candidate_provider(db_path))
        return {"memory": memory, "maintenance": maintenance, "store": store,
                "local_client": local_client}

    def _prepare_memory_database(self, db_path: str) -> dict[str, Any]:
        """Backup (WAL included) before opening/migrating the real memory DB.

        The backup goes to a private LocalAppData directory, never into the
        shared WorkBuddy workspace. A failed/partial backup refuses the
        migration instead of touching the live data.
        """
        backup_dir = self.config.backup_dir or default_backup_dir()
        try:
            result = one_click.backup_sqlite(db_path, backup_dir)
        except Exception as exc:  # pragma: no cover - defensive
            return {"ok": False, "reason": f"backup_error:{type(exc).__name__}"}
        if not result.ok:
            return {"ok": False, "reason": f"backup_failed:{result.error}"}
        if not result.schema_match or result.source_rows != result.backup_rows:
            return {"ok": False, "reason": "backup_verification_failed",
                    "backup_path": result.backup_path,
                    "source_rows": result.source_rows,
                    "backup_rows": result.backup_rows}
        return {"ok": True, "backup_path": result.backup_path,
                "tables": len(result.source_rows),
                "rows": sum(result.source_rows.values())}

    def _build_caps(self, config: Mapping[str, Any], pipeline: Any, voice: Any,
                    camera: Any) -> dict[str, Any]:
        module = _load("run_trial")
        return module.build_agent_capabilities(
            dict(config), pipeline=pipeline, voice=voice, camera=camera,
            store=self.objects.get("store"))

    @staticmethod
    def _build_enrollment_factory(registry: Any) -> Callable[..., Any] | None:
        if registry is None:
            return None
        enrollment_module = _load("face_enrollment")

        class _SyncVoiceFallback:
            def say(self, text: str) -> None:  # pragma: no cover - async path used
                raise RuntimeError("blocking voice is not available in the final host")

        def factory(binding: Any, head: Any, async_voice: Any,
                    frame_source: Any, *, registration_details: Any = None) -> Any:
            return enrollment_module.FaceEnrollment(
                registry, head, _SyncVoiceFallback(), frame_source,
                async_voice=async_voice, now_fn=time.monotonic,
                config=enrollment_module.EnrollmentConfig(poses=("front",)),
                registration_details=registration_details)

        return factory

    def _build_server(self, router: Any, wiring: Any) -> Any:
        module = _load("ui_server")
        base = module.UiRequestHandler
        mixin = _load("trial_pipeline").TrialRequestHandlerMixin

        class FinalRequestHandler(mixin, base):
            """Stock UI handler + persona guards + enrollment write guards."""

            router: Any = None
            ENROLL_PATHS = frozenset({"/api/face/enroll",
                                      "/api/face/enroll/owner",
                                      "/api/face/person/update",
                                      "/api/face/enroll/name",
                                      "/api/face/enroll/cancel",
                                      "/api/memory/attribution"})
            ENROLL_BODY_LIMIT = 4096

            def _handle(self, method: str) -> None:      # noqa: D401
                parsed = urlsplit(self.path)
                path = unquote(parsed.path)
                if path in ('/api/settings','/api/assistant-model','/api/assistant-model/test','/api/service/shutdown','/api/device/ota/check','/api/iot/register','/api/iot/remove','/api/integrations','/api/device/run-mode','/api/device/cloud-endpoint','/api/device/cloud-endpoint/suggest'):
                    import ipaddress
                    if not ipaddress.ip_address(self.client_address[0]).is_loopback:
                        self.close_connection=True
                        self._send_persona_json(403,{'ok':False,'error':'console_local_only'},close=True)
                        return
                    if method=='POST':
                        error=self._enroll_request_error()
                        if error is not None:
                            self.close_connection=True
                            self._send_persona_json(error[0],{'ok':False,'error':error[1]},close=True)
                            self._discard_rejected_persona_body()
                            return
                if method == 'POST' and path in ('/api/device/manual','/api/device/control'):
                    import ipaddress
                    if not ipaddress.ip_address(self.client_address[0]).is_loopback:
                        self.close_connection=True
                        self._send_persona_json(403,{'ok':False,'error':'manual_local_only'},close=True)
                        return
                    error=self._enroll_request_error()
                    if error is not None:
                        self.close_connection=True
                        self._send_persona_json(error[0],{'ok':False,'error':error[1].replace('enroll_','manual_')},close=True)
                        self._discard_rejected_persona_body()
                        return
                if path.startswith("/api/device/ble/"):
                    import ipaddress
                    if not ipaddress.ip_address(self.client_address[0]).is_loopback:
                        self.close_connection=True
                        self._send_persona_json(403,{"ok":False,"error":"ble_local_only"},close=True)
                        return
                    if method == "POST":
                        error=self._enroll_request_error()
                        if error is not None:
                            self.close_connection=True
                            self._send_persona_json(error[0],{"ok":False,"error":error[1]},close=True)
                            self._discard_rejected_persona_body()
                            return
                if method == "POST" and path in self.ENROLL_PATHS:
                    error = self._enroll_request_error()
                    if error is not None:
                        self.close_connection = True
                        self._send_persona_json(
                            error[0], {"ok": False, "error": error[1]}, close=True)
                        self._discard_rejected_persona_body()
                        return
                return super()._handle(method)

            def _serve_ota_upload(self):
                import ipaddress
                self.close_connection=True
                if not ipaddress.ip_address(self.client_address[0]).is_loopback:
                    self._send_json(403,{'ok':False,'error':'ota_local_only'});return
                origins=self.headers.get_all('Origin') or []
                if len(origins)>1 or origins and not self._persona_origin_matches(origins[0]):
                    self._send_json(403,{'ok':False,'error':'ota_origin_denied'});return
                if self.headers.get_all('X-OTA-Confirm') != ['true']:
                    self._send_json(400,{'ok':False,'error':'ota_confirmation_required'});return
                if len(self.headers.get_all('Content-Type') or []) != 1:
                    self._send_json(415,{'ok':False,'error':'ota_binary_required'});return
                # This is the production host's explicit opt-in. The legacy
                # trial mixin continues to reject its direct-upload bypass.
                return base._serve_ota_upload(self)

            def _enroll_request_error(self) -> tuple[int, str] | None:
                """Same-origin JSON with a bounded body, exactly like persona."""
                content_types = self.headers.get_all("Content-Type") or []
                if len(content_types) != 1:
                    return 415, "enroll_json_required"
                content_type = content_types[0].split(";", 1)[0].strip().lower()
                if content_type != "application/json":
                    return 415, "enroll_json_required"
                if self.headers.get("Transfer-Encoding"):
                    return 400, "enroll_invalid_request"
                lengths = self.headers.get_all("Content-Length") or []
                if len(lengths) != 1:
                    return 411, "enroll_invalid_request"
                raw_length = lengths[0].strip()
                if (not raw_length.isascii() or not raw_length.isdigit()
                        or len(raw_length) > 6):
                    return 400, "enroll_invalid_request"
                if int(raw_length) > self.ENROLL_BODY_LIMIT:
                    return 413, "enroll_invalid_request"
                origins = self.headers.get_all("Origin") or []
                if len(origins) > 1 or (origins
                                        and not self._persona_origin_matches(origins[0])):
                    return 403, "enroll_origin_denied"
                return None

        FinalRequestHandler.router = router      # mounted after the class body
        bound = FinalRequestHandler
        ctx = self._ctx(wiring)
        server = module.make_server(self.config.host, self.config.port, ctx,
                                    self.config.web_root
                                    or str(Path(__file__).resolve().parent / "web"))
        server.RequestHandlerClass = bound
        return server

    def identity(self) -> dict[str, Any]:
        """Verifiable service identity (used by the launcher's reuse check)."""
        return {"service": SERVICE_ID, "protocol": SERVICE_PROTOCOL,
                "pid": os.getpid(),
                "features": dict(self.features),
                "reasons": dict(self.reasons)}

    def _ctx(self, wiring: Any) -> dict[str, Any]:
        return {
            "request_shutdown": self.request_shutdown,
            "service_identity": self.identity(),
            "config": self.objects.get("config") or {},
            "runtime": self.objects.get("app_runtime"),
            "pipeline": self.objects.get("pipeline"),
            "device_link": self.objects.get("link"),
            "device_ota": self.objects.get("device_ota"),
            "cloud_endpoint": self.objects.get("cloud_endpoint"),
            "iot_devices": self.objects.get("iot_devices"),
            "integration_features": self.objects.get("integration_features"),
            "codex_notifications": self.objects.get("codex_notifications"),
            "ble_bridge": self.objects.get("ble_bridge"),
            "device_voice": self.objects.get("voice"),
            "device_camera": self.objects.get("camera"),
            "wake_rtc_session_coordinator": self.objects.get("wake"),
            "persona_service": self.objects.get("persona"),
            "store": self.objects.get("store"),
            "agent": (self.objects.get("caps") or {}).get("decider"),
            "agent_observer": (self.objects.get("caps") or {}).get("observer"),
            "agent_capabilities": self.objects.get("caps"),
            "agent_runtime": self.objects.get("runtime"),
            "agent_wiring": wiring,
            "idle_coordinator": None,
            "builtins": {}, "config_path": None,
            "auto_shutdown_on_close": False,
        }

    def request_shutdown(self):
        with self._lock:
            request=self.objects.get('request_stop')
            if not callable(request) or self._closed:return {'ok':False,'error':'service_shutdown_unavailable'}
            if getattr(self,'_shutdown_requested',False):return {'ok':True,'state':'stopping'}
            self._shutdown_requested=True
        # Let the HTTP acknowledgement leave before stopping the accept loop.
        timer=threading.Timer(.5,request);timer.daemon=True;timer.start()
        return {'ok':True,'state':'stopping'}

    # ---------------------------------------------------------------- serve

    def run(self, *, install_signals: bool = True,
            ready_timeout: float = 0.0) -> int:
        server = self.objects.get("server")
        link = self.objects.get("link")
        wake = self.objects.get("wake")
        wiring = self.objects.get("wiring")
        if server is None:
            raise RuntimeError("service was not built")
        stopping = threading.Event()

        def request_stop(_signum: int = 0, _frame: Any = None) -> None:
            stopping.set()
            threading.Thread(target=server.shutdown, daemon=True).start()

        self.objects['request_stop']=request_stop
        if install_signals:
            for sig in (signal.SIGINT, getattr(signal, "SIGTERM", signal.SIGINT)):
                try:
                    signal.signal(sig, request_stop)
                except (ValueError, OSError):
                    pass
        started = []
        try:
            face_client = self.objects.get("face_client")
            if face_client is not None:
                try:
                    state = face_client.start()
                    self.features["face_state"] = str(state)
                    started.append("face")
                except Exception as exc:
                    self.features["face_state"] = "start_failed:%s" % type(exc).__name__
                    self.reasons["face"] = "worker_start_failed"
            if wiring is not None:
                wiring.start()
                started.append("wiring")
            if link is not None:
                link.start()
                started.append("link")
            if wake is not None:
                wake.start()
                started.append("wake")
            for name in ('reminders', 'codex_notifications', 'iot_devices'):
                component = self.objects.get(name)
                if component is not None:
                    component.start()
            bridge = self.objects.get("ble_bridge")
            if bridge is not None: bridge.start()
            _emit_ready(self)
            server.serve_forever(poll_interval=0.25)
        finally:
            self.close(stopping=stopping)
        return 0

    def close(self, *, stopping: threading.Event | None = None) -> dict[str, Any]:
        """Bounded, ordered shutdown; every step is independent."""
        with self._lock:
            if self._closed:
                return {"closed": True, "already": True}
            self._closed = True
        _ = stopping
        errors: list[str] = []
        candidates=self.objects.get('memory_candidates')
        if candidates:candidates.close()
        server = self.objects.get("server")
        if server is not None:
            for step in ("shutdown", "server_close"):
                func = getattr(server, step, None)
                if not callable(func):
                    continue
                # ``BaseServer.shutdown`` waits on an event that only
                # ``serve_forever`` sets: closing a *built but never started*
                # server must stay bounded instead of hanging the shutdown.
                finished = threading.Event()

                def _run(fn: Any = func) -> None:
                    try:
                        fn()
                    except Exception:
                        pass
                    finally:
                        finished.set()

                threading.Thread(target=_run, name=f"service-close-{step}",
                                 daemon=True).start()
                if not finished.wait(2.0):
                    errors.append(f"server.{step}_timeout")
        wiring = self.objects.get("wiring")
        if wiring is not None:
            try:
                wiring.stop(1.0)
            except Exception:
                errors.append("wiring.stop")
        caps = self.objects.get("caps")
        if isinstance(caps, Mapping) and caps:
            closers = []
            try:
                module = _load("run_trial")
                closers.append(getattr(module, "close_agent_capabilities", None))
            except Exception:
                pass
            for closer in closers:
                if callable(closer):
                    try:
                        closer(caps)
                    except Exception:
                        errors.append("caps.close")
        for name in ("iot_devices", "codex_notifications", "continuous_actions", "ble_bridge", "reminders", "wake", "camera", "voice", "link"):
            component = self.objects.get(name)
            func = getattr(component, "close", None)
            if callable(func):
                try:
                    func()
                except Exception:
                    errors.append(f"{name}.close")
        app_runtime = self.objects.get("app_runtime")
        func = getattr(app_runtime, "close", None)
        if callable(func):
            try:
                func(timeout=3)
            except Exception:
                errors.append("app_runtime.close")
        runtime = self.objects.get("runtime")
        if runtime is not None:
            try:
                runtime.close(MAX_CLEANUP_TIMEOUT_S)
            except Exception:
                errors.append("agent_runtime.close")
        for name in ("maintenance", "memory", "face_client", "face_registry"):
            component = self.objects.get(name)
            func = getattr(component, "close", None)
            if callable(func):
                try:
                    func()
                except TypeError:
                    try:
                        func(2.0)
                    except Exception:
                        errors.append(f"{name}.close")
                except Exception:
                    errors.append(f"{name}.close")
        local_client = self.objects.get("local_client")
        func = getattr(local_client, "close", None)
        if callable(func):
            try:
                func()
            except Exception:
                errors.append("local_client.close")
        return {"closed": True, "errors": errors}


# ---------------------------------------------------------------------------
# module-level helpers
# ---------------------------------------------------------------------------


DEPLOYMENT_FILE = "agent_runtime.local.json"


def default_backup_dir() -> str:
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return str(Path(base) / "spheribot" / "backups")


def load_deployment_overrides(project_dir: str) -> dict[str, Any]:
    """Read the ignored ``agent_runtime.local.json`` (non-secret paths only)."""
    path = Path(project_dir) / DEPLOYMENT_FILE
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"error": "unreadable"}
    if not isinstance(data, dict):
        return {"error": "not_an_object"}
    allowed = {"memory_mode", "memory_db_path", "face_db_path", "face_runtime_file",
               "backup_dir", "model_base_url", "model_name", "auto_migrate"}
    clean: dict[str, Any] = {}
    for key in allowed:
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            clean[key] = value.strip()
        elif key == "auto_migrate" and isinstance(value, bool):
            clean[key] = value
    return clean


def apply_deployment_overrides(config: "ServiceConfig",
                               overrides: Mapping[str, Any] | None = None) -> None:
    """Fill unset deployment fields from the ignored local file (in place)."""
    data = load_deployment_overrides(config.project_dir) if overrides is None else overrides
    for attr in ("memory_db_path", "face_db_path", "face_runtime_file",
                 "backup_dir", "model_base_url", "model_name"):
        if getattr(config, attr, None):
            continue
        value = data.get(attr)
        if isinstance(value, str) and value:
            setattr(config, attr, value)
    memory_mode = data.get("memory_mode")
    if isinstance(memory_mode, str) and memory_mode:
        config.memory_mode = memory_mode
    if isinstance(data.get("auto_migrate"), bool):
        config.auto_migrate = data["auto_migrate"]


def _resolve_config(config: ServiceConfig,
                    override: Mapping[str, Any] | None) -> dict[str, Any]:
    if override is not None:
        data = dict(override)
    else:
        path = Path(config.config_path)
        if path.is_file():
            with path.open("r", encoding="utf-8") as stream:
                data = json.load(stream)
        else:
            data = {}
    if not isinstance(data, dict):
        raise ValueError("config root must be an object")
    speech = data.setdefault("speech", {})
    if isinstance(speech, dict):
        conversation = speech.setdefault("conversation", {})
        if isinstance(conversation, dict):
            conversation["session_mode"] = config.session_mode
    return data


def _device_config(config: Mapping[str, Any]) -> dict[str, Any]:
    device = config.get("device")
    return dict(device) if isinstance(device, dict) else {}


def _registry_resolver(registry: Any) -> Callable[[Any], Any] | None:
    if registry is None:
        return None
    matcher = getattr(registry, "match", None)
    if not callable(matcher):
        return None

    def resolve(embedding: Any) -> dict[str, Any] | None:
        try:
            decision = matcher(embedding)
        except Exception:
            return None
        person_id = getattr(decision, "person_id", None)
        if getattr(decision, "decision", None) != "match" or not person_id:
            return None
        return {"person_id": person_id, "name": getattr(decision, "name", None)}

    return resolve


def _revision_provider(db_path: str) -> Callable[[], int]:
    """Read the real memory revision (prompt `base_revision` must be current)."""
    import agent_schema

    def provider() -> int:
        conn = sqlite3.connect(db_path, timeout=2.0)
        try:
            return int(agent_schema.current_revision(conn))
        finally:
            conn.close()

    return provider


def _candidate_provider(db_path: str, limit: int = 5) -> Callable[[], list[dict[str, Any]]]:
    """Up to five real memory rows that an ``update`` may target."""

    def provider() -> list[dict[str, Any]]:
        conn = sqlite3.connect(db_path, timeout=2.0)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                "SELECT id, title, keywords, notes FROM memory"
                " ORDER BY id DESC LIMIT ?", (max(1, min(5, int(limit))),)).fetchall()
            return [{"id": int(row["id"]), "title": str(row["title"] or ""),
                     "keywords": str(row["keywords"] or ""),
                     "notes": str(row["notes"] or "")} for row in rows]
        except sqlite3.Error:
            return []
        finally:
            conn.close()

    return provider


def _emit_ready(service: Service) -> None:
    config = service.config
    payload = {
        "ok": True,
        "service": SERVICE_ID,
        "protocol": SERVICE_PROTOCOL,
        "http": f"{config.host}:{config.port}",
        "ws": f"{config.device_host}:{config.device_port}",
        "camera": config.camera_transport,
        "session_mode": config.session_mode,
        "features": service.features,
        "reasons": service.reasons,
    }
    print(json.dumps(payload, ensure_ascii=False), flush=True)


def build_service(config: ServiceConfig,
                  components: Mapping[str, Any] | None = None,
                  *, config_data: Mapping[str, Any] | None = None) -> Service:
    """Construct the whole host (never starts it)."""
    return Service(config).build(components, config_data=config_data)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="完整架构 PC 服务")
    parser.add_argument("--serve", action="store_true",
                        help="显式服务模式（启动器使用；与默认行为一致）")
    parser.add_argument("--config", default="config.json")
    parser.add_argument("--project-dir", default=".")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=DEFAULT_API_PORT)
    parser.add_argument("--device-host", default="0.0.0.0")
    parser.add_argument("--device-port", type=int, default=DEFAULT_DEVICE_PORT)
    parser.add_argument("--camera-transport", choices=("http", "rtc"), default="http")
    parser.add_argument("--camera-rotation", choices=(0, 180), type=int, default=180)
    parser.add_argument("--session-mode", choices=("continuous", "bounded"),
                        default="continuous")
    parser.add_argument("--memory-mode", choices=("fresh",), default="fresh")
    parser.add_argument("--no-face", action="store_true")
    parser.add_argument("--no-memory", action="store_true")
    parser.add_argument("--face-runtime", default=None)
    parser.add_argument("--face-db", default=None)
    parser.add_argument("--memory-db", default=None)
    parser.add_argument("--persona-file", default=None)
    parser.add_argument("--model-url", default=DEFAULT_MODEL_URL)
    parser.add_argument("--model-name", default=DEFAULT_MODEL_NAME)
    parser.add_argument("--action-planner-backend", choices=("local","cloud"), default=None)
    parser.add_argument("--local-coordinated-emotion", action="store_true")
    parser.add_argument("--web-root", default=None)
    parser.add_argument("--check", action="store_true",
                        help="只校验配置并打印装配计划，不构造、不监听")
    parser.add_argument("--print-plan", action="store_true")
    args = parser.parse_args(argv)
    return args


def config_from_args(args: argparse.Namespace) -> ServiceConfig:
    return ServiceConfig(
        config_path=args.config, project_dir=args.project_dir, host=args.host,
        port=args.port, device_host=args.device_host, device_port=args.device_port,
        camera_transport=args.camera_transport, camera_rotation=args.camera_rotation,
        session_mode=args.session_mode, memory_mode=args.memory_mode,
        enable_face=not args.no_face,
        enable_memory=not args.no_memory, face_runtime_file=args.face_runtime,
        face_db_path=args.face_db, memory_db_path=args.memory_db,
        model_base_url=args.model_url, model_name=args.model_name,
        action_planner_backend=args.action_planner_backend,
        local_coordinated_emotion=args.local_coordinated_emotion,
        web_root=args.web_root, persona_file=args.persona_file)


def plan(config: ServiceConfig) -> dict[str, Any]:
    """Read-only description of what ``serve`` would construct.

    Deployment overrides are applied to a *copy* so ``--check`` shows the paths
    a real start would use without creating or touching anything.
    """
    import dataclasses

    config = dataclasses.replace(config)
    apply_deployment_overrides(config)
    face = {
        "enabled": bool(config.enable_face),
        "runtime_file": config.face_runtime_file,
        "db_path": config.face_db_path,
    }
    memory_db_path = config.memory_db_path
    if config.memory_mode == "fresh" and not memory_db_path:
        memory_db_path = Service._default_fresh_memory_path()
    return {
        "ok": True,
        "service": SERVICE_ID,
        "protocol": SERVICE_PROTOCOL,
        "entry": "service --serve",
        "http": f"{config.host}:{config.port}",
        "ws": f"{config.device_host}:{config.device_port}",
        "config": config.config_path,
        "camera": config.camera_transport,
        "session_mode": config.session_mode,
        "components": ["trial_pipeline", "app_runtime", "device_link",
                       "device_voice", "device_camera", "wake_rtc_session",
                       "agent_capabilities", "agent_runtime", "host_wiring",
                       "ui_server", "final_api"],
        "face": face,
        "memory": {"enabled": bool(config.enable_memory),
                   "mode": config.memory_mode,
                   "db_path": memory_db_path},
        "model": {"url": config.model_base_url, "name": config.model_name},
    }


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    config = config_from_args(args)
    if args.check or args.print_plan:
        print(json.dumps(plan(config), ensure_ascii=False), flush=True)
        return 0
    service = build_service(config)
    return service.run()


if __name__ == "__main__":
    raise SystemExit(main())
