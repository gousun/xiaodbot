from __future__ import annotations

import io
import json
import queue
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
import face_worker_client as fc


class FakeStdout:
    def __init__(self, owner):
        self.owner = owner
        self.messages = queue.Queue()
        self.messages.put((json.dumps({"type": "ready", "protocol_version": 1}) + "\n").encode())

    def readline(self, _size=-1):
        while True:
            try:
                return self.messages.get(timeout=0.02)
            except queue.Empty:
                if self.owner.exit_code is not None:
                    return b""

    def close(self):
        pass


class FakeStdin:
    def __init__(self, owner):
        self.owner = owner
        self.writes = []
        self.lock = threading.Lock()

    def write(self, data):
        with self.lock:
            self.writes.append(bytes(data))
        if data == b'{"type":"shutdown"}\n':
            self.owner.stdout.messages.put(b'{"type":"shutdown_ack"}\n')
            self.owner.exit_code = 0
        return len(data)

    def flush(self):
        pass

    def close(self):
        pass


class FakeProc:
    next_pid = 50000

    def __init__(self):
        type(self).next_pid += 1
        self.pid = type(self).next_pid
        self.exit_code = None
        self.stdout = FakeStdout(self)
        self.stdin = FakeStdin(self)
        self.stderr = io.BytesIO()

    def poll(self):
        return self.exit_code

    def terminate(self):
        self.exit_code = 1

    def wait(self, timeout=None):
        deadline = time.monotonic() + (timeout if timeout is not None else 1.0)
        while self.exit_code is None and time.monotonic() < deadline:
            time.sleep(0.002)
        if self.exit_code is None:
            raise TimeoutError("fake process timeout")
        return self.exit_code


class ShutdownControlWriterTests(unittest.TestCase):
    def make_client(self, factory):
        return fc.FaceWorkerClient(
            fc.FaceRuntimeConfig(python_exe=sys.executable,
                                 model_root=tempfile.gettempdir(),
                                 skip_hash=True),
            popen_factory=factory,
            worker_script=__file__,
            start_timeout_s=2.0,
            shutdown_timeout_s=1.0,
            write_timeout_s=1.0,
        )

    def test_shutdown_control_is_written_and_acknowledged(self):
        proc = FakeProc()
        client = self.make_client(lambda *_args, **_kwargs: proc)
        try:
            self.assertEqual(client.start(), fc.STATUS_OK)
            self.assertEqual(client.shutdown(), fc.STATUS_SHUTDOWN_OK)
            self.assertEqual(proc.stdin.writes, [b'{"type":"shutdown"}\n'])
            self.assertEqual(proc.poll(), 0)
        finally:
            client.close()
        self.assertTrue(client.diagnostics()["closed"])

    def test_stale_control_writer_cannot_touch_new_or_old_pipe(self):
        old_proc = FakeProc()
        new_proc = FakeProc()
        client = self.make_client(lambda *_args, **_kwargs: new_proc)
        client._running = True
        client._closed = False
        client._proc = new_proc
        client._gen_proc = new_proc
        client._worker_generation = 2
        new_stop = threading.Event()
        client._writer_stop = new_stop
        client._gen_writer_stop = new_stop
        write_queue = queue.Queue()
        write_queue.put((None, b'{"type":"shutdown"}\n'))
        old_stop = threading.Event()
        writer = threading.Thread(
            target=client._writer_loop,
            args=(old_proc, 1, write_queue, old_stop),
            daemon=True,
        )
        try:
            writer.start()
            write_queue.join()
            old_stop.set()
            writer.join(timeout=1.0)
            self.assertFalse(writer.is_alive())
            self.assertEqual(old_proc.stdin.writes, [])
            self.assertEqual(new_proc.stdin.writes, [])
        finally:
            old_stop.set()
            if writer.is_alive():
                writer.join(timeout=1.0)
            client._closed = True
            client._running = False
            client._proc = None
            client._gen_proc = None


if __name__ == "__main__":
    unittest.main(verbosity=2)