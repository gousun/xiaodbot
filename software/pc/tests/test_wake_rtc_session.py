import unittest

from wake_rtc_session import WakeCameraLease, WakeRtcSessionCoordinator
from trial_pipeline import TrialApiRouter
from rtc_camera import TrialCamera


class _Voice:
    def __init__(self, active=False, phase="idle", epoch=1):
        self.active = active
        self.phase = phase
        self.epoch = epoch

    def status(self):
        return {"voice": {"phase": self.phase, "device_playback_busy": False,
                          "session": {"active": self.active, "epoch": self.epoch}}}


class _Link:
    def __init__(self):
        self.session = "sess-a"
        self.generation = 1
        self.allowed = True

    def rtc_camera_snapshot(self):
        return {"allowed": self.allowed, "supported": True,
                "session_id": self.session, "connection_generation": self.generation}

    def status(self):
        return {"device": {"capabilities": ["camera_rtc", "wake_word"]}}


class _Receiver:
    def __init__(self, events):
        self.events = events
        self.phase = "stopped"

    def start(self):
        self.events.append("rtc_start")
        self.phase = "connecting"
        return 202, {"phase": self.phase}

    def refresh_lease(self):
        self.events.append("lease_refresh")
        return True

    def status(self):
        return {"phase": self.phase}

    def stop(self, *, reason="stopped"):
        self.events.append("rtc_stop")
        self.phase = "stopped"
        return 200, {}


class _Camera:
    def __init__(self, events):
        self.events = events
        self.active = False

    def status(self):
        return {"active": self.active}

    def start(self):
        self.events.append("camera_start")
        self.active = True
        return 202, {"phase": "running"}

    def stop(self, *, manual=True):
        self.events.append("camera_stop")
        self.active = False
        return 200, {"phase": "stopped"}


class _Pipeline:
    def __init__(self, events):
        self.events = events

    def clear_frames(self):
        self.events.append("frames_clear")


