"""R14-5: camera source identity, clock domain, PC-UUID bridge, action admission.

* a frame keeps the connection identity the camera captured: an old
  generation/token can never be re-stamped with the new PC session UUID;
* the face worker client judges frame age on the same (monotonic) clock the
  frames use;
* the enrollment speaker is addressed by the non-secret PC UUID while the ESP
  auth token stays inside DeviceVoice;
* an action is admitted only when its own generation/session and the host head
  ownership are valid, in the same lock that queues it.
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import agent_runtime  # noqa: E402
import device_ports  # noqa: E402
import host_ports  # noqa: E402
import host_wiring  # noqa: E402
from face_worker_client import (  # noqa: E402
    FaceRuntimeConfig,
    FaceWorkerClient,
    FrameRequest,
)
from test_prompt_receipts import (  # noqa: E402
    FakeDevice,
    FakeLinkForVoice,
    FakeTransportVoice,
    arm_session,
)

PC_TOKEN = "pc-uuid-0123456789abcdef0123456789ab"
ESP_TOKEN = "esp-auth-token-7f3a"


class FakeFrame:
    def __init__(self, *, sequence: int, now: float, identity) -> None:
        self.jpeg = b"\xff\xd8frame"
        self.width = 640
        self.height = 480
        self.sequence = sequence
        self.frame_age_ms = 20
        self.fetched_at = now
        self.connection_identity = identity
        self.transport = "http_legacy"


class FakePipeline:
    def on_frame(self, frame):
        pass

    def bind_context_hooks(self, **kwargs):
        pass


class FakeLink:
    def __init__(self, *, token=ESP_TOKEN, generation=3) -> None:
        self.connection = {"ip": "10.0.0.9", "token": token,
                           "connection_generation": generation}

    def ota_connection(self):
        return dict(self.connection)


class FakeVoiceState:
    def __init__(self, *, active=True, epoch=5) -> None:
        self.active = active
        self.epoch = epoch

    def status(self):
        return {"ok": True, "voice": {"session": {
            "active": self.active, "epoch": self.epoch,
            "reason": "wake" if self.active else "idle"}}}

    def bind_agent_session(self, token, *, session_epoch, connection_generation):
        self.bound = (token, session_epoch, connection_generation)
        return True


class FrameSourceIdentityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.link = FakeLink()
        self.voice = FakeVoiceState()
        self.runtime = agent_runtime.AgentRuntime(
            face_client=None, clock=lambda: 500.0)
        self.wiring = host_wiring.HostWiring(
            runtime=self.runtime, pipeline=FakePipeline(), voice=self.voice,
            link=self.link, clock=lambda: 500.0)
        self.wiring.poll()
        self.assertIsNotNone(self.runtime.binding)
        self.binding = self.runtime.binding

    def tearDown(self) -> None:
        self.wiring.detach()
        self.runtime.close(1.0)

    def frame(self, identity, sequence=1):
        return FakeFrame(sequence=sequence, now=500.0, identity=identity)

    def test_matching_source_identity_is_forwarded(self) -> None:
        result = self.wiring.on_camera_frame(self.frame((ESP_TOKEN, 3)))
        self.assertTrue(result.get("submitted") or result.get("reason") == "face_disabled")

    def test_old_generation_frame_is_rejected_even_if_link_matches(self) -> None:
        result = self.wiring.on_camera_frame(self.frame((ESP_TOKEN, 2)))
        self.assertFalse(result["submitted"])
        self.assertEqual(result["reason"], "stale_source",
                         "the camera's own generation must gate the frame")

    def test_other_connection_token_is_rejected(self) -> None:
        result = self.wiring.on_camera_frame(self.frame(("someone-else", 3)))
        self.assertEqual(result["reason"], "stale_source")

    def test_voice_gets_the_pc_uuid_binding_after_start(self) -> None:
        self.assertEqual(self.voice.bound[0], self.binding.token)
        self.assertEqual(self.voice.bound[1:], (self.binding.epoch,
                                                self.binding.connection_generation))


class PromptBridgeTests(unittest.TestCase):
    """Real DeviceVoice + fake transport, two *different* synthetic identities."""

    def setUp(self) -> None:
        self.device = FakeDevice()
        self.voice = FakeTransportVoice(FakeLinkForVoice(token=ESP_TOKEN), self.device)
        self.addCleanup(self.voice.close)
        arm_session(self.voice, epoch=7, token=ESP_TOKEN, generation=3)
        self.assertTrue(self.voice.bind_agent_session(
            PC_TOKEN, session_epoch=7, connection_generation=3))

    def play(self) -> None:
        self.voice._maybe_play_enrollment_prompt(
            __import__("threading").Event(), 3, 3, 7)

    def test_prompt_is_queued_by_pc_uuid_and_plays(self) -> None:
        accepted, job = self.voice.submit_enrollment_prompt(
            "请正对镜头", session_token=PC_TOKEN, connection_generation=3,
            session_epoch=7)
        self.assertTrue(accepted, job)
        self.play()
        self.assertEqual(self.voice.enrollment_prompt_status(job)["state"], "done")
        self.assertGreater(self.device.total_played, 0)

    def test_unbound_old_pc_uuid_queues_nothing(self) -> None:
        accepted, reason = self.voice.submit_enrollment_prompt(
            "旧会话提示", session_token="pc-uuid-old", connection_generation=3,
            session_epoch=7)
        self.assertFalse(accepted)
        self.assertEqual(reason, "stale_session")
        self.assertEqual(self.device.starts, 0)

    def test_bound_uuid_dies_with_its_session(self) -> None:
        # A new session epoch invalidates the binding without needing a rebind.
        arm_session(self.voice, epoch=8, token=ESP_TOKEN, generation=3)
        accepted, reason = self.voice.submit_enrollment_prompt(
            "旧提示", session_token=PC_TOKEN, connection_generation=3,
            session_epoch=7)
        self.assertFalse(accepted)
        self.assertEqual(reason, "stale_session")
        self.assertEqual(self.device.starts, 0)

    def test_public_prompt_status_never_exposes_the_esp_token(self) -> None:
        accepted, job = self.voice.submit_enrollment_prompt(
            "提示", session_token=PC_TOKEN, connection_generation=3,
            session_epoch=7)
        self.assertTrue(accepted)
        payload = json.dumps(self.voice.enrollment_prompt_status(job),
                             ensure_ascii=False)
        self.assertNotIn(ESP_TOKEN, payload)
        self.assertNotIn(ESP_TOKEN, json.dumps(self.voice.proactive_status()))
        self.assertNotIn(ESP_TOKEN, json.dumps(self.voice.status()))


class FakeChild:
    """Minimal worker child for the clock-domain check."""

    def __init__(self) -> None:
        self.stdin = self
        self.stdout = _Pipe(b'{"type": "ready", "model": "fake"}\n')
        self.stderr = _Pipe(b"")
        self.writes = []
        self.returncode = None

    def write(self, data):
        self.writes.append(data)

    def flush(self):
        pass

    def poll(self):
        return self.returncode

    def terminate(self):
        self.returncode = 0

    def kill(self):
        self.returncode = -9

    def wait(self, timeout=None):
        return self.returncode


class _Pipe:
    def __init__(self, payload: bytes) -> None:
        self._payload = payload

    def readline(self, limit=-1):
        data, self._payload = self._payload, b""
        return data

    def read(self, size=-1):
        data, self._payload = self._payload, b""
        return data

    def close(self):
        pass


def make_client(tmp: Path, *, now_fn) -> FaceWorkerClient:
    """Client with a live-looking (but childless) session for the age check."""
    config = FaceRuntimeConfig(python_exe=sys.executable, model_root=str(tmp),
                               skip_hash=True)
    client = FaceWorkerClient(config, worker_script=str(tmp / "fake_worker.py"),
                              now_fn=now_fn, start_timeout_s=2.0,
                              response_timeout_s=2.0)
    client._running = True
    client._proc = FakeChild()
    client._gen_proc = client._proc
    assert client.start_session("sess", 1) == "ok"
    return client


class ClockDomainTests(unittest.TestCase):
    def test_monotonic_capture_time_is_fresh_with_a_monotonic_client_clock(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            client = make_client(Path(raw), now_fn=time.monotonic)
            self.addCleanup(client.close)
            request = FrameRequest("req-mono", "sess", 1, 1, time.monotonic(),
                                   "A" * 1024)
            self.assertEqual(client.submit_frame(request), "sent")

    def test_monotonic_capture_time_is_stale_with_a_wall_clock_client(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            client = make_client(Path(raw), now_fn=time.time)
            self.addCleanup(client.close)
            request = FrameRequest("req-mono", "sess", 1, 2, time.monotonic(),
                                   "A" * 1024)
            self.assertEqual(client.submit_frame(request), "stale_frame",
                             "the two clock domains must not be mixed")


class FakeActionLink:
    def __init__(self) -> None:
        import threading

        self._lock = threading.RLock()
        self._seq = 0
        self._epoch = 1
        self._diag_connection_generation = 3
        self._device = {"connected": True, "session_id": ESP_TOKEN}
        self._manual = {"enabled": False}
        self._provisioning = False
        self._ota_maintenance = False
        self.queued = []

    def _queue_command(self, op, payload):
        self._seq += 1
        self.queued.append((op, payload))
        return True

    def status(self):
        return {"ok": True, "device": dict(self._device)}


class ActionAdmissionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.link = FakeActionLink()
        self.dispatcher = device_ports.DeviceLinkActionDispatcher(self.link)
        self.spec = {
            "type": "action", "request_id": "center-1",
            "session_token": PC_TOKEN, "connection_generation": 3,
            "name": "head_center", "duration_ms": 800, "loop": False,
            "keyframes": [{"t": 0, "joints": {"head_lift": 60}},
                          {"t": 800, "joints": {"head_lift": 60}}],
        }

    def test_admission_accepts_the_live_generation(self) -> None:
        self.assertEqual(self.dispatcher.admission(PC_TOKEN, 3), (True, "ok"))
        self.assertIsNotNone(self.dispatcher.dispatch(dict(self.spec)))
        self.assertEqual(len(self.link.queued), 1)

    def test_old_generation_is_rejected_before_queueing(self) -> None:
        self.assertEqual(self.dispatcher.admission(PC_TOKEN, 2),
                         (False, "stale_connection"))
        spec = dict(self.spec, connection_generation=2)
        self.assertIsNone(self.dispatcher.dispatch(spec))
        self.assertEqual(self.link.queued, [])

    def test_manual_mode_and_ota_block_the_action(self) -> None:
        self.link._manual = {"enabled": True}
        self.assertEqual(self.dispatcher.admission(PC_TOKEN, 3),
                         (False, "manual_mode"))
        self.link._manual = {"enabled": False}
        self.link._ota_maintenance = True
        self.assertEqual(self.dispatcher.admission(PC_TOKEN, 3),
                         (False, "ota_maintenance"))
        self.assertIsNone(self.dispatcher.dispatch(dict(self.spec)))
        self.assertEqual(self.link.queued, [])

    def test_disconnected_or_missing_session_blocks(self) -> None:
        self.link._device = {"connected": False, "session_id": ESP_TOKEN}
        self.assertEqual(self.dispatcher.admission(PC_TOKEN, 3),
                         (False, "disconnected"))
        self.link._device = {"connected": True, "session_id": ""}
        self.assertEqual(self.dispatcher.admission(PC_TOKEN, 3),
                         (False, "no_session"))

    def test_head_owner_guard(self) -> None:
        owned = {"value": False}
        self.dispatcher.set_owner_check(lambda token, generation: owned["value"])
        self.assertEqual(self.dispatcher.admission(PC_TOKEN, 3),
                         (False, "head_not_owned"))
        owned["value"] = True
        self.assertEqual(self.dispatcher.admission(PC_TOKEN, 3), (True, "ok"))


if __name__ == "__main__":
    unittest.main()
