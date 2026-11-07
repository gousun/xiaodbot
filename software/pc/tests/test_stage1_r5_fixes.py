"""R5 review fixes for the stage-1 batch (frozen after this file passes)."""
from __future__ import annotations

import threading
import time
import unittest
from pathlib import Path

import device_voice
import trial_pipeline
import voice_session
from device_voice import DeviceVoice

WEB_DIR = Path(device_voice.__file__).resolve().parent / "web"


class _Link:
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


def _make_voice() -> DeviceVoice:
    voice = DeviceVoice(_Link(), None, {"speech": {"conversation": {}}})
    voice._available = lambda _mode: (True, "")
    voice._enqueue = lambda task: (200, {"ok": True})
    return voice


class StatusSnapshotTests(unittest.TestCase):
    """R5-1: one status() call must return a single, real terminal state."""

    def test_first_status_across_deadline_is_consistent(self) -> None:
        session = voice_session.VoiceSession(30.0)
        session.window_seconds = 0.05
        session.activate()
        time.sleep(0.12)
        status = session.status()          # the very first call past the deadline
        self.assertFalse(status["active"])
        self.assertEqual(status["remaining_ms"], 0)
        self.assertEqual(status["reason"], "timeout")

    def test_status_is_stable_on_repeat(self) -> None:
        session = voice_session.VoiceSession(30.0)
        session.window_seconds = 0.05
        session.activate()
        time.sleep(0.12)
        first = session.status()
        second = session.status()
        self.assertEqual(first["active"], second["active"])
        self.assertEqual(first["epoch"], second["epoch"])
        self.assertEqual(first["reason"], second["reason"])

    def test_active_session_still_reports_a_deadline(self) -> None:
        session = voice_session.VoiceSession(30.0)
        session.activate()
        status = session.status()
        self.assertTrue(status["active"])
        self.assertGreater(status["remaining_ms"], 0)


class DisconnectFenceTests(unittest.TestCase):
    """R5-2: the generation check and the teardown share one ownership fence."""

    def setUp(self) -> None:
        self.voice = _make_voice()
        self.addCleanup(self.voice.close)

    def _activate(self, generation: int) -> None:
        with self.voice._lock:  # noqa: SLF001 - same critical section _enqueue uses
            self.voice._session.activate()
            self.voice._session_link = ("sess-1", generation)

    def test_reconnect_during_callback_keeps_new_session(self) -> None:
        self._activate(7)
        # Hold the fence, then let the reconnect activate gen-8 while the stale
        # disconnect callback is already blocked on the same lock.
        entered = threading.Event()
        done = threading.Event()

        def stale_disconnect() -> None:
            entered.set()
            self.voice.on_link_disconnected(connection_generation=7,
                                            session_id="sess-1")
            done.set()

        with self.voice._lock:  # noqa: SLF001
            with self.voice._lock:  # noqa: SLF001 - reentrant: simulates the re-bind
                self.voice._session.invalidate("reconnect")
                self.voice._session.activate()
                self.voice._session_link = ("sess-1", 8)
            worker = threading.Thread(target=stale_disconnect, daemon=True)
            worker.start()
            entered.wait(1.0)
            time.sleep(0.05)          # the callback is parked on the fence
        worker.join(2.0)
        self.assertTrue(done.is_set())
        self.assertTrue(self.voice._session.status()["active"])
        self.assertEqual(self.voice._session_link, ("sess-1", 8))  # noqa: SLF001

    def test_matching_generation_still_tears_down(self) -> None:
        self._activate(7)
        self.voice.on_link_disconnected(connection_generation=7, session_id="sess-1")
        self.assertFalse(self.voice._session.status()["active"])
        self.assertIsNone(self.voice._session_link)  # noqa: SLF001

    def test_token_mismatch_is_rejected(self) -> None:
        self._activate(7)
        self.voice.on_link_disconnected(connection_generation=7, session_id="other")
        self.assertTrue(self.voice._session.status()["active"])

    def test_unbound_session_is_not_killed_by_a_foreign_disconnect(self) -> None:
        # No recorded owner: the callback cannot prove it owns this session, so
        # it must not invalidate it (R6). Busy work is still cancelled.
        self.voice._session.activate()
        self.voice.on_link_disconnected(connection_generation=7)
        self.assertTrue(self.voice._session.status()["active"])


class SettingsModeTests(unittest.TestCase):
    """R5-3 / R5-4: default mode must match production, and mode must be honest."""

    def setUp(self) -> None:
        self.voice = _make_voice()
        self.addCleanup(self.voice.close)

    def test_generic_default_is_bounded(self) -> None:
        import ui_server
        defaults = ui_server.ApiRouter._voice_settings_defaults()
        self.assertEqual(defaults["conversation"]["session_mode"], "bounded")

    def test_get_settings_reports_actual_mode_for_legacy_config(self) -> None:
        payload = self.voice.get_settings()
        self.assertEqual(payload["speech"]["conversation"]["session_mode"], "bounded")
        self.assertEqual(payload["session"]["mode"], "bounded")

    def test_continuous_config_is_reported_as_continuous(self) -> None:
        voice = DeviceVoice(_Link(), None,
                            {"speech": {"conversation": {"session_mode": "continuous"}}})
        self.addCleanup(voice.close)
        self.assertEqual(voice.get_settings()["speech"]["conversation"]["session_mode"],
                         "continuous")

    def test_page_exposes_and_binds_the_mode_selector(self) -> None:
        html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        js = (WEB_DIR / "device_voice.js").read_text(encoding="utf-8")
        self.assertIn('id="device-voice-session-mode"', html)
        self.assertIn("sessionModeSelect.addEventListener", js)
        self.assertIn("windowSelect.disabled", js)
        # The page must not derive the mode from a missing field.
        self.assertIn("sessionData.mode", js)


class HistoryPairingTests(unittest.TestCase):
    """R5-5: pairing is protected by an explicit lock, not deque internals."""

    def test_lock_exists_and_pairs_survive_threads(self) -> None:
        pipeline = trial_pipeline.TrialPipeline({}, action_base_url="http://127.0.0.1:1/v1")
        self.assertTrue(hasattr(pipeline, "_history_lock"))

        def writer(prefix: str) -> None:
            for index in range(50):
                pipeline._remember_turn("%s-u%d" % (prefix, index),
                                        "%s-a%d" % (prefix, index))

        threads = [threading.Thread(target=writer, args=(name,)) for name in ("a", "b")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(5.0)
        with pipeline._history_lock:
            history = list(pipeline._history)
        self.assertEqual(len(history), 100)
        self.assertEqual([row["role"] for row in history], ["user", "assistant"] * 50)
        for index in range(0, 100, 2):
            user = history[index]["content"]
            assistant = history[index + 1]["content"]
            # "a-u7" must still be paired with "a-a7"; a split pair would not match.
            self.assertEqual(user.replace("-u", "-a"), assistant)

    def test_stop_result_clears_under_the_same_lock(self) -> None:
        pipeline = trial_pipeline.TrialPipeline({}, action_base_url="http://127.0.0.1:1/v1")
        pipeline._remember_turn("u", "a")
        pipeline.process_stop_result("停")
        self.assertEqual(len(pipeline._history), 0)


if __name__ == "__main__":
    unittest.main()