class WakeRtcSessionCoordinatorTests(unittest.TestCase):
    def setUp(self):
        self.events = []
        self.voice = _Voice()
        self.link = _Link()
        self.camera = _Camera(self.events)
        self.receiver = _Receiver(self.events)
        self.pipeline = _Pipeline(self.events)
        self.coordinator = WakeRtcSessionCoordinator(
            self.voice, self.link, self.camera, self.receiver, self.pipeline)

    def test_idle_does_not_start_peer_or_camera(self):
        self.coordinator._tick()
        self.assertEqual(self.events, [])

    def test_active_epoch_starts_once_but_defers_camera_while_recording(self):
        self.voice.active = True
        self.voice.phase = "recording"
        self.coordinator._tick()
        self.assertEqual(self.events, ["rtc_start"])
        self.voice.phase = "thinking"
        self.coordinator._tick()
        self.assertEqual(self.events.count("rtc_start"), 1)
        self.assertEqual(self.events.count("camera_start"), 1)

    def test_session_end_stops_camera_before_peer_and_clears_frames(self):
        self.voice.active = True
        self.voice.phase = "thinking"
        self.coordinator._tick()
        self.events.clear()
        self.voice.active = False
        self.coordinator._tick()
        self.assertEqual(self.events[:3], ["camera_stop", "frames_clear", "rtc_stop"])

    def test_manual_stop_suppresses_same_epoch_auto_restart(self):
        self.voice.active = True
        self.voice.phase = "thinking"
        self.coordinator._tick()
        self.events.clear()
        self.coordinator.suppress_current_epoch()
        self.camera.stop()
        self.coordinator._tick()
        self.assertNotIn("rtc_start", self.events)
        self.assertNotIn("camera_start", self.events)

    def test_identity_change_fails_closed_without_reconnect_same_epoch(self):
        self.voice.active = True
        self.voice.phase = "thinking"
        self.coordinator._tick()
        self.link.session = "sess-b"
        self.link.generation = 2
        self.coordinator._tick()
        self.assertEqual(self.events.count("rtc_start"), 1)
        self.assertIn("camera_stop", self.events)
        self.assertIn("rtc_stop", self.events)

    def test_failure_diagnostic_is_safe_and_survives_teardown(self):
        events = []

        class FailedLease:
            def start(self):
                return False

            def refresh(self):
                return False

            def stop(self):
                events.append("lease_close")

        coordinator = WakeRtcSessionCoordinator(
            self.voice, self.link, self.camera, self.receiver, self.pipeline,
            transport="http", camera_lease=FailedLease())
        self.voice.active = True
        self.voice.phase = "thinking"
        coordinator._tick()
        failure = coordinator.status()
        self.assertEqual(failure["phase"], "failed")
        self.assertEqual(failure["last_reason"], "lease_start_failed")
        self.assertTrue(failure["attempted"])
        self.assertTrue(failure["failed"])
        self.assertFalse(failure["lease_queued"])
        self.assertEqual(failure["camera_start_attempts"], 0)
        self.assertTrue(set(failure).isdisjoint({"session", "session_id", "token",
                                                 "negotiation_id", "ip", "sdp"}))

        self.voice.active = False
        coordinator._tick()
        after_teardown = coordinator.status()
        self.assertEqual(after_teardown["phase"], "stopped")
        self.assertEqual(after_teardown["last_reason"], "lease_start_failed")
        self.assertEqual(after_teardown["epoch"], 1)
        self.assertTrue(after_teardown["attempted"])
        self.assertTrue(after_teardown["failed"])
        self.assertEqual(events, ["lease_close", "lease_close"])

    def test_state_and_camera_status_expose_the_same_safe_wake_diagnostic(self):
        class LegacyCamera:
            _require_wake_session = True

            def status(self):
                return {"ok": True, "phase": "stopped", "active": False,
                        "frame_ready": False, "driver_initialized": True}

        camera = TrialCamera(self.link, LegacyCamera(), None, transport="http")
        camera.bind_wake_session_coordinator(self.coordinator)
        ctx = {"device_camera": camera, "device_link": self.link}
        status, camera_payload = TrialApiRouter().handle(
            "GET", "/api/device/camera/status", {}, None, ctx)
        self.assertEqual(status, 200)
        self.assertEqual(camera_payload["wake_session"], self.coordinator.status())
        status, state_payload = TrialApiRouter().handle("GET", "/api/state", {}, None, ctx)
        self.assertEqual(status, 200)
        self.assertEqual(state_payload["camera"]["wake_session"], self.coordinator.status())

    def test_trial_camera_stop_api_suppresses_the_current_voice_epoch(self):
        events = []

        class RouterCamera:
            def stop(self):
                events.append("camera_stop")
                return 200, {"phase": "stopped"}

        class RouterCoordinator:
            def suppress_current_epoch(self):
                events.append("suppress")

            def manual_camera_stopped(self):
                events.append("lease_release")

        status, _payload = TrialApiRouter().handle(
            "POST", "/api/device/camera/stop", {}, b"{}",
            {"device_camera": RouterCamera(),
             "wake_rtc_session_coordinator": RouterCoordinator()})
        self.assertEqual(status, 200)
        self.assertEqual(events, ["suppress", "camera_stop", "lease_release"])

    def test_http_transport_uses_lease_only_and_stops_camera_before_close(self):
        events = []

        class LeaseOnly:
            def start(self):
                events.append("lease_start")
                return True

            def refresh(self):
                events.append("lease_refresh")
                return True

            def stop(self):
                events.append("lease_close")
                return True

        class NoPeer:
            def __getattr__(self, _name):
                raise AssertionError("HTTP mode must not access RTC peer")

        class OrderedCamera(_Camera):
            def __init__(self):
                super().__init__(events)

        class OrderedPipeline(_Pipeline):
            def __init__(self):
                super().__init__(events)

        self.voice.active = True
        self.voice.phase = "recording"
        coordinator = WakeRtcSessionCoordinator(
            self.voice, self.link, OrderedCamera(), NoPeer(), OrderedPipeline(),
            transport="http", camera_lease=LeaseOnly())
        coordinator._tick()
        self.assertEqual(events, ["lease_start"])
        self.assertNotIn("camera_start", events)

        self.voice.phase = "thinking"
        coordinator._last_refresh = 0.0
        coordinator._tick()
        self.assertEqual(events, ["lease_start", "lease_refresh", "camera_start"])

        events.clear()
        self.voice.active = False
        coordinator._tick()
        self.assertEqual(events, ["camera_stop", "frames_clear", "lease_close"])

    def test_http_transport_idle_sends_no_lease_and_never_touches_peer(self):
        events = []

        class LeaseOnly:
            def start(self):
                events.append("lease_start")
                return True

            def refresh(self):
                events.append("lease_refresh")
                return True

        class NoPeer:
            def __getattr__(self, _name):
                raise AssertionError("HTTP mode must not access RTC peer")

        coordinator = WakeRtcSessionCoordinator(
            self.voice, self.link, self.camera, NoPeer(), self.pipeline,
            transport="http", camera_lease=LeaseOnly())
        coordinator._tick()
        self.assertEqual(events, [])
        self.assertEqual(self.events, [])

    def test_http_lease_refresh_failure_stops_camera_before_releasing_lease(self):
        events = []

        class LeaseOnly:
            def start(self):
                events.append("lease_start")
                return True

            def refresh(self):
                events.append("lease_refresh_failed")
                return False

            def stop(self):
                events.append("lease_close")
                return True

        class NoPeer:
            def __getattr__(self, _name):
                raise AssertionError("HTTP mode must not access RTC peer")

        class OrderedCamera(_Camera):
            def __init__(self):
                super().__init__(events)

        class OrderedPipeline(_Pipeline):
            def __init__(self):
                super().__init__(events)

        self.voice.active = True
        self.voice.phase = "thinking"
        coordinator = WakeRtcSessionCoordinator(
            self.voice, self.link, OrderedCamera(), NoPeer(), OrderedPipeline(),
            transport="http", camera_lease=LeaseOnly())
        coordinator._tick()
        coordinator._last_refresh = 0.0
        coordinator._tick()
        self.assertEqual(events, ["lease_start", "camera_start", "lease_refresh_failed",
                                  "camera_stop", "frames_clear", "lease_close"])


class WakeCameraLeaseTests(unittest.TestCase):
    def test_lease_refresh_is_session_and_generation_fenced(self):
        class Link:
            def __init__(self):
                self.session = "sess-a"
                self.generation = 1
                self.signals = []

            def rtc_camera_snapshot(self):
                return {"allowed": True, "supported": True,
                        "session_id": self.session,
                        "connection_generation": self.generation}

            def send_camera_rtc_signal(self, session, generation, signal, *, negotiation_id):
                self.signals.append((session, generation, signal, negotiation_id))
                return (session, generation) == (self.session, self.generation)

        link = Link()
        lease = WakeCameraLease(link)
        self.assertTrue(lease.start())
        first = link.signals[-1]
        self.assertEqual(first[2], {"type": "lease", "lease_ms": 15000})
        self.assertTrue(lease.refresh())
        self.assertEqual(link.signals[-1][3], first[3])

        link.generation = 2
        before = len(link.signals)
        self.assertFalse(lease.refresh())
        self.assertEqual(len(link.signals), before)
        self.assertFalse(lease.stop())


if __name__ == "__main__":
    unittest.main()
