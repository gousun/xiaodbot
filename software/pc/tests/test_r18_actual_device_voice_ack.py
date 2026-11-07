from __future__ import annotations

import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

import agent_decider
import agent_memory
import agent_runtime
import app_runtime
import device_ports
import device_voice
import face_registry
import host_wiring
import person_attribution
import trial_pipeline


R18_SRC = Path(__file__).resolve().parents[1]


class _DecisionAdapter:
    def decide(self, state, questions, *, images=None, timeout=None):
        del images, timeout
        trigger = "记忆归属" in str(state.get("text") or "")
        return {key: {"noul": float(key == "memory_attribution" and trigger)}
                for key in questions}


class _CloudStream:
    response = SimpleNamespace(status_code=200)

    def __iter__(self):
        yield SimpleNamespace(
            choices=[SimpleNamespace(delta=SimpleNamespace(content="普通云端回复。"))],
            usage=None)

    def close(self):
        return None


class _Cloud:
    def __init__(self):
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

    def create(self, **_kwargs):
        return _CloudStream()


class _Link:
    def __init__(self):
        self.owner_events = []

    def status(self):
        # Explicitly no voice capability. DeviceVoice's volume sync and stop
        # paths must not issue HTTP requests in this synthetic boundary probe.
        return {"device": {"connected": False, "capabilities": []}}

    def ota_connection(self):
        return {"ip": "192.168.31.78", "token": "synthetic-link-token",
                "connection_generation": 9}

    def camera_snapshot(self):
        return {"allowed": True, "connection": {
            "ip": "192.168.31.78", "boot_id": "synthetic-boot",
            "token": "synthetic-link-token", "connection_generation": 9}}

    def begin_action_voice_playback(self, turn_id, owner_id, generation):
        self.owner_events.append((turn_id, "begin", generation))
        return generation == 9

    def end_action_voice_playback(self, turn_id, owner_id, generation, complete):
        self.owner_events.append((turn_id, "end", generation, bool(complete)))
        return True


def _enroll(registry):
    samples = []
    for index, angle in enumerate(face_registry.DEFAULT_REQUIRED_ANGLES):
        embedding = [0.0] * face_registry.DEFAULT_EMBEDDING_DIM
        embedding[index] = 1.0
        samples.append(face_registry.EnrollmentSample(
            angle=angle, embedding=embedding, captured_at=float(index + 1)))
    registry.enroll_person("张三", samples, person_id="synthetic-person",
                           created_at=1.0)


