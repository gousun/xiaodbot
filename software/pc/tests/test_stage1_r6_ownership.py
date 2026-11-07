"""R6: one connection-ownership fence for every session entry point."""
from __future__ import annotations

import queue
import threading
import unittest

from device_voice import DeviceVoice


class _Link:
    def __init__(self, generation: int = 7, token: str = "sess-1", usable: bool = True):
        self.generation = generation
        self.token = token
        self.usable = usable

    def status(self) -> dict:
        return {"device": {"connected": True,
                           "capabilities": ["voice", "auto_capture", "wake_word"],
                           "session_id": self.token},
                "manual": {"enabled": False}, "maintenance": {"active": False}}

    def ota_connection(self):
        if not self.usable:
            return None
        return {"ip": "127.0.0.1", "token": self.token,
                "connection_generation": self.generation}


def make_voice(link: _Link | None = None) -> DeviceVoice:
    voice = DeviceVoice(link or _Link(), None,
                        {"speech": {"conversation": {"session_mode": "continuous"}}})
    voice._available = lambda _mode: (True, "")
    # Consume tasks without touching HTTP so the real _enqueue path is exercised.
    voice._do_task = lambda task: None
    return voice


class AdmissionIdentityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.voice = make_voice()
        self.addCleanup(self.voice.close)

    def test_ui_conversation_binds_the_live_identity(self) -> None:
        code, _payload = self.voice.listen("conversation", 3000)
        self.assertEqual(code, 202)
        self.assertEqual(self.voice._session_link, ("sess-1", 7))
        self.assertEqual(self.voice._admitted_generation, 7)

    def test_ui_conversation_without_identity_is_refused(self) -> None:
        voice = make_voice(_Link(usable=False))
        self.addCleanup(voice.close)
        code, payload = voice.listen("conversation", 3000)
        self.assertEqual(code, 409)
        self.assertIn("identity", payload["error"])
        self.assertFalse(voice._session.status()["active"])

    def test_legacy_begin_session_without_identity_is_refused(self) -> None:
        voice = make_voice(_Link(usable=False))
        self.addCleanup(voice.close)
        code, _payload = voice._begin_conversation_session()
        self.assertEqual(code, 409)
        self.assertFalse(voice._session.status()["active"])

    def test_anonymous_session_task_is_rejected(self) -> None:
        code, payload = self.voice._enqueue({"kind": "session", "mode": "conversation"})
        self.assertEqual(code, 409)
        self.assertIn("identity", payload["error"])
        self.assertFalse(self.voice._session.status()["active"])

    def test_older_generation_is_rejected_after_a_newer_one(self) -> None:
        self.assertEqual(self.voice.listen("conversation", 3000)[0], 202)
        self.voice._state.update(busy=False)
        self.voice._task_done.set()
        self.voice._session.invalidate("test_reset")
        code, payload = self.voice._enqueue(
            {"kind": "session", "link_identity": ("sess-1", 6)})
        self.assertEqual(code, 409)
        self.assertIn("stale", payload["error"])


class OwnershipRaceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.voice = make_voice()
        self.addCleanup(self.voice.close)

    def _activate(self, generation: int) -> None:
        # The stubbed worker never finishes, so clear the busy gate by hand and
        # drop any task still queued from the previous admission.
        while True:
            try:
                self.voice._jobs.get_nowait()
            except queue.Empty:
                break
        self.voice._state.update(busy=False, phase="idle")
        self.voice._task_done.set()
        code, payload = self.voice._enqueue({"kind": "session", "mode": "conversation",
                                             "link_identity": ("sess-1", generation)})
        self.assertEqual(code, 202, msg=str(payload))

    def test_old_disconnect_cannot_kill_the_new_session(self) -> None:
        self._activate(8)
        self.voice.on_link_disconnected(connection_generation=7, session_id="sess-1")
        self.assertTrue(self.voice._session.status()["active"])
        self.assertEqual(self.voice._session_link, ("sess-1", 8))

    def test_old_cancel_cannot_kill_the_new_session(self) -> None:
        self._activate(8)
        self.voice._cancel_conversation("old_cancel", identity=("sess-1", 7))
        self.assertTrue(self.voice._session.status()["active"])

    def test_cancel_after_reconnect_barrier_still_spares_the_new_session(self) -> None:
        self._activate(7)
        checked = threading.Event()
        proceed = threading.Event()

        def stale_cancel() -> None:
            # Models "validated under gen 7, executed after gen 8 activated".
            identity = ("sess-1", 7)
            checked.set()
            proceed.wait(2.0)
            self.voice._cancel_conversation("io1_cancel", identity=identity)

        worker = threading.Thread(target=stale_cancel, daemon=True)
        worker.start()
        self.assertTrue(checked.wait(2.0))
        with self.voice._lock:          # reconnect + activation wins the fence
            self.voice._session.invalidate("reconnect")
            self.voice._session_link = None
        self._activate(8)
        proceed.set()
        worker.join(2.0)
        self.assertTrue(self.voice._session.status()["active"])

    def test_current_cancel_still_works(self) -> None:
        self._activate(8)
        self.voice._cancel_conversation("hardware_key", identity=("sess-1", 8))
        self.assertFalse(self.voice._session.status()["active"])

    def test_current_disconnect_still_works(self) -> None:
        self._activate(8)
        self.voice.on_link_disconnected(connection_generation=8, session_id="sess-1")
        self.assertFalse(self.voice._session.status()["active"])

    def test_task_io_is_fenced_to_the_admitted_generation(self) -> None:
        self._activate(7)
        # The link moves on to gen 8; a task holding gen 7 must not touch it.
        self.voice.link.generation = 8
        task = {"kind": "session", "generation": 1, "cancel": threading.Event(),
                "session_epoch": self.voice._session.status()["epoch"],
                "link_identity": ("sess-1", 7), "mode": "conversation",
                "duration_ms": 3000}
        self.voice._do_task(task)
        # The task never reached gen 8: no link generation, no token, no I/O.
        self.assertIsNone(self.voice._active_link_generation)
        self.assertIsNone(self.voice._active_token)


if __name__ == "__main__":
    unittest.main()
