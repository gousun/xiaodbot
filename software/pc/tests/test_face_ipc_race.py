"""R12/H: face IPC session-write race regressions.

Covers the review's exact repro: a child that delays reading its stdin still
received a complete frame after ``end_session``. The fix revokes queued writes
before the pipe is touched and discards a worker generation whose write has
already started (a partial JSON line must never splice into a new session).
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
FINAL_DIR = HERE.parent
sys.path.insert(0, str(FINAL_DIR))

from face_worker_client import (  # noqa: E402
    FaceRuntimeConfig,
    FaceWorkerClient,
    STATUS_NOT_RUNNING,
    STATUS_OK,
    FrameRequest,
)


WORKER_TEMPLATE = r'''
import argparse, json, sys, time
parser = argparse.ArgumentParser()
parser.add_argument("--model-root", default=".")
parser.add_argument("--skip-hash", action="store_true")
args = parser.parse_args()
RESULTS = {results!r}
DELAY = {delay!r}
BLOCK = {block!r}
sys.stdout.write(json.dumps({{"type": "ready", "model": "fake", "ready": True}}) + "\n")
sys.stdout.flush()
if BLOCK:
    while True:                 # never read stdin: the pipe write blocks
        time.sleep(0.05)
time.sleep(DELAY)
line = sys.stdin.readline()
if RESULTS and line:
    with open(RESULTS, "a", encoding="utf-8") as handle:
        handle.write(line)
sys.stdout.write(json.dumps({{"type": "result", "request_id": "x", "status": "ok",
                             "faces": []}}) + "\n")
sys.stdout.flush()
while True:
    time.sleep(0.05)
'''


def write_worker(tmp: Path, *, results: Path, delay: float, block: bool) -> Path:
    script = tmp / "fake_face_worker.py"
    script.write_text(WORKER_TEMPLATE.format(results=str(results), delay=delay,
                                             block=block), encoding="utf-8")
    return script


def make_client(tmp: Path, *, read_delay: float, block: bool,
                results: Path) -> FaceWorkerClient:
    cfg = FaceRuntimeConfig(python_exe=sys.executable, model_root=str(tmp))
    return FaceWorkerClient(cfg,
                            worker_script=str(write_worker(tmp, results=results,
                                                           delay=read_delay,
                                                           block=block)),
                            start_timeout_s=3.0, response_timeout_s=2.0,
                            write_timeout_s=1.5)


def big_request(token: str, gen: int, seq: int = 1) -> FrameRequest:
    return FrameRequest(request_id="req-%d" % seq, session_token=token,
                        connection_generation=gen, sequence=seq,
                        captured_at=time.time(),
                        jpeg_b64="A" * (400 * 1024))


class SessionWriteRaceTests(unittest.TestCase):
    def test_delayed_child_never_receives_the_revoked_frame(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            results = tmp / "received.txt"
            client = make_client(tmp, read_delay=0.7, block=False, results=results)
            self.assertEqual(client.start(), STATUS_OK)
            self.addCleanup(client.close)
            self.assertEqual(client.start_session("sess-1", 7), STATUS_OK)
            status = client.submit_frame(big_request("sess-1", 7))
            self.assertEqual(client.end_session("sess-1"), STATUS_OK)
            time.sleep(1.2)                     # the child reads late
            self.assertFalse(results.exists() and results.read_text().strip(),
                             "a revoked frame must not reach the worker at all")

    def test_in_progress_write_discards_the_worker_generation(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            results = tmp / "received.txt"
            client = make_client(tmp, read_delay=0.0, block=True, results=results)
            self.assertEqual(client.start(), STATUS_OK)
            self.addCleanup(client.close)
            self.assertEqual(client.start_session("sess-2", 8), STATUS_OK)
            status = client.submit_frame(big_request("sess-2", 8))
            # "queued" (latest-slot) or "sent" (dispatched to the writer) are
            # both valid; what matters is the session-end behaviour below.
            self.assertIn(status, ("queued", "sent"))
            time.sleep(0.3)                     # writer is blocked in the pipe
            started = time.monotonic()
            self.assertEqual(client.end_session("sess-2"), STATUS_OK)
            # The kill path includes the child's 1 s terminate grace, but it is
            # strictly bounded and never waits on the blocked pipe write.
            self.assertLess(time.monotonic() - started, 2.5,
                            "end_session must not block on a stuck write")
            self.assertFalse(results.exists() and results.read_text().strip(),
                             "no complete frame may be written after the session ended")
            self.assertEqual(client.start_session("sess-3", 9), STATUS_NOT_RUNNING,
                             "a discarded worker generation must require a restart")

    def test_restart_after_discard_is_bounded_and_sessions_fresh(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            results = tmp / "received.txt"
            client = make_client(tmp, read_delay=0.0, block=True, results=results)
            self.assertEqual(client.start(), STATUS_OK)
            self.addCleanup(client.close)
            self.assertEqual(client.start_session("sess-4", 10), STATUS_OK)
            client.submit_frame(big_request("sess-4", 10))
            time.sleep(0.3)
            client.end_session("sess-4")
            started = time.monotonic()
            status = client.start()
            # R14-2: a real second start must succeed. Accepting a timeout or a
            # failed start here would let "recovery" hide a dead worker.
            self.assertEqual(status, STATUS_OK, "recovery start must really succeed")
            self.assertLess(time.monotonic() - started, 5.0,
                            "a restart is bounded and never hangs")
            proc = client._proc
            self.assertIsNotNone(proc)
            self.assertIsNone(proc.poll(), "the recovered worker must be alive")
            self.assertEqual(client.start_session("sess-5", 11), STATUS_OK,
                             "the recovered worker accepts a fresh session")

    def test_clean_close_is_bounded(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            results = tmp / "received.txt"
            client = make_client(tmp, read_delay=0.0, block=False, results=results)
            client.start()
            started = time.monotonic()
            client.close()
            self.assertLess(time.monotonic() - started, 6.0)


if __name__ == "__main__":
    unittest.main()
