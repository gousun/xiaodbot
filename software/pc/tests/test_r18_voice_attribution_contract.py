from __future__ import annotations

import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

import action_model  # noqa: F401 - ensures the frozen R16 import tree is resolved
import agent_decider
import agent_memory
import agent_runtime
import app_runtime
import device_ports
import face_registry
import host_wiring
import person_attribution
import trial_pipeline

SOURCE_ROOT = Path(trial_pipeline.__file__).resolve().parent


NAME_PROMPT = "请说出已录入的姓名。"
CONFIRM_PROMPT = "请说“确认”完成归属，或说“取消”。"
SUCCESS_PROMPT = "已确认记忆归属。"
# R18: the confirm turn itself only speaks a neutral processing prompt; the
# honest outcome is spoken after the source row was verified and committed.
PENDING_PROMPT = "正在确认记忆归属，请稍候。"
MODEL_REPLY = "云端普通回复。"


class _DecisionAdapter:
    """Synthetic typed model response consumed by the real AgentDecider."""

    def __init__(self) -> None:
        self.calls = []

    def decide(self, state, questions, *, images=None, timeout=None):
        del images, timeout
        text = str(state.get("text") or "")
        self.calls.append((text, tuple(questions)))
        attribution = "记忆归属" in text or "记在张三名下" in text
        return {
            key: {"noul": 1.0 if key == "memory_attribution" and attribution else 0.0}
            for key in questions
        }


class _FakeStream:
    def __init__(self, content: str) -> None:
        self.response = SimpleNamespace(status_code=200)
        self._event = SimpleNamespace(
            choices=[SimpleNamespace(delta=SimpleNamespace(content=content))],
            usage=None,
        )
        self.closed = False

    def __iter__(self):
        yield self._event

    def close(self):
        self.closed = True


class _FakeCloud:
    def __init__(self) -> None:
        self.calls = []
        self.chat = SimpleNamespace(
            completions=SimpleNamespace(create=self.create)
        )

    def create(self, **kwargs):
        self.calls.append(kwargs)
        return _FakeStream(__import__('json').dumps({'reply': MODEL_REPLY, 'end_session': False}) if kwargs.get('response_format') else MODEL_REPLY)


class _FakeVoice:
    """Synthetic live session and bounded speech ACKs; no device transport."""

    def __init__(self) -> None:
        self.acks = []
        self.agent_binding = None

    def status(self):
        return {"voice": {"session": {"active": True, "epoch": 17,
                                        "reason": "synthetic_wake"}}}

    def current_session_epoch(self):
        return 17

    def bind_agent_session(self, token, *, session_epoch, connection_generation):
        self.agent_binding = (token, session_epoch, connection_generation)

    def wait_for_trial_speech(self, turn_id, stage, cancel_event, timeout_sec):
        self.acks.append((turn_id, stage, timeout_sec))
        return not cancel_event.is_set()


class _FakeLink:
    def ota_connection(self):
        return {"token": "synthetic-link-token", "connection_generation": 9}

    def camera_snapshot(self):
        return {"allowed": True, "connection": {
            "ip": "127.0.0.1", "boot_id": "synthetic-boot",
            "connection_generation": 9, "token": "synthetic-link-token",
        }}


def _enroll_synthetic_person(registry) -> None:
    angles = face_registry.DEFAULT_REQUIRED_ANGLES
    dim = face_registry.DEFAULT_EMBEDDING_DIM
    samples = []
    for index, angle in enumerate(angles):
        vector = [0.0] * dim
        vector[index] = 1.0
        samples.append(face_registry.EnrollmentSample(
            angle=angle, embedding=vector, captured_at=float(index + 1)))
    registry.enroll_person("张三", samples, person_id="synthetic-person",
                           created_at=1.0)


