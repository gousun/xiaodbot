"""R14-2: face IPC atomic write fence, worker generation and bounded recovery.

The two root probes (``root-review/final-r1/probe_writer_start_gap.py`` and
``probe_old_writer_new_worker.py``) are reproduced here as assertions:

* an approved-but-uncommitted write is visible to ``end_session`` and is
  revoked without a stale frame reaching the child (and without killing a
  healthy worker);
* a committed (possibly partial) write discards exactly that worker
  generation, and a late writer failure can never kill the *new* worker;
* the host recovers with a real second start -> session, and reports a degraded
  face state instead of pretending it is ready.
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

import agent_runtime  # noqa: E402
from face_worker_client import (  # noqa: E402
    FaceRuntimeConfig,
    FaceWorkerClient,
    STATUS_NOT_RUNNING,
    STATUS_OK,
    FrameRequest,
)

WORKER = r'''
import argparse, json, sys, time
parser = argparse.ArgumentParser()
parser.add_argument("--model-root", default=".")
parser.add_argument("--skip-hash", action="store_true")
parser.add_argument("--mode", default="echo")
parser.add_argument("--marker", default="")
args = parser.parse_args()
sys.stdout.write(json.dumps({"type": "ready", "model": "fake", "ready": True}) + "\n")
sys.stdout.flush()
if args.mode == "block":
    while True:
        time.sleep(0.05)
for line in sys.stdin:
    try:
        obj = json.loads(line)
    except Exception:
        continue
    if args.marker:
        with open(args.marker, "a", encoding="utf-8") as handle:
            handle.write(str(obj.get("session_token", "?")) + "\n")
    if obj.get("type") == "shutdown":
        sys.stdout.write(json.dumps({"type": "shutdown_ack"}) + "\n")
        sys.stdout.flush()
        break
    sys.stdout.write(json.dumps({"type": "result", "request_id": obj.get("request_id"),
                                 "session_token": obj.get("session_token"),
                                 "connection_generation": obj.get("connection_generation"),
                                 "sequence": obj.get("sequence"),
                                 "captured_at": obj.get("captured_at"),
                                 "faces": []}) + "\n")
    sys.stdout.flush()
'''


def install_worker(tmp: Path) -> Path:
    path = tmp / "fake_face_worker.py"
    path.write_text(WORKER, encoding="utf-8")
    return path


def make_client(tmp: Path, *, modes: list[str], marker: Path | None = None,
                write_timeout: float = 5.0) -> FaceWorkerClient:
    script = install_worker(tmp)
    calls = {"count": 0}

    def factory(argv, **kwargs):
        index = min(calls["count"], len(modes) - 1)
        calls["count"] += 1
        extra = ["--mode", modes[index]]
        if marker is not None:
            extra += ["--marker", str(marker)]
        return subprocess.Popen(list(argv) + extra, **kwargs)

    config = FaceRuntimeConfig(python_exe=sys.executable, model_root=str(tmp),
                               skip_hash=True)
    return FaceWorkerClient(config, popen_factory=factory,
                            worker_script=str(script), start_timeout_s=3.0,
                            response_timeout_s=3.0, write_timeout_s=write_timeout)


def request(token: str, generation: int, sequence: int = 1,
            size: int = 400 * 1024) -> FrameRequest:
    return FrameRequest(request_id="req-%d" % sequence, session_token=token,
                        connection_generation=generation, sequence=sequence,
                        captured_at=time.time(), jpeg_b64="A" * size)


class AtomicFenceTests(unittest.TestCase):
    def test_approved_write_is_visible_and_revoked_without_a_frame(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            marker = tmp / "seen.txt"
            client = make_client(tmp, modes=["echo"], marker=marker)
            self.addCleanup(client.close)
            self.assertEqual(client.start(), STATUS_OK)
            self.assertEqual(client.start_session("old-token", 1), STATUS_OK)

            approved = threading.Event()
            release = threading.Event()
            original = client._try_begin_write

            def gated(pending):
                ok = original(pending)
                if ok:
                    approved.set()
                    release.wait(3.0)
                return ok

            client._try_begin_write = gated
            client.submit_frame(request("old-token", 1))
            self.assertTrue(approved.wait(2.0))
            with client._write_state_lock:
                self.assertIsNotNone(
                    client._current_write,
                    "the approval fence must publish the write before the pipe")
            self.assertEqual(client.end_session("old-token"), STATUS_OK)
            self.assertEqual(client.start_session("new-token", 2), STATUS_OK)
            release.set()
            time.sleep(0.5)
            self.assertFalse(marker.exists() and marker.read_text().strip(),
                             "a revoked frame must never reach the child")
            self.assertTrue(client.running,
                            "an uncommitted revocation keeps the worker healthy")
            self.assertEqual(client.start_session("after", 3), "session_already_active")

    def test_committed_write_kills_only_its_own_generation(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            marker = tmp / "seen.txt"
            client = make_client(tmp, modes=["block", "echo"], marker=marker)
            self.addCleanup(client.close)
            self.assertEqual(client.start(), STATUS_OK)
            self.assertEqual(client.start_session("old", 1), STATUS_OK)
            client.submit_frame(request("old", 1))
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                with client._write_state_lock:
                    current = client._current_write
                if current is not None and current.committed:
                    break
                time.sleep(0.01)
            self.assertTrue(current is not None and current.committed,
                            "the blocked write must have committed to the pipe")
            self.assertEqual(client.end_session("old"), STATUS_OK)
            self.assertFalse(client.running)
            self.assertEqual(client.start_session("new", 2), STATUS_NOT_RUNNING)

            self.assertEqual(client.start(), STATUS_OK,
                             "recovery start after a discarded generation is OK")
            new_proc = client._proc
            self.assertIsNotNone(new_proc)
            self.assertIsNone(new_proc.poll(), "the new worker must be alive")
            self.assertEqual(client.start_session("new", 3), STATUS_OK)
            self.assertEqual(client.running, True)

    def test_late_old_writer_cannot_kill_the_new_worker(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            marker = tmp / "seen.txt"
            client = make_client(tmp, modes=["block", "echo"], marker=marker)
            self.addCleanup(client.close)
            self.assertEqual(client.start(), STATUS_OK)
            self.assertEqual(client.start_session("old", 1), STATUS_OK)
            client.submit_frame(request("old", 1))
            time.sleep(0.4)
            paused = threading.Event()
            allow = threading.Event()
            original_kill = client._kill_owned

            def delayed_kill(proc, generation=None):
                if threading.current_thread().name == "face-worker-stdin":
                    paused.set()
                    allow.wait(4.0)
                return original_kill(proc, generation)

            client._kill_owned = delayed_kill
            client.end_session("old")
            self.assertEqual(client.start(), STATUS_OK)
            new_proc = client._proc
            self.assertIsNotNone(new_proc)
            allow.set()
            time.sleep(0.5)
            self.assertIsNone(new_proc.poll(),
                              "a late old-writer cleanup must not kill the new worker")

    def test_restart_is_a_real_second_start(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            client = make_client(tmp, modes=["block", "echo"])
            self.addCleanup(client.close)
            self.assertEqual(client.start(), STATUS_OK)
            self.assertEqual(client.start_session("old", 1), STATUS_OK)
            client.submit_frame(request("old", 1))
            time.sleep(0.3)
            client.end_session("old")
            self.assertFalse(client.running)
            self.assertEqual(client.restart(), STATUS_OK)
            self.assertTrue(client.running)
            self.assertEqual(client.start_session("fresh", 2), STATUS_OK)
            self.assertEqual(client.start_session("again", 3), "session_already_active")


class FakeFace:
    def __init__(self, *, start_status="ok", restart_status="ok") -> None:
        self.start_status = start_status
        self.restart_status = restart_status
        self.calls = []
        self.restarts = 0

    def start_session(self, token, generation):
        self.calls.append((token, generation))
        return self.start_status

    def restart(self):
        self.restarts += 1
        if self.restart_status == "ok":
            self.start_status = "ok"
        return self.restart_status

    def end_session(self, token):
        return "ok"

    def submit_frame(self, request, callback=None):
        return "sent"

    def close(self, timeout=None):
        return None


class RuntimeFaceRecoveryTests(unittest.TestCase):
    def test_killed_worker_is_restarted_before_the_session(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            client = make_client(tmp, modes=["echo", "echo"])
            self.addCleanup(client.close)
            self.assertEqual(client.start(), STATUS_OK)
            runtime = agent_runtime.AgentRuntime(face_client=client)
            self.addCleanup(runtime.close, 1.0)
            runtime.start_session(epoch=1, connection_generation=1)
            self.assertEqual(runtime.face_state(), "ok")
            runtime.end_session("user_exit")

            # Simulate the partial-write kill: the worker process is gone.
            self.assertTrue(client._kill_owned(client._proc))
            runtime.start_session(epoch=2, connection_generation=2)
            self.assertEqual(runtime.face_state(), "recovered")
            self.assertTrue(client.running)
            self.assertEqual(runtime.status()["face"], "recovered")

    def test_unrecoverable_face_is_reported_as_degraded(self) -> None:
        face = FakeFace(start_status="not_running", restart_status="start_failed")
        runtime = agent_runtime.AgentRuntime(face_client=face)
        self.addCleanup(runtime.close, 1.0)
        runtime.start_session(epoch=1, connection_generation=1)
        self.assertEqual(runtime.face_state(), "degraded:not_running")
        self.assertEqual(face.restarts, 1, "exactly one bounded recovery attempt")
        self.assertNotIn("ok", runtime.status()["face"])


if __name__ == "__main__":
    unittest.main()
