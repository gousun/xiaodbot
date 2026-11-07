"""Stage-2 tests: the idle-gap hook on the voice worker (no device, no network)."""
from __future__ import annotations


import threading
import unittest

from device_voice import DeviceVoice


class _Link:
    def status(self) -> dict:
        return {"device": {"connected": True,
                           "capabilities": ["voice", "auto_capture", "wake_word"]},
                "manual": {"enabled": False}, "maintenance": {"active": False}}

    def ota_connection(self) -> dict:
        return {"ip": "127.0.0.1", "token": "sess-1", "connection_generation": 7}


def make_voice() -> DeviceVoice:
    voice = DeviceVoice(_Link(), None, {"speech": {"conversation": {"session_mode": "continuous"}}})
    voice._available = lambda _mode: (True, "")
    voice._enqueue = lambda task: (200, {"ok": True})
    return voice


class IdleGapTests(unittest.TestCase):
    def setUp(self) -> None:
        self.voice = make_voice()
        self.addCleanup(self.voice.close)
        self.calls: list[float] = []
        self.voice.bind_idle_gap_handler(self.calls.append)

    def test_handler_runs_once_with_the_budget(self) -> None:
        self.voice._session.activate()
        epoch = self.voice._session.status()["epoch"]
        self.voice._run_idle_gap(threading.Event(), epoch)
        self.assertEqual(len(self.calls), 1)
        self.assertLessEqual(self.calls[0], 1.0)
        self.assertGreaterEqual(self.calls[0], 0.2)

    def test_cancelled_session_never_gets_a_gap(self) -> None:
        self.voice._session.activate()
        epoch = self.voice._session.status()["epoch"]
        cancel = threading.Event()
        cancel.set()
        self.voice._run_idle_gap(cancel, epoch)
        self.assertEqual(self.calls, [])

    def test_stale_epoch_never_gets_a_gap(self) -> None:
        self.voice._session.activate()
        epoch = self.voice._session.status()["epoch"]
        self.voice._session.invalidate("user_exit")
        self.voice._run_idle_gap(threading.Event(), epoch)
        self.assertEqual(self.calls, [])
        self.voice._session.activate()
        self.voice._run_idle_gap(threading.Event(), epoch)
        self.assertEqual(self.calls, [])

    def test_handler_errors_are_swallowed(self) -> None:
        def boom(_budget: float) -> None:
            raise RuntimeError("camera failed")

        self.voice.bind_idle_gap_handler(boom)
        self.voice._session.activate()
        epoch = self.voice._session.status()["epoch"]
        self.voice._run_idle_gap(threading.Event(), epoch)   # must not raise
        self.assertEqual(self.voice._idle_gap_calls, 1)

    def test_budget_is_clamped(self) -> None:
        self.voice.bind_idle_gap_handler(self.calls.append, budget_sec=9.0)
        self.assertEqual(self.voice._idle_gap_budget_sec, 2.0)
        self.voice.bind_idle_gap_handler(self.calls.append, budget_sec=0.01)
        self.assertEqual(self.voice._idle_gap_budget_sec, 0.2)

    def test_unbound_handler_is_a_noop(self) -> None:
        self.voice.bind_idle_gap_handler(None)
        self.voice._session.activate()
        epoch = self.voice._session.status()["epoch"]
        self.voice._run_idle_gap(threading.Event(), epoch)
        self.assertEqual(self.calls, [])


if __name__ == "__main__":
    unittest.main()