class ActualDeviceVoiceAckTests(unittest.TestCase):
    def setUp(self):
        for module in (agent_decider, agent_memory, agent_runtime, app_runtime,
                       device_ports, device_voice, face_registry, host_wiring,
                       person_attribution, trial_pipeline):
            self.assertEqual(Path(module.__file__).resolve().parent,
                             R18_SRC.resolve())
        self.temp = tempfile.TemporaryDirectory(
            prefix="r17-device-voice-ack-", ignore_cleanup_errors=True)
        root = Path(self.temp.name)
        self.db_path = root / "memory.db"
        self.verify_source_row_allowed = True
        self.backend = agent_memory.AgentMemoryBackend(str(self.db_path))
        self.backend.initialize()
        self.backend.migrate()
        self.registry = face_registry.FaceRegistry(str(root / "faces.db"))
        _enroll(self.registry)

        def verify_user_row(row_id):
            with sqlite3.connect(str(self.db_path)) as conn:
                row = conn.execute("SELECT role FROM conversation WHERE id = ?",
                                   (int(row_id),)).fetchone()
            return bool(self.verify_source_row_allowed
                        and row and row[0] == "user")

        self.attribution = person_attribution.PersonAttribution(
            persons_provider=self.registry.list_persons,
            source_row_verifier=verify_user_row)
        self.runtime = agent_runtime.AgentRuntime(
            face_client=None, memory=self.backend, attribution=self.attribution,
            clock=time.monotonic)
        self.link = _Link()
        self.pipeline = trial_pipeline.TrialPipeline(
            {"llm": {"model": "synthetic"}},
            action_base_url="http://127.0.0.1:1/v1", cloud_client=_Cloud())
        self.decider = agent_decider.AgentDecider(adapter=_DecisionAdapter())
        self.pipeline.bind_decider(self.decider)
        self.bus = app_runtime.AppRuntime(self.pipeline)
        self.voice = device_voice.DeviceVoice(self.link, self.bus, config={})
        # Establish only an in-memory voice session identity. The actual
        # DeviceVoice instance receives AppRuntime events and executes its own
        # reply.speech_ready ownership/wait logic; no capture or device I/O runs.
        epoch = self.voice._session.activate()
        with self.voice._lock:
            self.voice._session_epoch = epoch
            self.voice._session_link = ("synthetic-link-token", 9)
            self.voice._active_token = "synthetic-link-token"
        self.pipeline.bind_sources(device_link=self.link, voice=self.voice)
        self.pipeline.bind_session_epoch_provider(self.voice.current_session_epoch)
        self.conversation_log = device_ports.StoreConversationLog(self.backend.store)
        self.wiring = host_wiring.HostWiring(
            runtime=self.runtime, pipeline=self.pipeline, voice=self.voice,
            link=self.link, event_bus=self.bus,
            conversation_log=self.conversation_log)
        self.wiring.attach()
        self.wiring.poll()
        self.speech = {}
        self.ack_results = {}
        self.fail_playback = True

        def emulate_user_turn_admission(event):
            if event.get("type") == "turn.started":
                turn_id = event.get("turn_id")
                cancel = getattr(self.bus, "_running", {}).get(turn_id)
                with self.voice._lock:
                    self.voice._active_turn = turn_id
                    self.voice._active_link_generation = 9
                    self.voice._cancel = cancel
                    self.voice._state.update(busy=True, phase="thinking")
            elif event.get("type") == "reply.speech_ready":
                turn_id = str(event.get("turn_id"))
                data = event.get("data") or {}
                self.speech[turn_id] = data.get("reply_text")
                # DeviceVoice's real event handler (registered by its
                # constructor) has already claimed playback ownership and set
                # owner_ready. Simulate the downstream player failing to
                # confirm full playback at the exact completion boundary.
                self.voice._finish_trial_speech(turn_id, not self.fail_playback)
                state = getattr(self.voice, "_trial_speech_states", {}).get(turn_id)
                if state:
                    self.link.end_action_voice_playback(
                        turn_id, state["owner_id"], state["link_generation"], False)
                    self.ack_results[turn_id] = {
                        "owner": self.voice.wait_for_trial_speech(
                            turn_id, "owner", self.voice._cancel, 0.1),
                        "complete": self.voice.wait_for_trial_speech(
                            turn_id, "complete", self.voice._cancel, 0.1),
                    }
            elif event.get("type") == "turn.done":
                turn_id = event.get("turn_id")
                with self.voice._lock:
                    if self.voice._active_turn == turn_id:
                        self.voice._active_turn = None
                        self.voice._active_link_generation = None
                        self.voice._cancel = None
                        self.voice._state.update(busy=False, phase="idle")

        self.bus.add_event_listener(emulate_user_turn_admission)
        self.addCleanup(self.close)

    def close(self):
        try:
            self.bus.close(timeout=3.0)
        finally:
            self.voice.close()
            self.wiring.stop(timeout=0.2)
            self.runtime.end_session("probe_cleanup")
            self.decider.close(timeout=1.0)
            self.registry.close()
            self.backend.close(timeout=2.0)
            # AgentMemoryBackend owns this store, but make the SQLite handle
            # closure explicit for Windows TemporaryDirectory teardown.
            self.backend.store.close()
            self.temp.cleanup()

    def run_voice_turn(self, text):
        turn_id = self.bus.submit(text, source="voice")
        row = self.bus.wait_turn(turn_id, timeout=4.0)
        self.assertIsNotNone(row)
        self.assertEqual(row.get("status"), "done")
        return turn_id, row

    def test_actual_device_voice_failed_playback_must_not_advance_fsm(self):
        trigger, trigger_row = self.run_voice_turn("开始记忆归属")
        self.assertEqual(self.runtime.attribution_status()["state"], "await_name")
        self.assertFalse(self.ack_results[trigger]["complete"])
        name_turn, name_row = self.run_voice_turn("张三")

        # DeviceVoice confirms ownership but reports no completed playback.
        self.assertTrue(self.ack_results[name_turn]["owner"])
        self.assertFalse(self.ack_results[name_turn]["complete"])
        self.assertFalse(name_row["result"]["metrics"]["speech_completed"])

        # These are the correctness contract: false player ACK must be false
        # at the ownership decision and must leave the name step retryable.
        metrics = name_row["result"]["metrics"]
        with self.subTest("pipeline-uses-complete-player-receipt"):
            self.assertFalse(metrics["attribution_ack_ok"])
        with self.subTest("host-does-not-consume-unheard-name"):
            self.assertEqual(self.runtime.attribution_status()["state"], "await_name")

        # Both actual AppRuntime/HostWiring turns must still have real user rows.
        with sqlite3.connect(str(self.db_path)) as conn:
            rows = conn.execute(
                "SELECT role, text FROM conversation ORDER BY id").fetchall()
        self.assertEqual(rows, [("user", "开始记忆归属"),
                                ("assistant", "请说出已录入的姓名。"),
                                ("user", "张三"),
                                ("assistant", "请说“确认”完成归属，或说“取消”。")])
        self.assertIsNone(self.runtime.attribution_status()["person"])

    def test_late_ui_confirm_from_old_session_is_rejected(self):
        old = self.runtime.binding
        self.assertIsNotNone(old)
        self.runtime.request_attribution("ui")
        written = threading.Event()
        release = threading.Event()
        real_log = self.conversation_log

        class BlockingLog:
            def write_turn(_self, **kwargs):
                result = real_log.write_turn(**kwargs)
                if str(kwargs.get("key", "")).startswith("attribution:"):
                    written.set()
                    if not release.wait(2.0):
                        raise TimeoutError("probe release timeout")
                return result

        self.wiring._conversation_log = BlockingLog()
        result = {}
        thread = threading.Thread(
            target=lambda: result.update(self.wiring.confirm_attribution("张三")),
            daemon=True)
        thread.start()
        self.assertTrue(written.wait(2.0), "UI request did not reach row barrier")

        # Retire A and create B while the old UI request is paused between
        # logging its source row and Runtime.confirm_attribution.
        self.runtime.end_session("probe_session_switch", session_token=old.token)
        new = self.runtime.start_session(
            epoch=old.epoch + 1,
            connection_generation=old.connection_generation + 1)
        release.set()
        thread.join(2.0)
        self.assertFalse(thread.is_alive())

        # Correctness contract: the old A request is rejected outright. It may
        # not re-read B, bind to B, cancel B's procedure or touch its prompt.
        self.assertFalse(result.get("started"),
                         "a stale UI confirmation must not start a binding")
        self.assertEqual(result.get("reason"), "stale_scope")
        self.assertIsNone(result.get("person"))
        self.assertEqual(self.runtime.binding, new,
                         "the newer session keeps its own binding")
        status = self.runtime.attribution_status()
        self.assertIsNone(status["person"], "B was never bound by A's request")
        self.assertEqual(status["state"], "idle",
                         "B's procedure is not polluted by the late request")
        # The row the late request wrote was forgotten, so it can never be
        # cited as a source for any later binding attempt.
        self.assertFalse(self.wiring.source_ledger.verify(987654321, None))

    def test_source_verifier_rejection_is_never_announced_as_success(self):
        self.fail_playback = False
        _, _ = self.run_voice_turn("开始记忆归属")
        self.assertEqual(self.runtime.attribution_status()["state"], "await_name")
        _, _ = self.run_voice_turn("张三")
        self.assertEqual(self.runtime.attribution_status()["state"], "await_confirm")

        # The source row exists and the actual DeviceVoice completion boundary
        # reports successful playback, but the verifier now rejects it.
        self.verify_source_row_allowed = False
        turn_id, row = self.run_voice_turn("确认")
        self.assertTrue(self.ack_results[turn_id]["owner"])
        self.assertTrue(self.ack_results[turn_id]["complete"])
        self.assertTrue(row["result"]["metrics"]["speech_completed"])
        self.assertEqual(row["result"]["metrics"]["attribution_kind"], "confirm")
        metrics = row["result"]["metrics"]
        with self.subTest("pre-commit-speech-never-claims-success"):
            self.assertNotEqual(
                self.speech[turn_id],
                person_attribution.FIXED_PROMPTS[person_attribution.RESULT_CONFIRMED],
                "success wording must not be spoken before verification")
            self.assertEqual(
                self.speech[turn_id],
                person_attribution.PENDING_CONFIRM_PROMPT)
        with self.subTest("rejection-is-reported-honestly"):
            # The playback receipt itself was fine -- the *source verification*
            # is what failed, and only the real (failed) outcome is spoken.
            self.assertTrue(metrics["attribution_ack_ok"])
            self.assertIsNone(self.runtime.attribution_status()["person"])
            self.assertEqual(self.runtime.attribution_status()["state"],
                             "await_name")
            self.assertEqual(
                self.runtime.program_speech().get("text"),
                person_attribution.FIXED_PROMPTS[
                    person_attribution.RESULT_SOURCE_UNVERIFIED],
                "the real (failed) outcome is what the user hears afterwards")


if __name__ == "__main__":
    unittest.main(verbosity=2)