class VoiceAttributionContractTests(unittest.TestCase):
    def setUp(self) -> None:
        for module in (agent_decider, agent_memory, agent_runtime, app_runtime,
                       device_ports, face_registry, host_wiring,
                       person_attribution, trial_pipeline):
            self.assertEqual(Path(module.__file__).resolve().parent,
                             SOURCE_ROOT,
                             "all pipeline/host modules must come from one candidate source tree")
        self._temp = tempfile.TemporaryDirectory(prefix="r17-attribution-contract-")
        root = Path(self._temp.name)
        self.backend = agent_memory.AgentMemoryBackend(str(root / "memory.db"))
        self.backend.initialize()
        self.backend.migrate()
        self.registry = face_registry.FaceRegistry(str(root / "faces.db"))
        _enroll_synthetic_person(self.registry)
        self.attribution = person_attribution.PersonAttribution(
            persons_provider=self.registry.list_persons)
        self.runtime = agent_runtime.AgentRuntime(
            face_client=None, memory=self.backend, attribution=self.attribution,
            clock=time.monotonic)
        self.voice = _FakeVoice()
        self.link = _FakeLink()
        self.cloud = _FakeCloud()
        self.pipeline = trial_pipeline.TrialPipeline(
            {"llm": {"model": "synthetic-model"}},
            action_base_url="http://127.0.0.1:1/v1", cloud_client=self.cloud)
        self.assertIs(type(self.pipeline), trial_pipeline.TrialPipeline)
        self.pipeline.bind_sources(device_link=self.link, voice=self.voice)
        self.pipeline.bind_session_epoch_provider(self.voice.current_session_epoch)
        self.adapter = _DecisionAdapter()
        self.decider = agent_decider.AgentDecider(adapter=self.adapter)
        self.pipeline.bind_decider(self.decider)
        self.bus = app_runtime.AppRuntime(self.pipeline)
        self.conversation_log = device_ports.StoreConversationLog(self.backend.store)
        self.wiring = host_wiring.HostWiring(
            runtime=self.runtime, pipeline=self.pipeline, voice=self.voice,
            link=self.link, event_bus=self.bus,
            conversation_log=self.conversation_log)
        self.wiring.attach()
        self.wiring.poll()
        self.speech_events: dict[str, str] = {}

        def capture(event):
            if event.get("type") == "reply.speech_ready":
                data = event.get("data")
                if isinstance(data, dict) and isinstance(data.get("reply_text"), str):
                    self.speech_events[str(event.get("turn_id"))] = data["reply_text"]

        self.bus.add_event_listener(capture)
        self.addCleanup(self._close)

    def _close(self) -> None:
        try:
            self.bus.close(timeout=3.0)
        finally:
            self.wiring.stop(timeout=0.2)
            self.runtime.end_session("test_cleanup")
            self.decider.close(timeout=1.0)
            self.registry.close()
            self.backend.close(timeout=2.0)
            self._temp.cleanup()

    def run_voice_turn(self, text: str) -> tuple[str, dict]:
        turn_id = self.bus.submit(text, source="voice")
        row = self.bus.wait_turn(turn_id, timeout=4.0)
        self.assertIsNotNone(row, "AppRuntime voice turn did not finish")
        self.assertEqual(row.get("status"), "done")
        self.assertIn(turn_id, self.speech_events,
                      "actual TrialPipeline did not emit reply.speech_ready")
        return turn_id, row

    def start_voice_attribution(self) -> str:
        turn_id, _row = self.run_voice_turn("把这段记忆记在张三名下")
        self.assertIn("memory_attribution", self.adapter.calls[0][1])
        self.assertEqual(self.runtime.attribution_status()["state"], "await_name")
        return turn_id

    def test_typed_decision_speaks_fixed_name_prompt(self) -> None:
        turn_id = self.start_voice_attribution()
        state = self.runtime.attribution_status()
        # The triggering request itself must not be consumed as a candidate
        # person's name before the user has heard the program prompt.
        with self.subTest("trigger-stays-in-name-request-state"):
            self.assertEqual(state["prompt"], NAME_PROMPT)
        with self.subTest("name-request-is-actual-voice-output"):
            self.assertEqual(self.speech_events[turn_id], NAME_PROMPT)

    def test_name_turn_speaks_fixed_confirmation_prompt(self) -> None:
        self.start_voice_attribution()
        name_turn, _row = self.run_voice_turn("张三")
        self.assertEqual(self.runtime.attribution_status()["state"], "await_confirm")
        self.assertEqual(self.speech_events[name_turn], CONFIRM_PROMPT)

    def test_confirmation_turn_speaks_success_only_after_commit(self) -> None:
        self.start_voice_attribution()
        self.run_voice_turn("张三")
        confirm_turn, _row = self.run_voice_turn("确认")
        self.assertEqual(self.runtime.attribution_status()["state"], "bound")
        with self.subTest("pre-commit-speech-is-neutral"):
            self.assertEqual(self.speech_events[confirm_turn], PENDING_PROMPT)
        with self.subTest("real-outcome-follows-commit"):
            self.assertEqual(self.runtime.program_speech().get("text"),
                             SUCCESS_PROMPT)

    def test_ordinary_voice_chat_uses_real_pipeline_reply(self) -> None:
        turn_id, row = self.run_voice_turn("你好")
        self.assertEqual(self.runtime.attribution_status()["state"], "idle")
        self.assertEqual(self.speech_events[turn_id], MODEL_REPLY)
        self.assertEqual(row["result"]["reply_text"], MODEL_REPLY)


if __name__ == "__main__":
    unittest.main(verbosity=2)
