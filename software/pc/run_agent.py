"""Top-level entry for the complete agent architecture.

Three real modes, one file:

``--serve``
    Run the PC service itself: ``service.build_service`` constructs
    TrialPipeline/AppRuntime/DeviceLink/DeviceVoice/camera/wake/agent
    capabilities/face/memory/maintenance/AgentRuntime/host wiring and serves
    the API + WebSocket. This is the process the one-click launcher starts, and
    it never goes through the launcher (no recursion).

*(no mode flags)*
    One-click: probe/reuse the native local model, start the PC service child
    (``service.py --serve``) and wait. Stops only what this run owns.

``--legacy``
    The original isolated trial: calls the real ``run_trial.main``.

``--check`` / ``--dry-run``
    Read-only planning (no spawn, no model, no database).

``build_agent_host`` stays the testable assembly used by the offline tests; it
returns the runtime *and* the host wiring, and binds the same pipeline hooks the
service binds.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from typing import Any, Callable, Mapping

import agent_runtime
import host_ports
import host_wiring
import one_click

__all__ = ["build_agent_host", "main", "parse_args"]


def build_agent_host(
    *,
    pipeline: Any = None,
    voice: Any = None,
    link: Any = None,
    event_bus: Any = None,
    face_client: Any = None,
    memory: Any = None,
    maintenance: Any = None,
    action_dispatcher: Any = None,
    head_port: Any = None,
    async_voice: Any = None,
    enrollment_voice: Any = None,
    enrollment_factory: Callable[..., Any] | None = None,
    presence: Any = None,
    identity_resolver: Callable[[Any], Any] | None = None,
    registry: Any = None,
    conversation_log: Any = None,
    clock: Callable[[], float] | None = None,
    context_budget_chars: int = agent_runtime.DEFAULT_CONTEXT_BUDGET_CHARS,
    enable_face: bool = True,
    enable_memory: bool = True,
) -> dict[str, Any]:
    """Construct the complete host and wire it into the production objects.

    Every dependency is injectable; production ``service.py`` passes the real
    DeviceVoice/TrialPipeline/face worker/memory backend, tests pass fakes.
    """
    face = face_client if enable_face else None
    mem = memory if enable_memory else None
    maint = maintenance if enable_memory else None
    sink = host_ports.EnrollmentFrameSink() if face is not None else None
    if head_port is None and action_dispatcher is not None:
        head_port = host_ports.HeadActionPort(action_dispatcher)
    async_voice = async_voice or enrollment_voice
    if async_voice is None and voice is not None:
        if callable(getattr(voice, "submit_enrollment_prompt", None)):
            from device_ports import DeviceVoicePromptSpeaker
            async_voice = host_ports.serial_voice_from_speaker(
                DeviceVoicePromptSpeaker(voice))
    if identity_resolver is None and registry is not None:
        match = getattr(registry, "match", None)
        if callable(match):
            def identity_resolver(embedding: Any) -> Any:  # noqa: F811
                try:
                    decision = match(embedding)
                except Exception:
                    return None
                if getattr(decision, "decision", None) != "match":
                    return None
                return {"person_id": getattr(decision, "person_id", None),
                        "name": getattr(decision, "name", None)}
    runtime = agent_runtime.AgentRuntime(
        face_client=face,
        memory=mem,
        maintenance=maint,
        enrollment_factory=enrollment_factory,
        head_port=head_port,
        async_voice=async_voice,
        enrollment_frame_sink=sink,
        presence=presence,
        identity_resolver=identity_resolver,
        clock=clock or agent_runtime.time.monotonic,
        context_budget_chars=context_budget_chars,
    )

    conversation = conversation_log
    if conversation is None and mem is not None:
        store = getattr(mem, "store", None)
        if store is not None:
            from device_ports import StoreConversationLog
            conversation = StoreConversationLog(store)

    if pipeline is not None:
        _bind_pipeline(pipeline, runtime)

    wiring = host_wiring.HostWiring(
        runtime=runtime, pipeline=pipeline, voice=voice, link=link,
        event_bus=event_bus, conversation_log=conversation)
    wiring.attach()

    return {
        "runtime": runtime,
        "wiring": wiring,
        "pipeline": pipeline,
        "voice": voice,
        "face_client": face,
        "memory": mem,
        "maintenance": maint,
        "conversation_log": conversation,
        "enrollment_frame_sink": sink,
        "head_port": head_port,
        "async_voice": async_voice,
        "context_provider": runtime.context_regions,
        "features": {"face": face is not None, "memory": mem is not None,
                     "maintenance": maint is not None},
    }


def _bind_pipeline(pipeline: Any, runtime: agent_runtime.AgentRuntime) -> None:
    """Wire the runtime into the pipeline when the production hooks exist."""
    binder = getattr(pipeline, "bind_context_hooks", None)
    if callable(binder):
        binder(presence=runtime.presence_text,
               retrieval=runtime.retrieval_region_text)
    provider = getattr(pipeline, "bind_session_epoch_provider", None)
    if callable(provider):
        provider(lambda: runtime.binding.epoch if runtime.binding else None)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="完整架构 Agent 入口")
    parser.add_argument("--serve", action="store_true",
                        help="作为 PC 服务进程运行（启动器使用此模式）")
    parser.add_argument("--check", action="store_true", help="只做只读健康检查")
    parser.add_argument("--dry-run", action="store_true", help="只打印启动计划")
    parser.add_argument("--no-memory", action="store_true", help="诊断用：禁用记忆")
    parser.add_argument("--no-face", action="store_true", help="诊断用：禁用人脸")
    parser.add_argument("--legacy", action="store_true", help="走旧 trial_no_memory 入口")
    parser.add_argument("--config", default="config.json")
    parser.add_argument("--model-port", type=int, default=8081)
    parser.add_argument("--model-url", default="http://127.0.0.1:8081/v1")
    parser.add_argument("--model-name", default="xiaod-action")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--device-port", type=int, default=8765)
    parser.add_argument("--project-dir", default=".")
    parser.add_argument("--face-runtime", default=None)
    parser.add_argument("--face-db", default=None)
    parser.add_argument("--memory-db", default=None)
    parser.add_argument("--persona-file", default=None)
    parser.add_argument("--web-root", default=None)
    parser.add_argument("--camera-transport", choices=("http", "rtc"), default="http")
    parser.add_argument("--camera-rotation", choices=(0, 180), type=int, default=180)
    parser.add_argument("--session-mode", choices=("continuous", "bounded"),
                        default="continuous")
    return parser.parse_args(argv)


def _service_config(args: argparse.Namespace) -> Any:
    import service

    return service.ServiceConfig(
        config_path=args.config, project_dir=args.project_dir, host="127.0.0.1",
        port=args.port, device_port=args.device_port,
        camera_transport=args.camera_transport,
        camera_rotation=args.camera_rotation, session_mode=args.session_mode,
        enable_face=not args.no_face, enable_memory=not args.no_memory,
        face_runtime_file=args.face_runtime, face_db_path=args.face_db,
        memory_db_path=args.memory_db, model_base_url=args.model_url,
        model_name=args.model_name, web_root=args.web_root,
        persona_file=args.persona_file)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.legacy:
        # The legacy isolated trial stays available, and is really executed.
        import run_trial
        return int(run_trial.main([]))
    if args.serve:
        import service
        config = _service_config(args)
        if args.check or args.dry_run:
            print(json.dumps(service.plan(config), ensure_ascii=False))
            return 0
        return int(service.build_service(config).run())

    specs = one_click.default_specs(
        args.project_dir, model_port=args.model_port, api_port=args.port,
        device_port=args.device_port, config_path=args.config,
        enable_face=not args.no_face, enable_memory=not args.no_memory,
        face_runtime=args.face_runtime, face_db=args.face_db,
        memory_db=args.memory_db)
    launcher = one_click.Launcher()
    if args.check:
        result = launcher.check(specs)
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result.get("ok") else 2
    if args.dry_run:
        result = launcher.start(specs, dry_run=True)
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result.get("ok") else 2
    started = launcher.start(specs)
    print(json.dumps(started, ensure_ascii=False))
    if not started.get("ok"):
        return 2
    try:
        while True:
            time.sleep(60)
    except KeyboardInterrupt:
        launcher.stop()
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
