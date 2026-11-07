from __future__ import annotations

import threading
import time
import unittest

import agent_runtime
import host_wiring


class _ActiveVoice:
    def status(self):
        return {"voice": {"session": {"active": True, "epoch": 7}}}

    def bind_agent_session(self, *_args, **_kwargs):
        return None


class _Link:
    def ota_connection(self):
        return {"token": "synthetic-link", "connection_generation": 3}


class _RestartBlockedFace:
    def __init__(self):
        self.start_calls = 0
        self.restart_entered = threading.Event()
        self.allow_restart = threading.Event()

    def start_session(self, *_args, **_kwargs):
        self.start_calls += 1
        return "not_running" if self.start_calls == 1 else "ok"

    def restart(self):
        self.restart_entered.set()
        if not self.allow_restart.wait(2.0):
            raise AssertionError("restart_gate_timeout")
        return "ok"

    def end_session(self, *_args, **_kwargs):
        return "ok"

    def close(self, *_args, **_kwargs):
        self.allow_restart.set()


def _make_wiring():
    face = _RestartBlockedFace()
    runtime = agent_runtime.AgentRuntime(face_client=face)
    wiring = host_wiring.HostWiring(runtime=runtime, voice=_ActiveVoice(), link=_Link())
    return face, runtime, wiring


class FaceRestartLatencyProbe(unittest.TestCase):
    def _query_thread(self, wiring):
        done = threading.Event()
        thread = threading.Thread(
            target=lambda: (wiring._on_turn_query("synthetic turn"), done.set()),
            daemon=True,
        )
        thread.start()
        return thread, done

    def test_ticker_first_blocked_restart_does_not_block_turn_query_hook(self):
        face, runtime, wiring = _make_wiring()
        query_thread = None
        try:
            wiring.start()
            self.assertTrue(face.restart_entered.wait(1.0), "ticker did not enter restart")
            self.assertIsNotNone(runtime.binding)
            started = time.monotonic()
            query_thread, done = self._query_thread(wiring)
            self.assertTrue(done.wait(0.5), "turn query blocked behind face restart")
            elapsed = time.monotonic() - started
            self.assertLess(elapsed, 0.5)
        finally:
            face.allow_restart.set()
            if query_thread is not None:
                query_thread.join(1.0)
            wiring.stop(timeout=1.0)
            runtime.close(timeout=1.0)

    def test_turn_query_first_does_not_trigger_or_wait_for_restart(self):
        face, runtime, wiring = _make_wiring()
        poll_thread = None
        try:
            started = time.monotonic()
            wiring._on_turn_query("synthetic turn")
            self.assertLess(time.monotonic() - started, 0.5)
            self.assertIsNone(runtime.binding)
            self.assertFalse(face.restart_entered.is_set())

            poll_thread = threading.Thread(target=wiring.poll, daemon=True)
            poll_thread.start()
            self.assertTrue(face.restart_entered.wait(1.0), "poll did not enter restart")
            self.assertTrue(poll_thread.is_alive())
        finally:
            face.allow_restart.set()
            if poll_thread is not None:
                poll_thread.join(1.0)
            wiring.stop(timeout=1.0)
            runtime.close(timeout=1.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
