"""Stage-1 integration tests: VoiceSession continuous/bounded modes."""
from __future__ import annotations

import time
import unittest

import voice_session as vs


class ContinuousModeTests(unittest.TestCase):
    def test_silence_does_not_end_the_session(self) -> None:
        session = vs.VoiceSession(30.0, mode="continuous")
        session.window_seconds = 0.05      # make the old bounded deadline reachable
        epoch = session.activate()
        time.sleep(0.12)
        self.assertTrue(session.is_current(epoch))
        self.assertTrue(session.status()["active"])
        self.assertIsNone(session.status()["remaining_ms"])

    def test_capture_budget_is_finite_and_positive(self) -> None:
        session = vs.VoiceSession(30.0, mode="continuous", capture_window_seconds=12.0)
        session.activate()
        budget = session.begin_capture()
        self.assertEqual(budget, 12.0)
        self.assertTrue(0 < budget <= 120)
        self.assertTrue(session.status()["capture_active"])

    def test_played_does_not_arm_a_deadline(self) -> None:
        session = vs.VoiceSession(30.0, mode="continuous")
        epoch = session.activate()
        self.assertTrue(session.played(epoch))
        self.assertIsNone(session.status()["remaining_ms"])

    def test_status_exposes_mode_without_window(self) -> None:
        session = vs.VoiceSession(30.0, mode="continuous")
        session.activate()
        status = session.status()
        self.assertEqual(status["mode"], "continuous")
        self.assertTrue(status["unbounded"])
        self.assertIsNone(status["window_ms"])
        self.assertEqual(status["capture_window_ms"], 30000)

    def test_invalidate_ends_continuous_session(self) -> None:
        session = vs.VoiceSession(30.0, mode="continuous")
        epoch = session.activate()
        new_epoch = session.invalidate("local_cancel_requested")
        self.assertGreater(new_epoch, epoch)
        self.assertFalse(session.is_current(epoch))
        self.assertFalse(session.status()["active"])


class BoundedCompatibilityTests(unittest.TestCase):
    def test_default_is_bounded_and_expires(self) -> None:
        session = vs.VoiceSession(30.0)
        self.assertEqual(session.mode, "bounded")
        session.window_seconds = 0.05
        epoch = session.activate()
        time.sleep(0.12)
        self.assertFalse(session.is_current(epoch))
        status = session.status()
        self.assertFalse(status["active"])
        self.assertEqual(status["remaining_ms"], 0)
        self.assertEqual(status["window_ms"], 50)

    def test_begin_capture_never_exceeds_window(self) -> None:
        session = vs.VoiceSession(2.0)
        session.activate()
        self.assertLessEqual(session.begin_capture(), 2.0)

    def test_turn_suppresses_expiry(self) -> None:
        session = vs.VoiceSession(30.0)
        session.window_seconds = 0.05
        epoch = session.activate()
        self.assertTrue(session.begin_turn())
        time.sleep(0.12)
        self.assertTrue(session.is_current(epoch))
        session.release_turn(epoch)
        self.assertFalse(session.is_current(epoch))

    def test_unknown_mode_falls_back_to_bounded(self) -> None:
        self.assertEqual(vs.VoiceSession(30.0, mode="weird").mode, "bounded")


class ReleaseFencingTests(unittest.TestCase):
    def test_old_epoch_release_capture_cannot_clear_new_capture(self) -> None:
        session = vs.VoiceSession(30.0, mode="continuous")
        first = session.activate()
        self.assertGreater(session.begin_capture(), 0)
        session.invalidate("user_exit")
        second = session.activate()
        self.assertGreater(session.begin_capture(), 0)
        self.assertFalse(session.release_capture(first))
        self.assertTrue(session.status()["capture_active"])
        self.assertTrue(session.release_capture(second))
        self.assertFalse(session.status()["capture_active"])

    def test_old_epoch_release_turn_cannot_clear_new_turn(self) -> None:
        session = vs.VoiceSession(30.0, mode="continuous")
        first = session.activate()
        session.begin_turn()
        session.invalidate("user_exit")
        second = session.activate()
        session.begin_turn()
        self.assertFalse(session.release_turn(first))
        self.assertTrue(session.status()["turn_active"])
        self.assertTrue(session.release_turn(second))
        self.assertFalse(session.status()["turn_active"])


if __name__ == "__main__":
    unittest.main()
