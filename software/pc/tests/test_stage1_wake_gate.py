"""Stage-1 integration test: continuous sessions keep the camera wake gate."""
from __future__ import annotations

import unittest

from wake_rtc_session import WakeRtcSessionCoordinator


class FakeVoice:
    def __init__(self) -> None:
        self.active = True
        self.epoch = 1
        self.phase = "idle"

    def status(self) -> dict:
        return {"ok": True, "voice": {
            "phase": self.phase, "device_playback_busy": False,
            "session": {"active": self.active, "epoch": self.epoch,
                        "mode": "continuous", "unbounded": True,
                        "remaining_ms": None, "turn_active": False}}}


class FakeLink:
    def rtc_camera_snapshot(self) -> dict:
        return {"allowed": True, "supported": True,
                "session_id": "sess-1", "connection_generation": 7}

    def status(self) -> dict:
        return {"device": {"capabilities": ["wake_word"]}}


class FakeCamera:
    def __init__(self) -> None:
        self.started = 0
        self.stopped = 0
        self.active = False

    def status(self) -> dict:
        return {"active": self.active, "phase": "running" if self.active else "stopped"}

    def start(self):
        self.started += 1
        self.active = True
        return 200, {"ok": True}

    def stop(self, manual: bool = False):
        del manual
        self.stopped += 1
        self.active = False
        return 200, {"ok": True}


class FakeLease:
    def __init__(self) -> None:
        self.starts = 0
        self.refreshes = 0
        self.stops = 0

    def start(self) -> bool:
        self.starts += 1
        return True

    def refresh(self) -> bool:
        self.refreshes += 1
        return True

    def stop(self) -> bool:
        self.stops += 1
        return True


class FakePipeline:
    def __init__(self) -> None:
        self.clears = 0

    def clear_frames(self) -> None:
        self.clears += 1


class WakeGateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.voice = FakeVoice()
        self.link = FakeLink()
        self.camera = FakeCamera()
        self.lease = FakeLease()
        self.pipeline = FakePipeline()
        self.coordinator = WakeRtcSessionCoordinator(
            self.voice, self.link, self.camera, None, self.pipeline,
            transport="http", camera_lease=self.lease)

    def test_continuous_session_opens_the_camera_gate(self) -> None:
        self.coordinator._tick()  # noqa: SLF001 - one deterministic poll
        self.assertEqual(self.camera.started, 1)
        self.assertEqual(self.lease.starts, 1)
        # The reference reports "camera_starting" until the next poll confirms it.
        self.coordinator._tick()  # noqa: SLF001
        status = self.coordinator.status()
        self.assertEqual(status["phase"], "camera_active")
        self.assertEqual(status["epoch"], 1)
        self.assertIsNone(self.voice.status()["voice"]["session"]["remaining_ms"])

    def test_cancel_closes_the_gate_and_releases_the_lease(self) -> None:
        self.coordinator._tick()  # noqa: SLF001
        self.coordinator._tick()  # noqa: SLF001
        self.voice.active = False
        self.coordinator._tick()  # noqa: SLF001
        self.assertEqual(self.camera.stopped, 1)
        self.assertEqual(self.pipeline.clears, 1)
        self.assertEqual(self.lease.stops, 1)
        self.assertEqual(self.coordinator.status()["phase"], "stopped")

    def test_playback_pauses_camera_start(self) -> None:
        self.voice.phase = "playing"
        self.coordinator._tick()  # noqa: SLF001
        self.assertEqual(self.camera.started, 0)
        self.assertEqual(self.coordinator.status()["phase"], "paused")


if __name__ == "__main__":
    unittest.main()
