"""R13: guided-enrollment playback receipts and the real head action path.

The voice tests run the **production** ``DeviceVoice`` code (its serial
``_stream_play`` protocol, queue -> playing -> done) against a fake device
transport, so "done" can only appear after the fake device acknowledged the
whole stream (``played_bytes == received_bytes``, ``busy=false``). The head
tests run the **production** ``HeadActionPort`` and
``DeviceLinkActionDispatcher`` against a fake DeviceLink that speaks the real
``device.command`` / ``device.ack`` bookkeeping.
"""
from __future__ import annotations

import json
import sys
import threading
import time
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlparse

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

import device_voice as device_voice_module  # noqa: E402
import device_ports  # noqa: E402
import face_enrollment  # noqa: E402
import host_ports  # noqa: E402


# ---------------------------------------------------------------------------
# fake device transport (HTTP stream protocol)
# ---------------------------------------------------------------------------


class FakeDevice:
    """In-process ESP stream endpoint with real per-stream byte accounting."""

    def __init__(self, *, max_chunk_bytes: int = 1024) -> None:
        self.max_chunk_bytes = max_chunk_bytes
        self.streams = {}
        self.current = None
        self.starts = 0
        self.stops = 0
        self.total_played = 0
        self.block_after_chunks = None
        self.gate = threading.Event()
        self.gate.set()
        self.lock = threading.Lock()

    def start(self) -> dict:
        with self.lock:
            self.starts += 1
            stream_id = "%032x" % (self.starts * 7919)
            self.streams[stream_id] = {"received": 0, "chunks": 0, "done": False}
            self.current = stream_id
        return {"ok": True, "stream_id": stream_id,
                "max_chunk_bytes": self.max_chunk_bytes, "next_seq": 0}

    def chunk(self, stream_id: str, seq: int, body: bytes) -> dict:
        entry = self.streams.get(stream_id)
        if (entry is not None and self.block_after_chunks is not None
                and entry["chunks"] + 1 == self.block_after_chunks
                and not self.gate.is_set()):
            self.gate.wait(3.0)
        with self.lock:
            entry = self.streams.get(stream_id)
            if entry is None:
                return {"ok": False, "error": "unknown_stream"}
            entry["received"] += len(body)
            entry["chunks"] += 1
        return {"ok": True, "next_seq": seq + 1, "accepted_bytes": len(body)}

    def end(self, stream_id: str) -> dict:
        with self.lock:
            entry = self.streams.get(stream_id)
            if entry is None:
                return {"ok": False, "error": "unknown_stream"}
            entry["done"] = True
            self.total_played += entry["received"]
        return {"ok": True, "phase": "draining"}

    def status(self) -> dict:
        with self.lock:
            entry = self.streams.get(self.current) or {"received": 0, "chunks": 0,
                                                      "done": True}
            stream_id = self.current or "%032x" % 0
            return {"ok": True, "busy": not entry["done"],
                    "producer_done": bool(entry["done"]),
                    "stream_id": stream_id,
                    "received_bytes": entry["received"],
                    "played_bytes": entry["received"],
                    "received_chunks": entry["chunks"], "stream_error": None,
                    "underrun_count": 0, "queue_depth": 0,
                    "pending_bytes": 0, "buffered_bytes": 0}


