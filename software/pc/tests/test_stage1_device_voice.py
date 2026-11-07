"""Stage-1 integration tests: explicit cancel and disconnect fencing in DeviceVoice."""
from __future__ import annotations

import unittest

from device_voice import DeviceVoice


class FakeLink:
    def __init__(self) -> None:
        self.generation = 7
        self.token = "sess-1"

    def status(self) -> dict:
        return {"device": {"connected": True,
                           "capabilities": ["voice", "auto_capture", "wake_word"],
                           "session_id": self.token},
                "manual": {"enabled": False},
                "maintenance": {"active": False}}

    def ota_connection(self) -> dict:
        return {"ip": "127.0.0.1", "token": self.token,
                "connection_generation": self.generation}


def make_voice(mode: str = "continuous", conversation: dict | None = None):
    link = FakeLink()
    settings = dict(conversation or {})
    settings.setdefault("session_mode", mode)
    voice = DeviceVoice(link, None, {"speech": {"conversation": settings}})
    enqueued: list[dict] = []
    voice._available = lambda _mode: (True, "")           # skip audio prerequisites
    voice._enqueue = lambda task: (enqueued.append(task), (200, {"ok": True}))[1]
    return voice, link, enqueued


class ExplicitCancelTests(unittest.TestCase):
    def setUp(self) -> None:
        self.voice, self.link, self.enqueued = make_voice()
        self.addCleanup(self.voice.close)

    def test_mode_is_taken_from_config(self) -> None:
        self.assertEqual(self.voice._session.mode, "continuous")
        self.assertTrue(self.voice.status()["voice"]["session"]["unbounded"])

    def test_cancel_while_idle_never_starts_a_session(self) -> None:
        self.voice.on_device_request("r1", "wake", local_cancel_requested=True)
        self.assertEqual(self.enqueued, [])
        self.assertFalse(self.voice._session.status()["active"])
        self.assertEqual(self.voice.status()["voice"]["phase"], "idle")

    def test_cancel_while_busy_cancels_the_turn(self) -> None:
        self.voice._session.activate()
        self.voice._session_link = ("sess-1", 7)
        self.voice._state.update(busy=True, phase="recording")
        self.voice.on_device_request("r2", "toggle", local_cancel_requested=True)
        self.assertFalse(self.voice._session.status()["active"])
        self.assertEqual(self.voice.status()["voice"]["phase"], "cancelled")

    def test_explicit_not_cancel_still_wakes(self) -> None:
        self.voice.on_device_request("r3", "wake", local_cancel_requested=False)
        self.assertEqual(len(self.enqueued), 1)
        self.assertEqual(self.enqueued[0]["kind"], "session")

    def test_legacy_request_without_flag_keeps_old_behaviour(self) -> None:
        self.voice._state.update(busy=True, phase="recording")
        self.voice.on_device_request("r4", "toggle")
        self.assertEqual(self.voice.status()["voice"]["phase"], "cancelled")

    def test_unknown_session_is_rejected_before_cancel(self) -> None:
        self.voice._session.activate()
        self.voice._session_link = ("sess-1", 7)
        self.voice.on_device_request("r5", "toggle", session_id="other-token",
                                     connection_generation=7, local_cancel_requested=True)
        self.assertTrue(self.voice._session.status()["active"])


class DisconnectFencingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.voice, self.link, self.enqueued = make_voice()
        self.addCleanup(self.voice.close)

    def _activate(self, token: str = "sess-1", generation: int = 7) -> None:
        self.voice._session.activate()
        self.voice._session_link = (token, generation)

    def test_stale_disconnect_does_not_kill_the_new_session(self) -> None:
        # The live session is bound to the *new* connection (gen 8); the callback
        # reports the dead one (gen 7) and must be ignored.
        self._activate(generation=8)
        self.voice.on_link_disconnected(connection_generation=7, session_id="sess-1")
        self.assertTrue(self.voice._session.status()["active"])

    def test_current_disconnect_closes_the_session(self) -> None:
        self._activate()
        self.voice.on_link_disconnected(connection_generation=7, session_id="sess-1")
        self.assertFalse(self.voice._session.status()["active"])

    def test_legacy_disconnect_callback_still_works(self) -> None:
        self._activate()
        self.voice.on_link_disconnected()
        self.assertFalse(self.voice._session.status()["active"])


class SettingsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.voice, self.link, self.enqueued = make_voice(
            conversation={"enabled": True, "followup_window_ms": 45000,
                          "session_mode": "continuous"})
        self.addCleanup(self.voice.close)

    def test_mode_can_be_switched_and_other_fields_survive(self) -> None:
        code, payload = self.voice.set_settings(
            {"speech": {"conversation": {"session_mode": "bounded"}}})
        self.assertEqual(code, 200)
        self.assertEqual(self.voice._session.mode, "bounded")
        stored = payload["speech"]["conversation"]
        self.assertEqual(stored["enabled"], True)
        self.assertEqual(stored["followup_window_ms"], 45000)
        self.assertEqual(stored["session_mode"], "bounded")

    def test_invalid_mode_is_rejected(self) -> None:
        code, payload = self.voice.set_settings(
            {"speech": {"conversation": {"session_mode": "forever"}}})
        self.assertEqual(code, 400)
        self.assertEqual(self.voice._session.mode, "continuous")


if __name__ == "__main__":
    unittest.main()
