"""R13: the real PC service entry, the launcher target and the legacy path.

These tests prove the wiring *shape* the review asked for:

* the launcher's ``pc_service`` child is ``service.py --serve`` (never the
  launcher/run_agent launcher path again), with the deployment parameters
  actually passed through;
* the local model child is the native ``llama-server`` command (no
  ``python -m llama_cpp.server`` placeholder);
* ``build_service`` constructs exactly one of each component, binds the host
  wiring to the pipeline and can be started/stopped with fakes (no port, model,
  device or database);
* ``--legacy`` really calls ``run_trial.main``;
* the read-only plan/check never constructs anything.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

import one_click  # noqa: E402
import run_agent  # noqa: E402
import service as service_module  # noqa: E402


# ---------------------------------------------------------------------------
# fakes
# ---------------------------------------------------------------------------


class FakeEventBus:
    def __init__(self) -> None:
        self.listeners = []
        self.events = []

    def add_event_listener(self, listener):
        if listener not in self.listeners:
            self.listeners.append(listener)

    def remove_event_listener(self, listener):
        if listener in self.listeners:
            self.listeners.remove(listener)

    def emit(self, kind, turn_id=None, data=None):
        event = {"type": kind, "turn_id": turn_id, "data": data}
        self.events.append(event)
        for listener in list(self.listeners):
            listener(event)
        return event


class FakePipeline:
    def __init__(self) -> None:
        self.calls = []
        self.context_hooks = None
        self.epoch_provider = None
        self.query_hook = None
        self.enroll_hook = None
        self.frames = []
        self.persona = None
        self.sources = None
        self.decider = None

    def bind_context_hooks(self, *, presence=None, retrieval=None, budget_chars=None):
        self.context_hooks = (presence, retrieval)
        self.calls.append("bind_context_hooks")

    def bind_session_epoch_provider(self, provider):
        self.epoch_provider = provider
        self.calls.append("bind_session_epoch_provider")

    def bind_turn_query_hook(self, hook):
        self.query_hook = hook
        self.calls.append("bind_turn_query_hook")

    def bind_enroll_hook(self, hook):
        self.enroll_hook = hook
        self.calls.append("bind_enroll_hook")

    def bind_sources(self, *, device_link=None, camera=None, voice=None):
        self.sources = (device_link, camera, voice)
        self.calls.append("bind_sources")

    def bind_decider(self, decider, on_end_suggested=None):
        self.decider = decider

    def bind_persona(self, provider):
        self.persona = provider

    def prepare_cloud_client(self):
        return {"state": "fake", "prepare_ms": 0.0, "error_code": None}

    def on_frame(self, frame):
        self.frames.append(frame)


class FakeLink:
    def __init__(self) -> None:
        self.started = 0
        self.closed = 0
        self.voice = None
        self.listeners = []
        self.connection = {"ip": "10.0.0.2", "token": "device-token",
                           "connection_generation": 3}
        self.device = {"connected": True, "session_id": "device-token",
                       "capabilities": ["voice", "auto_capture", "wake_word"]}

    def ota_connection(self):
        return dict(self.connection)

    def status(self):
        return {"ok": True, "device": dict(self.device), "manual": {"last_ack": None}}

    def bind_voice_controller(self, voice):
        self.voice = voice

    def on_runtime_event(self, event):
        pass

    def start(self):
        self.started += 1

    def close(self):
        self.closed += 1


class FakeVoice:
    def __init__(self, link) -> None:
        self.link = link
        self.active = False
        self.epoch = 0
        self.closed = 0
        self.started = 0

    def status(self):
        return {"ok": True, "voice": {
            "phase": "idle", "busy": False,
            "session": {"active": self.active, "epoch": self.epoch,
                        "reason": "wake" if self.active else "idle"}}}

    def current_session_epoch(self):
        return self.epoch if self.active else None

    def session_epoch_for(self, token, generation):
        if not self.active:
            return None
        if token != self.link.connection["token"] or generation != 3:
            return None
        return self.epoch

    def submit_enrollment_prompt(self, text, *, session_token,
                                 connection_generation, session_epoch):
        if not self.active or session_epoch != self.epoch:
            return False, "stale_session"
        return True, "job-1"

    def enrollment_prompt_status(self, job_id):
        return {"job_id": job_id, "state": "done"}

    def cancel_enrollment_prompt(self, job_id, reason="cancel"):
        return True

    def user_turn_active(self):
        return False

    def start(self):
        self.started += 1

    def close(self):
        self.closed += 1


class FakeCamera:
    def __init__(self) -> None:
        self.closed = 0
        self.wake = None
        self.on_frame = None

    def bind_wake_session_coordinator(self, wake):
        self.wake = wake

    def close(self):
        self.closed += 1


class FakeWake:
    def __init__(self) -> None:
        self.started = 0
        self.closed = 0

    def start(self):
        self.started += 1

    def close(self):
        self.closed += 1


class FakeServer:
    def __init__(self) -> None:
        self.served = 0
        self.shutdowns = 0
        self.closed = 0
        self.RequestHandlerClass = None

    def serve_forever(self, poll_interval=0.25):
        self.served += 1
        return None

    def shutdown(self):
        self.shutdowns += 1

    def server_close(self):
        self.closed += 1


class FakeStore:
    def __init__(self) -> None:
        self.rows = []
        self.next_id = 100

    def append_turn(self, role, text, memory_id=None, outcome=None):
        self.next_id += 1
        self.rows.append((self.next_id, role, text))
        return self.next_id


class FakeMemory:
    def __init__(self) -> None:
        self.store = FakeStore()
        self.initialized = 0
        self.closed = 0
        self.started = []
        self.turns = []

    def initialize(self):
        self.initialized += 1

    def on_session_start(self, token):
        self.started.append(token)

    def on_session_end(self, token, reason=None):
        pass

    def retrieve(self, token, query, *, turn_index=0):
        item = type("Item", (), {"text": "对花生过敏", "memory_id": 7,
                                 "version": 2})()
        return type("R", (), {"items": [item], "revision": 2, "cache_hit": False})()

    def on_turn_complete(self, index, user_text, reply_text):
        self.turns.append((index, user_text, reply_text))

    def close(self, timeout=3.0):
        self.closed += 1


class FakeMaintenance:
    def __init__(self) -> None:
        self.enqueued = []
        self.closed = 0

    def enqueue_turn(self, *, session_token, user_text, turn_id,
                     person_id=None, person_name=None):
        self.enqueued.append((turn_id, user_text))
        return True

    def foreground_start(self):
        pass

    def foreground_end(self):
        pass

    def close(self, timeout=3.0):
        self.closed += 1


class FakeFaceClient:
    def __init__(self) -> None:
        self.sessions = []
        self.starts = 0
        self.closes = 0

    def start(self):
        self.starts += 1
        return "ready"

    def close(self, timeout=None):
        self.closes += 1

    def start_session(self, token, generation):
        self.sessions.append((token, generation))

    def end_session(self, token):
        pass

    def submit_frame(self, request, callback=None):
        if callback:
            callback(type("Outcome", (), {"status": "ok", "request_id": request.request_id,
                                          "faces": (), "sequence": request.sequence,
                                          "captured_at": request.captured_at})())
        return "sent"


class FakeCaps:
    pass


def fake_components(**overrides):
    link = overrides.pop("link", None) or FakeLink()
    voice = overrides.pop("voice", None) or FakeVoice(link)
    pipeline = overrides.pop("pipeline", None) or FakePipeline()
    bus = overrides.pop("app_runtime", None) or FakeEventBus()
    components = {
        "pipeline": pipeline,
        "app_runtime": bus,
        "link": link,
        "voice": voice,
        "camera": overrides.pop("camera", None) or FakeCamera(),
        "wake": overrides.pop("wake", None) or FakeWake(),
        "caps": FakeCaps(),
        "memory": FakeMemory(),
        "maintenance": FakeMaintenance(),
        "store": FakeStore(),
        "face_client": FakeFaceClient(),
        "face_registry": None,
        "face_presence": None,
        "server": FakeServer(),
        "router": object(),
    }
    components.update(overrides)
    return components


def service_config(**overrides):
    base = dict(config_path="synthetic-config.json", project_dir=".",
                port=0, device_port=0, enable_face=True, enable_memory=True)
    base.update(overrides)
    return service_module.ServiceConfig(**base)


class LauncherTargetTests(unittest.TestCase):
    def test_pc_child_is_the_service_entry_with_parameters(self) -> None:
        specs = one_click.default_specs(
            "proposal/final", python_exe="python", model_port=9101, api_port=9102,
            device_port=9103, config_path="config.json", enable_memory=False,
            memory_db="C:/tmp/mem.sqlite3", face_runtime="C:/tmp/face.json",
            face_db="C:/tmp/face.sqlite3")
        by_name = {spec.name: spec for spec in specs}
        pc = by_name["pc_service"]
        argv = list(pc.argv)
        self.assertIn("service.py", argv[1])
        self.assertIn("--serve", argv)
        self.assertNotIn("run_agent.py", " ".join(argv))
        self.assertEqual(argv[argv.index("--port") + 1], "9102")
        self.assertEqual(argv[argv.index("--device-port") + 1], "9103")
        self.assertIn("--no-memory", argv)
        self.assertIn("--face-runtime", argv)
        self.assertIn("--face-db", argv)
        self.assertIn("--memory-db", argv)
        self.assertEqual(pc.port, 9102)

    def test_local_model_uses_the_native_controlled_command(self) -> None:
        specs = one_click.default_specs("proposal/final", model_port=9101)
        model = specs[0]
        argv = list(model.argv)
        self.assertNotIn("llama_cpp.server", " ".join(argv))
        self.assertNotIn("-m", argv)
        self.assertTrue(argv[0].endswith("llama-server.exe"))
        self.assertEqual(argv[argv.index("--alias") + 1], "xiaod-action")
        self.assertEqual(argv[argv.index("--ctx-size") + 1], "8192")
        self.assertEqual(argv[argv.index("--parallel") + 1], "2")
        self.assertEqual(argv[argv.index("--reasoning") + 1], "off")
        self.assertEqual(argv[argv.index("--port") + 1], "9101")
        self.assertEqual(model.expect_alias, "xiaod-action")

    def test_local_override_file_wins(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            (tmp / one_click.LOCAL_MODEL_FILE).write_text(
                '{"server_path": "D:/llama/llama-server.exe",'
                ' "model_path": "D:/models/qwen.gguf"}', encoding="utf-8")
            server, model = one_click.load_model_paths(str(tmp))
        self.assertEqual(server, "D:/llama/llama-server.exe")
        self.assertEqual(model, "D:/models/qwen.gguf")


class BuildServiceTests(unittest.TestCase):
    def test_build_constructs_one_of_each_component(self) -> None:
        components = fake_components()
        built = service_module.build_service(service_config(), components,
                                             config_data={"device": {}, "speech": {}})
        self.assertIsNotNone(built.get("runtime"))
        self.assertIsNotNone(built.get("wiring"))
        self.assertEqual(built.features, {"face": True, "memory": True,
                                          "maintenance": True})
        wiring = built.get("wiring")
        self.assertIn(wiring.on_event, components["app_runtime"].listeners)
        self.assertEqual(
            sum(1 for listener in components["app_runtime"].listeners
                if getattr(listener, "__self__", None) is wiring), 1,
            "the wiring subscribes exactly once")
        pipeline = built.get("pipeline")
        self.assertIn("bind_context_hooks", pipeline.calls)
        self.assertIn("bind_turn_query_hook", pipeline.calls)
        self.assertIn("bind_enroll_hook", pipeline.calls)
        self.assertIs(pipeline.sources[0], components["link"])
        self.assertIs(components["link"].voice, components["voice"])
        built.close()

    def test_service_run_starts_and_closes_everything_once(self) -> None:
        components = fake_components()
        built = service_module.build_service(service_config(), components,
                                             config_data={"device": {}, "speech": {}})
        self.assertEqual(built.run(install_signals=False), 0)
        self.assertEqual(components["link"].started, 1)
        self.assertEqual(components["wake"].started, 1)
        self.assertEqual(components["server"].served, 1)
        self.assertEqual(components["server"].closed, 1)
        self.assertEqual(components["voice"].closed, 1)
        self.assertEqual(components["camera"].closed, 1)
        self.assertEqual(components["wake"].closed, 1)
        self.assertEqual(components["face_client"].starts, 1,
                         "the service owns the face worker process")
        self.assertGreaterEqual(components["face_client"].closes, 1)
        self.assertEqual(components["link"].closed, 1)
        # runtime.close() already closed these; the service close is idempotent.
        self.assertGreaterEqual(components["memory"].closed, 1)
        self.assertGreaterEqual(components["maintenance"].closed, 1)
        self.assertNotIn(built.get("wiring").on_event,
                         components["app_runtime"].listeners,
                         "the wiring unsubscribes on shutdown")

    def test_started_wiring_opens_the_session_from_the_voice_state(self) -> None:
        link = FakeLink()
        voice = FakeVoice(link)
        components = fake_components(link=link, voice=voice)
        built = service_module.build_service(service_config(), components,
                                             config_data={"device": {}, "speech": {}})
        runtime = built.get("runtime")
        self.assertIsNone(runtime.binding)
        voice.active = True
        voice.epoch = 4
        built.get("wiring").poll()
        binding = runtime.binding
        self.assertIsNotNone(binding)
        self.assertEqual(binding.epoch, 4)
        self.assertEqual(binding.connection_generation, 3)
        voice.active = False
        built.get("wiring").poll()
        self.assertIsNone(runtime.binding)
        built.close()

    def test_reply_done_turn_is_written_before_maintenance(self) -> None:
        link = FakeLink()
        voice = FakeVoice(link)
        components = fake_components(link=link, voice=voice)
        built = service_module.build_service(service_config(), components,
                                             config_data={"device": {}, "speech": {}})
        voice.active = True
        voice.epoch = 2
        built.get("wiring").poll()
        bus = components["app_runtime"]
        bus.emit("turn.started", "turn-1")
        bus.emit("reply.done", "turn-1",
                 {"result": {"input_text": "我对花生过敏", "reply_text": "记住了"}})
        bus.emit("turn.done", "turn-1")
        store = components["store"]
        self.assertEqual([row[1] for row in store.rows], ["user", "assistant"])
        user_row = store.rows[0][0]
        maintenance = components["maintenance"]
        self.assertEqual(maintenance.enqueued[0][0], user_row,
                         "maintenance cites the database user row id")
        self.assertEqual(built.get("runtime").status()["turn_index"], 1)
        built.close()

    def test_conversation_log_uses_the_memory_store_when_not_injected(self) -> None:
        memory = FakeMemory()
        components = fake_components(memory=memory)
        components.pop("store")
        built = service_module.build_service(service_config(), components,
                                             config_data={"device": {}, "speech": {}})
        self.assertIs(built.get("conversation_log")._store, memory.store)
        built.close()

    def test_disabled_features_are_reported_not_faked(self) -> None:
        built = service_module.build_service(
            service_config(enable_face=False, enable_memory=False),
            fake_components(face_client=None, memory=None, maintenance=None),
            config_data={"device": {}, "speech": {}})
        self.assertFalse(built.features["face"])
        self.assertFalse(built.features["memory"])
        self.assertEqual(built.reasons["face"], "disabled_by_flag")
        self.assertEqual(built.reasons["memory"], "disabled_by_flag")
        built.close()

    def test_missing_face_deployment_config_is_explicit(self) -> None:
        config = service_config(face_runtime_file=None, face_db_path=None)
        built = service_module.build_service(
            config, fake_components(face_client=None), config_data={"device": {}})
        self.assertFalse(built.features["face"])
        self.assertEqual(built.reasons["face"], "no_deployment_config")
        built.close()


class EntrypointTests(unittest.TestCase):
    def test_serve_never_touches_the_launcher(self) -> None:
        class FakeService:
            def __init__(self) -> None:
                self.ran = 0

            def run(self):
                self.ran += 1
                return 0

        fake_service = FakeService()
        with mock.patch.object(service_module, "build_service",
                               return_value=fake_service) as builder, \
                mock.patch.object(one_click.Launcher, "start",
                                  side_effect=AssertionError("launcher must not run")), \
                mock.patch.object(one_click.Launcher, "check",
                                  side_effect=AssertionError("launcher must not run")):
            code = run_agent.main(["--serve", "--port", "8099"])
        self.assertEqual(code, 0)
        self.assertEqual(fake_service.ran, 1)
        config = builder.call_args[0][0]
        self.assertEqual(config.port, 8099)
        self.assertEqual(config.device_port, 8765)

    def test_service_cli_accepts_the_launcher_flags(self) -> None:
        # The launcher spawns ``service.py --serve --config …``; the CLI must
        # accept exactly that shape and stay read-only with --check.
        with mock.patch.object(service_module, "build_service",
                               side_effect=AssertionError("must not construct")):
            code = service_module.main(["--serve", "--check", "--config", "cfg.json",
                                        "--port", "8081", "--device-port", "8766",
                                        "--no-face", "--no-memory"])
        self.assertEqual(code, 0)

    def test_serve_check_is_read_only(self) -> None:
        with mock.patch.object(service_module, "build_service",
                               side_effect=AssertionError("must not construct")):
            code = run_agent.main(["--serve", "--check"])
        self.assertEqual(code, 0)

    def test_legacy_runs_the_real_trial_entry(self) -> None:
        calls = []
        module = type("RunTrialModule", (), {})()
        module.main = lambda argv=None: calls.append(argv) or 5
        with mock.patch.dict(sys.modules, {"run_trial": module}):
            code = run_agent.main(["--legacy"])
        self.assertEqual(code, 5)
        self.assertEqual(calls, [[]])

    def test_launcher_mode_passes_flags_to_the_child(self) -> None:
        captured = {}

        class FakeLauncher:
            def __init__(self, *args, **kwargs):
                pass

            def start(self, specs, dry_run=False):
                captured["specs"] = specs
                captured["dry_run"] = dry_run
                return {"ok": True, "dry_run": dry_run, "services": [],
                        "reused": [], "would_start": []}

        with mock.patch.object(one_click, "Launcher", FakeLauncher):
            code = run_agent.main(["--dry-run", "--no-face", "--config",
                                   "cfg.json", "--port", "9123"])
        self.assertEqual(code, 0)
        self.assertTrue(captured["dry_run"])
        pc = [spec for spec in captured["specs"] if spec.name == "pc_service"][0]
        argv = list(pc.argv)
        self.assertIn("--no-face", argv)
        self.assertEqual(Path(argv[argv.index("--config") + 1]).name, "cfg.json")
        self.assertEqual(pc.port, 9123)


if __name__ == "__main__":
    unittest.main()