class FakeTTS:
    def __init__(self, chunk_bytes: int = 600, count: int = 4) -> None:
        self.chunk_bytes = chunk_bytes
        self.count = count
        self.calls = 0

    def iter_pcm_chunks(self, text, *, cancel_event=None, max_output_bytes=None,
                        chunk_bytes=None):
        self.calls += 1
        for _ in range(self.count):
            if cancel_event is not None and cancel_event.is_set():
                return
            yield b"\x00\x01" * (self.chunk_bytes // 2)


class FakeLinkForVoice:
    def __init__(self, *, token: str = "devtok") -> None:
        self.token = token
        self.device = {"connected": True, "session_id": token,
                       "capabilities": ["voice", "auto_capture", "wake_word"]}

    def ota_connection(self):
        return {"ip": "10.0.0.2", "token": self.token,
                "connection_generation": 3}

    def status(self):
        return {"ok": True, "device": dict(self.device),
                "manual": {"last_ack": None}}


class FakeTransportVoice(device_voice_module.DeviceVoice):
    """Production DeviceVoice with only the device transport replaced."""

    def __init__(self, link, device: FakeDevice) -> None:
        self._fake_device = device
        self._fake_token = getattr(link, "token", "devtok")
        super().__init__(link, None, {"speech": {"conversation": {
            "session_mode": "continuous"}}}, config_path=None)
        self.tts = FakeTTS()

    def _connection(self, expected_generation=None, *, expected_token=None):
        return {"ip": "10.0.0.2", "token": self._fake_token,
                "connection_generation": 3}

    def _http(self, connection, method, path, *, body=b"", content_type=None,
              timeout=5.0, max_response=8192):
        if path == "/voice/stop":
            self._fake_device.stops += 1
            self._fake_device.gate.set()
            return 200, json.dumps({"ok": True}).encode()
        return 200, json.dumps({"ok": True}).encode()

    def _stream_http(self, connection, conn, method, path, *, body=b"",
                     content_type=None, timeout=5.0, max_response=8192):
        parsed = urlparse(path)
        query = parse_qs(parsed.query)
        if parsed.path == "/voice/stream/start":
            return 200, json.dumps(self._fake_device.start()).encode(), None
        if parsed.path == "/voice/stream/chunk":
            stream_id = query.get("stream_id", [""])[0]
            seq = int(query.get("seq", ["0"])[0])
            payload = self._fake_device.chunk(stream_id, seq, body)
            return 200, json.dumps(payload).encode(), None
        if parsed.path == "/voice/stream/end":
            stream_id = query.get("stream_id", [""])[0]
            return 200, json.dumps(self._fake_device.end(stream_id)).encode(), None
        if parsed.path == "/voice/status":
            return 200, json.dumps(self._fake_device.status()).encode(), None
        return 404, json.dumps({"ok": False, "error": "unknown"}).encode(), None


def arm_session(voice, *, epoch: int = 7, token: str = "devtok",
                generation: int = 3) -> None:
    """Put the voice in the state the session worker leaves after a wake."""
    for _ in range(epoch):
        voice._session.activate()
    voice._session_epoch = epoch
    voice._session_link = (token, generation)
    voice._generation = 3


class PromptReceiptTests(unittest.TestCase):
    def setUp(self) -> None:
        self.device = FakeDevice()
        self.voice = FakeTransportVoice(FakeLinkForVoice(), self.device)

    def tearDown(self) -> None:
        self.voice.close()

    def play(self, seconds: float = 5.0) -> None:
        self.voice._maybe_play_enrollment_prompt(
            threading.Event(), 3, 3, self.voice._session_epoch)

    def test_prompt_done_requires_the_device_receipt(self) -> None:
        arm_session(self.voice)
        accepted, job = self.voice.submit_enrollment_prompt(
            "请正对镜头", session_token="devtok", connection_generation=3,
            session_epoch=7)
        self.assertTrue(accepted, job)
        self.assertEqual(self.voice.enrollment_prompt_status(job)["state"], "queued")
        self.play()
        self.assertEqual(self.voice.enrollment_prompt_status(job)["state"], "done")
        self.assertEqual(self.device.starts, 1)
        self.assertEqual(self.device.total_played,
                         self.device.streams[self.device.current]["received"])
        self.assertGreater(self.device.total_played, 0)

    def test_second_prompt_never_reuses_the_first_playback(self) -> None:
        arm_session(self.voice)
        first, first_job = self.voice.submit_enrollment_prompt(
            "第一个提示", session_token="devtok", connection_generation=3,
            session_epoch=7)
        self.assertTrue(first)
        self.play()
        after_first = self.device.total_played
        second, second_job = self.voice.submit_enrollment_prompt(
            "第二个提示", session_token="devtok", connection_generation=3,
            session_epoch=7)
        self.assertTrue(second)
        # The new job is genuinely new: it starts queued even though the first
        # one already played, so "played > 0" can never fake its completion.
        self.assertEqual(self.voice.enrollment_prompt_status(second_job)["state"],
                         "queued")
        self.play()
        self.assertEqual(self.voice.enrollment_prompt_status(second_job)["state"],
                         "done")
        self.assertEqual(self.voice.enrollment_prompt_status(first_job)["state"],
                         "done")
        self.assertGreater(self.device.total_played, after_first,
                           "the second prompt really played again")
        self.assertEqual(self.device.starts, 2)

    def test_old_session_begin_queues_nothing(self) -> None:
        arm_session(self.voice)
        self.voice._session_link = ("newtok", 5)
        accepted, reason = self.voice.submit_enrollment_prompt(
            "旧会话提示", session_token="devtok", connection_generation=3,
            session_epoch=7)
        self.assertFalse(accepted)
        self.assertEqual(reason, "stale_session")
        self.assertEqual(self.device.starts, 0)
        self.assertEqual(self.voice.enrollment_prompt_status("anything")["state"],
                         "unknown")

    def test_cancel_before_playback_sends_nothing(self) -> None:
        arm_session(self.voice)
        accepted, job = self.voice.submit_enrollment_prompt(
            "提示", session_token="devtok", connection_generation=3,
            session_epoch=7)
        self.assertTrue(accepted)
        self.assertTrue(self.voice.cancel_enrollment_prompt(job))
        self.assertEqual(self.voice.enrollment_prompt_status(job)["state"],
                         "cancelled")
        self.play()
        self.assertEqual(self.device.starts, 0)

    def test_cancel_while_playing_only_affects_its_own_job(self) -> None:
        arm_session(self.voice)
        self.device.block_after_chunks = 2
        self.device.gate.clear()
        accepted, job = self.voice.submit_enrollment_prompt(
            "被取消的提示", session_token="devtok", connection_generation=3,
            session_epoch=7)
        self.assertTrue(accepted)
        worker = threading.Thread(target=self.play, daemon=True)
        worker.start()
        deadline = time.monotonic() + 3.0
        while (self.device.streams.get(self.device.current, {}).get("received", 0) == 0
               and time.monotonic() < deadline):
            time.sleep(0.01)
        self.assertGreater(self.device.streams[self.device.current]["received"], 0)
        # Cancel is recorded immediately; the blocked chunk boundary is where
        # the real playback aborts, so release the transport afterwards.
        self.assertTrue(self.voice.cancel_enrollment_prompt(job))
        self.assertEqual(self.voice.enrollment_prompt_status(job)["state"],
                         "cancelled")
        self.device.gate.set()
        worker.join(5.0)
        self.assertFalse(worker.is_alive())
        self.assertEqual(self.voice.enrollment_prompt_status(job)["state"],
                         "cancelled")
        self.assertGreaterEqual(self.device.stops, 1)

        self.device.block_after_chunks = None
        accepted, next_job = self.voice.submit_enrollment_prompt(
            "下一个提示", session_token="devtok", connection_generation=3,
            session_epoch=7)
        self.assertTrue(accepted, "the cancelled job must not block the next one")
        self.play()
        self.assertEqual(self.voice.enrollment_prompt_status(next_job)["state"],
                         "done")

    def test_user_speech_drops_the_pending_prompt(self) -> None:
        arm_session(self.voice)
        accepted, job = self.voice.submit_enrollment_prompt(
            "提示", session_token="devtok", connection_generation=3,
            session_epoch=7)
        self.assertTrue(accepted)
        self.voice._drop_enrollment_prompt("user_speech")
        self.assertEqual(self.voice.enrollment_prompt_status(job)["state"],
                         "dropped")
        self.play()
        self.assertEqual(self.device.starts, 0)

    def test_worker_idle_gap_plays_the_prompt(self) -> None:
        arm_session(self.voice)
        self.voice._capture_auto = lambda *args, **kwargs: None
        self.voice._endpoint_detector = type(
            "D", (), {"status": lambda self: {"enabled": True, "ready": True}})()
        accepted, job = self.voice.submit_enrollment_prompt(
            "请把脸转向左边", session_token="devtok", connection_generation=3,
            session_epoch=7)
        self.assertTrue(accepted)
        cancel = threading.Event()
        task = {"kind": "session", "mode": "conversation", "duration_ms": 3000,
                "generation": 3, "cancel": cancel,
                "link_identity": ("devtok", 3), "session_epoch": 7}
        worker = threading.Thread(target=self.voice._do_task, args=(task,),
                                  daemon=True)
        worker.start()
        deadline = time.monotonic() + 5.0
        while (self.voice.enrollment_prompt_status(job)["state"] != "done"
               and time.monotonic() < deadline):
            time.sleep(0.02)
        cancel.set()
        worker.join(5.0)
        self.assertFalse(worker.is_alive())
        self.assertEqual(self.voice.enrollment_prompt_status(job)["state"], "done")
        self.assertEqual(self.device.starts, 1)


# ---------------------------------------------------------------------------
# head action dispatcher over a fake DeviceLink
# ---------------------------------------------------------------------------


class FakeDeviceLinkForActions:
    """Minimal real-protocol surface used by the dispatcher."""

    def __init__(self) -> None:
        import threading as _threading

        self._lock = _threading.RLock()
        self._seq = 0
        self._sent_commands = {}
        self._diag_connection_generation = 3
        self._epoch = 1
        self._device = {"connected": True, "session_id": "devtok"}
        self._manual = {"enabled": False}
        self._provisioning = False
        self._ota_maintenance = False
        self.queued = []
        self.last_ack = None
        self.device = {"connected": True, "session_id": "devtok"}

    def _queue_command(self, op, payload):
        with self._lock:
            self._seq += 1
            command = {"op": op, "seq": self._seq, "epoch": 1,
                       "payload": dict(payload),
                       "command_id": "cmd-%d" % self._seq}
            self._sent_commands[command["command_id"]] = {
                "seq": command["seq"], "epoch": command["epoch"], "op": op,
                "payload": dict(payload), "sent_at": time.monotonic()}
            self.queued.append(command)
            return True

    def ack(self, status: str, *, error: str | None = None) -> None:
        command_id = "cmd-%d" % self._seq
        self.last_ack = {"command_id": command_id, "seq": self._seq,
                         "epoch": 1, "status": status, "error": error}
        if status in ("done", "cancelled", "error"):
            self._sent_commands.pop(command_id, None)

    def status(self):
        return {"ok": True, "device": dict(self.device, last_ack=self.last_ack),
                "manual": {}}


class HeadActionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.link = FakeDeviceLinkForActions()
        self.dispatcher = device_ports.DeviceLinkActionDispatcher(
            self.link, clock=lambda: self.now)
        self.now = 0.0
        self.port = host_ports.HeadActionPort(self.dispatcher)

    def dispatch_center(self, token="sess-1", generation=3):
        self.port.acquire(session_token=token, connection_generation=generation,
                          request_id="acquire-1")
        self.port.send_center_action(
            session_token=token, connection_generation=generation,
            request_id="center-1", action=face_enrollment.default_center_action())

    def test_center_action_is_sent_as_a_legal_device_command(self) -> None:
        self.dispatch_center()
        self.assertEqual(len(self.link.queued), 1)
        command = self.link.queued[0]
        self.assertEqual(command["op"], "action")
        payload = command["payload"]
        self.assertLessEqual(len(payload["action"]["keyframes"]), 32)
        self.assertFalse(payload["action"]["loop"])
        # Logical->hardware mapping is applied exactly like DeviceLink does.
        spec = face_enrollment.default_center_action()
        spec["keyframes"] = [{"t": 0, "joints": {"head_lift": 60}},
                            {"t": 800, "joints": {"head_lift": 60}}]
        self.port.release(session_token="sess-1", connection_generation=3)
        self.port.acquire(session_token="sess-2", connection_generation=3,
                          request_id="acquire-2")
        self.port.send_center_action(session_token="sess-2",
                                     connection_generation=3,
                                     request_id="center-2", action=spec)
        mapped = self.link.queued[-1]["payload"]["action"]["keyframes"][0]
        self.assertEqual(mapped["joints"]["head_lift"], 120)

    def test_terminal_requires_a_matching_ack(self) -> None:
        self.dispatch_center()
        self.assertIsNone(self.port.poll_terminal(), "no ACK yet -> no terminal")
        self.link.ack("accepted")
        self.assertIsNone(self.port.poll_terminal(), "accepted is not terminal")
        self.link.ack("done")
        receipt = self.port.poll_terminal()
        self.assertIsNotNone(receipt)
        self.assertEqual(receipt.status, "done")
        self.assertEqual(receipt.session_token, "sess-1")
        self.assertEqual(receipt.connection_generation, 3)

    def test_unknown_ack_is_never_resent_and_times_out(self) -> None:
        self.dispatch_center()
        self.link.last_ack = {"command_id": "someone-else", "seq": 99,
                              "epoch": 1, "status": "done", "error": None}
        self.assertIsNone(self.port.poll_terminal())
        self.assertEqual(len(self.link.queued), 1, "nothing is re-sent")
        self.now = 30.0
        receipt = self.port.poll_terminal()
        self.assertEqual(receipt.status, "error")
        self.assertEqual(receipt.detail, "terminal_timeout")

    def test_release_gives_up_host_ownership_without_a_firmware_op(self) -> None:
        self.dispatch_center()
        queued_before = len(self.link.queued)
        self.port.release(session_token="sess-1", connection_generation=3)
        self.assertIsNone(self.port.owned())
        self.assertEqual(len(self.link.queued), queued_before,
                         "releasing ownership must not invent a device command")

    def test_release_refuses_another_owner(self) -> None:
        self.dispatch_center(token="sess-1")
        with self.assertRaises(RuntimeError):
            self.port.release(session_token="sess-2", connection_generation=3)
        self.assertIsNotNone(self.port.owned())

    def test_late_ack_after_release_does_not_touch_the_new_owner(self) -> None:
        self.dispatch_center(token="sess-old")
        old_request = self.port._center_request[0]
        self.port.release(session_token="sess-old", connection_generation=3)
        self.port.acquire(session_token="sess-new", connection_generation=3,
                          request_id="acquire-new")
        self.link.ack("done")
        late = self.dispatcher.poll_terminal(old_request)
        self.assertEqual(late["status"], "done")
        self.assertEqual(late["session_token"], "sess-old")
        self.assertIsNone(self.port.poll_terminal(),
                          "the new owner has no center request of its own")
        self.assertEqual(self.port.owned(), ("sess-new", 3))

    def test_invalid_action_specs_are_rejected_before_dispatch(self) -> None:
        self.port.acquire(session_token="sess-1", connection_generation=3)
        with self.assertRaises(RuntimeError):
            self.port.send_center_action(session_token="sess-1",
                                         connection_generation=3,
                                         request_id="bad",
                                         action={"action": "head_center"})
        self.assertEqual(self.link.queued, [])


if __name__ == "__main__":
    unittest.main()
