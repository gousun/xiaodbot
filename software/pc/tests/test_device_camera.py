from __future__ import annotations

import json
import http.client
import threading
import tempfile
import time
import unittest
from unittest.mock import patch
from http.server import BaseHTTPRequestHandler, HTTPServer

from device_camera import (CAMERA_INTERVAL_SEC, MAX_FRAME_BYTES, CameraFrame,
                           CameraProtocolError, DeviceCamera, _fnv1a_hex,
                           _read_bounded_response)
from ui_server import ApiRouter, make_server


def _jpeg(width: int = 640, height: int = 480) -> bytes:
    # Minimal marker stream with a valid baseline SOF segment for dimension checks.
    sof = (b"\xff\xc0\x00\x11\x08" + height.to_bytes(2, "big") +
           width.to_bytes(2, "big") + b"\x03\x01\x11\x00\x02\x11\x00\x03\x11\x00")
    return b"\xff\xd8" + sof + b"\xff\xd9"


class FakeVoice:
    def __init__(self) -> None:
        self.busy = False

    def status(self) -> dict:
        return {"ok": True, "voice": {"busy": self.busy, "worker_active": self.busy,
                "device_playback_busy": False, "session": {"active": False}}}


class WakeSessionVoice:
    def __init__(self, active: bool, phase: str, *, playback_busy: bool = False) -> None:
        self.active = active
        self.phase = phase
        self.playback_busy = playback_busy

    def status(self) -> dict:
        return {"ok": True, "voice": {"busy": True, "worker_active": True,
                "device_playback_busy": self.playback_busy, "phase": self.phase,
                "session": {"active": self.active, "epoch": 1}}}


class FakeLink:
    def __init__(self) -> None:
        self.connection = {"ip": "192.168.1.88", "token": "private-session-token",
                           "boot_id": "boot-a", "connection_generation": 1}
        self.allowed = True
        self.reason = None
        self.supported = True

    def camera_snapshot(self) -> dict:
        return {"allowed": self.allowed, "supported": self.supported,
                "reason": self.reason, "connection": dict(self.connection)}


class FakeResponse:
    def __init__(self, status: int, body: bytes, headers: dict[str, str] | None = None) -> None:
        self.status = status
        self.body = body
        self.headers = {key.lower(): value for key, value in (headers or {}).items()}
        self.length = int(self.headers.get("content-length", len(body)))
        self.offset = 0

    def getheader(self, name: str) -> str | None:
        return self.headers.get(name.lower())

    def read(self, amount: int = -1) -> bytes:
        if amount < 0:
            amount = len(self.body) - self.offset
        result = self.body[self.offset:self.offset + amount]
        self.offset += len(result)
        self.length = max(0, self.length - len(result))
        return result

    def read1(self, amount: int = -1) -> bytes:
        return self.read(amount)

    def isclosed(self) -> bool:
        return self.offset >= len(self.body)


class FakeTransport:
    def __init__(self, *, race_new_frame: bool = False, bad_checksum: bool = False,
                 delayed_stop: bool = False, start_state: str = "running",
                 remote_error: str | None = None,
                 diagnostics: dict | None = None,
                 cleanup_diagnostics: dict | None = None) -> None:
        self.lock = threading.Lock()
        self.jpeg = _jpeg()
        self.width = 640
        self.height = 480
        self.frame_times: list[float] = []
        self.sequence = 10
        self.race_new_frame = race_new_frame
        self.bad_checksum = bad_checksum
        self.delayed_stop = delayed_stop
        self.start_state = start_state
        self.remote_error = remote_error
        self.diagnostics = dict(diagnostics or {})
        self.cleanup_diagnostics = dict(cleanup_diagnostics or {})
        self.stopping_status_reads = 0
        self.calls: list[tuple[str, str, dict[str, str]]] = []
        self.failures: dict[tuple[str, str], list[Exception]] = {}
        self.on_failure = None
        self.starts = 0
        self.stops = 0
        self.state = "stopped"

    def factory(self, ip: str, port: int, *, timeout: float):
        self.asserted_ip = ip
        self.asserted_port = port
        self.asserted_timeout = timeout
        return FakeConnection(self)

    def fail_next(self, method: str, path: str, error: Exception) -> None:
        self.failures.setdefault((method, path), []).append(error)

    def respond(self, method: str, path: str, headers: dict[str, str]) -> FakeResponse:
        with self.lock:
            self.calls.append((method, path, dict(headers)))
            if method == "GET" and path == "/camera/frame":
                self.frame_times.append(time.monotonic())
            failures = self.failures.get((method, path))
            if failures:
                failure = failures.pop(0)
                if callable(self.on_failure):
                    self.on_failure()
                raise failure
            if method == "POST" and path == "/camera/start":
                self.starts += 1
                self.state = self.start_state
                return _json_response({"ok": True, "state": self.start_state})
            if method == "POST" and path == "/camera/stop":
                self.stops += 1
                self.state = "stopping" if self.delayed_stop else "stopped"
                return _json_response({"ok": True, "state": self.state})
            if method == "GET" and path == "/camera/status":
                if self.state == "stopping":
                    self.stopping_status_reads += 1
                    if self.stopping_status_reads >= 2:
                        self.state = "stopped"
                state = ("error" if self.remote_error is not None and
                         self.state not in ("stopping", "stopped") else self.state)
                payload = {"ok": True, "state": state,
                    "frame_ready": state == "running", "sequence": self.sequence,
                    "width": self.width, "height": self.height,
                    "frame_bytes": len(self.jpeg) if self.state == "running" else 0,
                    "frame_age_ms": 10, "dropped_frames": 0,
                    "last_error": self.remote_error or ""}
                payload.update(self.diagnostics)
                if self.state in ("stopping", "stopped"):
                    payload.update(self.cleanup_diagnostics)
                return _json_response(payload)
            if method == "GET" and path == "/camera/frame":
                if self.race_new_frame:
                    self.sequence = (self.sequence + 1) & 0xFFFFFFFF
                digest = "00000000" if self.bad_checksum else _fnv1a_hex(self.jpeg)
                return FakeResponse(200, self.jpeg, {
                    "Content-Type": "image/jpeg", "Content-Length": str(len(self.jpeg)),
                    "X-JPEG-Length": str(len(self.jpeg)), "X-Image-Width": str(self.width),
                    "X-Image-Height": str(self.height), "X-JPEG-Sequence": str(self.sequence),
                    "X-Frame-Age-Ms": "11", "X-JPEG-FNV1A": digest})
            return _json_response({"ok": False, "error": "unknown"}, status=404)


class FakeConnection:
    def __init__(self, transport: FakeTransport) -> None:
        self.transport = transport
        self.method = ""
        self.path = ""
        self.headers: dict[str, str] = {}

    def putrequest(self, method: str, path: str, **_kwargs) -> None:
        self.method, self.path = method, path

    def putheader(self, key: str, value: str) -> None:
        self.headers[key.lower()] = value

    def endheaders(self) -> None:
        pass

    def getresponse(self) -> FakeResponse:
        return self.transport.respond(self.method, self.path, self.headers)

    def close(self) -> None:
        pass


def _json_response(payload: dict, status: int = 200) -> FakeResponse:
    body = json.dumps(payload).encode("utf-8")
    return FakeResponse(status, body,
                        {"Content-Type": "application/json", "Content-Length": str(len(body))})


def _wait_for(predicate, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return bool(predicate())


class DeviceCameraTests(unittest.TestCase):
    def test_wake_only_idle_poll_reports_warm_standby_without_starting_or_fetching_frames(self) -> None:
        link, voice, transport = FakeLink(), WakeSessionVoice(False, "idle"), FakeTransport()
        transport.state = "warm_standby"
        transport.diagnostics = {
            "driver_initialized": True, "warm_standby": True,
            "held_frame": True, "capture_active": False,
            "rtc": {"stage": "idle", "available": True, "peer_running": False,
                    "peer_connected": False, "channel_open": False,
                    "conversation_lease_active": False, "frames_sent": 0,
                    "packets_sent": 0, "send_failures": 0},
        }
        with patch("device_camera.STANDBY_STATUS_INTERVAL_SEC", 0.05):
            camera = DeviceCamera(link, voice, http_connection_factory=transport.factory,
                                  require_wake_session=True)
        try:
            self.assertTrue(_wait_for(lambda: camera.status().get("warm_standby") is True))
            status = camera.status()
            self.assertEqual(status["reason"], "wake_required")
            self.assertTrue(status["driver_initialized"])
            self.assertTrue(status["held_frame"])
            self.assertFalse(status["capture_active"])
            self.assertLessEqual(status["diagnostics_age_ms"], 1000)
            self.assertEqual(status["rtc_diagnostics"]["frames_sent"], 0)
            self.assertEqual(status["rtc_diagnostics"]["packets_sent"], 0)
            with transport.lock:
                paths = [(method, path) for method, path, _headers in transport.calls]
            self.assertTrue(any(method == "GET" and path == "/camera/status"
                                for method, path in paths))
            self.assertFalse(any(method == "GET" and path == "/camera/frame" or
                                 method == "POST" and path == "/camera/start"
                                 for method, path in paths))
            link.allowed = False
            link.connection["connection_generation"] += 1
            status = camera.status()
            self.assertIsNone(status["warm_standby"])
            self.assertIsNone(status["rtc_diagnostics"])
        finally:
            camera.close()

    def test_idle_wake_only_status_requests_wake_and_identifies_policy(self) -> None:
        camera = DeviceCamera(FakeLink(), WakeSessionVoice(False, "idle"),
                              require_wake_session=True)
        status = camera.status()
        self.assertEqual(status["reason"], "wake_required")
        self.assertEqual(status["activation_policy"], "wake_session_only")

    def test_wake_session_gate_allows_thinking_but_not_recording_or_playback(self) -> None:
        link = FakeLink()
        voice = WakeSessionVoice(True, "thinking")
        camera = DeviceCamera(link, voice, require_wake_session=True)
        allowed, reason, _connection, _identity = camera._gate()
        self.assertTrue(allowed)
        self.assertIsNone(reason)
        voice.phase = "recording"
        allowed, reason, _connection, _identity = camera._gate()
        self.assertFalse(allowed)
        self.assertEqual(reason, "voice")
        voice.phase = "thinking"
        voice.playback_busy = True
        allowed, reason, _connection, _identity = camera._gate()
        self.assertFalse(allowed)
        self.assertEqual(reason, "voice")
        voice.playback_busy = False
        voice.active = False
        allowed, reason, _connection, _identity = camera._gate()
        self.assertFalse(allowed)
        self.assertEqual(reason, "wake_required")

    def test_trial_can_validate_legacy_qvga_without_changing_vga_default(self):
        jpeg = _jpeg(160, 120)
        remote = {"sequence": 10, "width": 160, "height": 120,
                  "frame_bytes": len(jpeg), "frame_age_ms": 100, "frame_ready": True}
        headers = {"sequence": 10, "width": 160, "height": 120,
                   "frame_age_ms": 100, "fnv1a": _fnv1a_hex(jpeg)}
        with self.assertRaises(CameraProtocolError) as rejected:
            DeviceCamera._validate_frame(remote, jpeg, headers)
        self.assertEqual(rejected.exception.code, "frame_dimensions_invalid")
        DeviceCamera._validate_frame(remote, jpeg, headers, ((640, 480), (160, 120)))

    def test_default_target_rate_and_worker_does_not_add_poll_delay(self) -> None:
        transport = FakeTransport()
        camera = DeviceCamera(FakeLink(), FakeVoice(), http_connection_factory=transport.factory)
        try:
            self.assertEqual(CAMERA_INTERVAL_SEC, 0.5)
            self.assertEqual(camera._interval_sec, 0.5)
            camera.start()
            self.assertTrue(_wait_for(lambda: len(transport.frame_times) >= 4, timeout=3.0))
            intervals = [b - a for a, b in zip(transport.frame_times[1:4],
                                                transport.frame_times[2:5])]
            # A top-of-loop 250 ms wait would push this average near 750 ms.
            self.assertLess(sum(intervals) / len(intervals), 0.68)
        finally:
            camera.close()

    def test_vga_jpeg_accepts_over_16k_and_rejects_over_limit_or_wrong_dimensions(self) -> None:
        base = _jpeg()
        transport = FakeTransport()
        transport.jpeg = base[:-2] + (b"J" * (20 * 1024)) + base[-2:]
        camera = DeviceCamera(FakeLink(), FakeVoice(), http_connection_factory=transport.factory,
                              interval_sec=0.25, timeout_sec=1.0)
        try:
            camera.start()
            self.assertTrue(_wait_for(lambda: camera.status().get("frame_ready")))
            status, frame, _payload = camera.frame_snapshot()
            self.assertEqual(status, 200)
            self.assertGreater(len(frame.jpeg), 16 * 1024)
            self.assertLessEqual(len(frame.jpeg), MAX_FRAME_BYTES)
        finally:
            camera.close()

        oversized = FakeTransport()
        oversized.jpeg = base[:-2] + (b"J" * MAX_FRAME_BYTES) + base[-2:]
        camera = DeviceCamera(FakeLink(), FakeVoice(), http_connection_factory=oversized.factory,
                              interval_sec=0.25, timeout_sec=1.0)
        try:
            with self.assertRaises(CameraProtocolError):
                camera._request_frame(FakeLink().connection)
        finally:
            camera.close()

        wrong_size = FakeTransport()
        wrong_size.width = 641
        camera = DeviceCamera(FakeLink(), FakeVoice(), http_connection_factory=wrong_size.factory,
                              interval_sec=0.25, timeout_sec=1.0)
        try:
            camera.start()
            self.assertTrue(_wait_for(lambda: camera.status()["phase"] == "error"))
            self.assertEqual(camera.status()["diagnostic"], "frame_dimensions_invalid")
        finally:
            camera.close()

    def test_trial_rotation_flips_real_jpeg_180_and_shares_normalized_frame(self) -> None:
        from io import BytesIO
        from PIL import Image, ImageDraw

        source = Image.new("RGB", (64, 64), "black")
        draw = ImageDraw.Draw(source)
        draw.rectangle((0, 0, 31, 31), fill=(240, 20, 20))
        draw.rectangle((32, 0, 63, 31), fill=(20, 230, 20))
        draw.rectangle((0, 32, 31, 63), fill=(20, 20, 240))
        draw.rectangle((32, 32, 63, 63), fill=(230, 220, 20))
        encoded = BytesIO()
        source.save(encoded, format="JPEG", quality=98, subsampling=0)
        raw_jpeg = encoded.getvalue()

        transport = FakeTransport()
        transport.jpeg = raw_jpeg
        transport.width = transport.height = 64
        callback_frames = []
        camera = DeviceCamera(
            FakeLink(), FakeVoice(), http_connection_factory=transport.factory,
            interval_sec=0.25, accepted_dimensions=((64, 64),),
            on_frame=callback_frames.append, jpeg_rotation_deg=180)
        try:
            self.assertEqual(camera.start()[0], 200)
            self.assertTrue(_wait_for(lambda: camera.status().get("frame_ready")))
            status, frame, _payload = camera.frame_snapshot()
            self.assertEqual(status, 200)
            self.assertEqual(camera.status()["jpeg_rotation_deg"], 180)
            self.assertIsNotNone(frame)
            self.assertIs(callback_frames[-1], frame)
            self.assertIs(frame.jpeg, callback_frames[-1].jpeg)
            self.assertNotEqual(frame.jpeg, raw_jpeg)
            with Image.open(BytesIO(frame.jpeg)) as rotated:
                rotated.load()
                tl, tr, bl, br = [rotated.getpixel(point) for point in
                                  ((8, 8), (56, 8), (8, 56), (56, 56))]
            # The source corners are red, green, blue, yellow. A 180 degree
            # rotation makes the output corners yellow, blue, green, red.
            self.assertGreater(tl[0], tl[2] + 100)
            self.assertGreater(tl[1], tl[2] + 100)
            self.assertGreater(tr[2], tr[0] + 100)
            self.assertGreater(bl[1], bl[0] + 100)
            self.assertGreater(br[0], br[1] + 100)
            self.assertEqual(frame.sequence, 10)
            self.assertEqual((frame.width, frame.height), (64, 64))
        finally:
            camera.close()

    def test_zero_rotation_preserves_raw_jpeg_and_default_status(self) -> None:
        transport = FakeTransport()
        original = transport.jpeg
        camera = DeviceCamera(FakeLink(), FakeVoice(), http_connection_factory=transport.factory,
                              interval_sec=0.25)
        try:
            camera.start()
            self.assertTrue(_wait_for(lambda: camera.status().get("frame_ready")))
            status, frame, _payload = camera.frame_snapshot()
            self.assertEqual(status, 200)
            self.assertIs(frame.jpeg, original)
            self.assertEqual(camera.status()["jpeg_rotation_deg"], 0)
        finally:
            camera.close()

    def test_transition_log_marks_explicit_stop_without_secret(self) -> None:
        link = FakeLink()
        camera = DeviceCamera(link, FakeVoice(), http_connection_factory=FakeTransport().factory)
        try:
            with self.assertLogs("device_camera", level="WARNING") as captured:
                camera.stop()
            joined = "\n".join(captured.output)
            self.assertIn("explicit_stop_requested", joined)
            self.assertNotIn(link.connection["token"], joined)
        finally:
            camera.close()

    def test_single_worker_latest_frame_and_nonblocking_stop(self) -> None:
        link, voice, transport = FakeLink(), FakeVoice(), FakeTransport()
        camera = DeviceCamera(link, voice, http_connection_factory=transport.factory,
                              interval_sec=0.25, timeout_sec=1.0)
        try:
            time.sleep(0.05)
            self.assertEqual(transport.calls, [])  # worker does not capture on boot
            self.assertEqual(camera.start()[0], 200)
            self.assertEqual(camera.start()[0], 200)  # other tab shares this worker
            self.assertTrue(_wait_for(lambda: camera.status().get("frame_ready")))
            status, frame, _payload = camera.frame_snapshot()
            self.assertEqual(status, 200)
            self.assertEqual(frame.sequence, 10)
            self.assertEqual(transport.starts, 1)
            self.assertTrue(all(call[2].get("x-ota-token") == link.connection["token"]
                                for call in transport.calls))
            self.assertTrue(all("?" not in call[1] for call in transport.calls))
            self.assertEqual(transport.asserted_ip, "192.168.1.88")
            self.assertLessEqual(transport.asserted_timeout, 2.0)
            status, payload = camera.stop()
            self.assertEqual(status, 200)
            self.assertIn(payload["phase"], ("stopped", "stopping"))
            self.assertTrue(_wait_for(lambda: camera.status()["phase"] == "stopped"))
            self.assertEqual(camera.frame_snapshot()[0], 409)
            self.assertEqual(transport.stops, 1)
        finally:
            camera.close()

    def test_status_to_frame_new_sequence_is_forward_progress(self) -> None:
        transport = FakeTransport(race_new_frame=True)
        camera = DeviceCamera(FakeLink(), FakeVoice(), http_connection_factory=transport.factory,
                              interval_sec=0.25, timeout_sec=1.0)
        try:
            camera.start()
            self.assertTrue(_wait_for(lambda: camera.status().get("frame_ready")))
            status, frame, _payload = camera.frame_snapshot()
            self.assertEqual(status, 200)
            self.assertEqual(frame.sequence, 11)  # frame header is newer than /status
        finally:
            camera.close()

    def test_nonblocking_remote_stop_is_polled_until_stopped(self) -> None:
        transport = FakeTransport(delayed_stop=True)
        camera = DeviceCamera(FakeLink(), FakeVoice(), http_connection_factory=transport.factory,
                              interval_sec=0.25, timeout_sec=1.0)
        try:
            camera.start()
            self.assertTrue(_wait_for(lambda: camera.status().get("frame_ready")))
            status, payload = camera.stop()
            self.assertEqual(status, 200)
            self.assertIn(payload["phase"], ("stopping", "stopped"))
            self.assertTrue(_wait_for(lambda: camera.status()["phase"] == "stopped"))
            self.assertGreaterEqual(transport.stopping_status_reads, 2)
            self.assertEqual(transport.stops, 1)
        finally:
            camera.close()

    def test_voice_gate_stops_and_resumes_only_same_session(self) -> None:
        link, voice, transport = FakeLink(), FakeVoice(), FakeTransport()
        camera = DeviceCamera(link, voice, http_connection_factory=transport.factory,
                              interval_sec=0.25, timeout_sec=1.0)
        try:
            camera.start()
            self.assertTrue(_wait_for(lambda: camera.status().get("frame_ready")))
            voice.busy = True
            camera._wake.set()
            self.assertTrue(_wait_for(lambda: camera.status()["phase"] == "paused"))
            self.assertEqual(camera.frame_snapshot()[0], 409)
            self.assertTrue(_wait_for(lambda: transport.stops == 1))
            voice.busy = False
            camera._wake.set()
            self.assertTrue(_wait_for(lambda: camera.status().get("frame_ready")))
            self.assertEqual(transport.starts, 2)
        finally:
            camera.close()

    def test_session_change_clears_frame_and_never_autoresumes(self) -> None:
        link, transport = FakeLink(), FakeTransport()
        camera = DeviceCamera(link, FakeVoice(), http_connection_factory=transport.factory,
                              interval_sec=0.25, timeout_sec=1.0)
        try:
            camera.start()
            self.assertTrue(_wait_for(lambda: camera.status().get("frame_ready")))
            link.connection.update(token="new-private-session", boot_id="boot-b",
                                   connection_generation=2)
            state = camera.status()
            self.assertFalse(state["active"])
            self.assertFalse(state["frame_ready"])
            self.assertEqual(state["reason"], "connection_changed")
            self.assertEqual(camera.frame_snapshot()[0], 409)
            time.sleep(0.35)
            self.assertEqual(transport.starts, 1)
            self.assertEqual(camera.status()["reason"], "connection_changed")
            # No stop from the old session is sent through the new connection.
            self.assertEqual(transport.stops, 0)
        finally:
            camera.close()

    def test_transient_preview_get_failure_recovers_on_same_session(self) -> None:
        for path, failure in (("/camera/status", http.client.RemoteDisconnected("private detail")),
                              ("/camera/frame", TimeoutError("private detail"))):
            with self.subTest(path=path):
                transport = FakeTransport()
                transport.fail_next("GET", path, failure)
                camera = DeviceCamera(FakeLink(), FakeVoice(), http_connection_factory=transport.factory,
                                      interval_sec=0.25, timeout_sec=0.2)
                try:
                    with self.assertLogs("device_camera", level="WARNING") as captured:
                        self.assertEqual(camera.start()[0], 200)
                        self.assertTrue(_wait_for(lambda: camera.status().get("frame_ready")))
                    status = camera.status()
                    self.assertEqual(status["phase"], "running")
                    self.assertIsNone(status["diagnostic"])
                    self.assertEqual(status["network_retry_count"], 0)
                    self.assertEqual(transport.starts, 1)
                    self.assertEqual(transport.stops, 0)
                    logs = "\n".join(captured.output)
                    self.assertNotIn("private detail", logs)
                    self.assertIn("class=network_", logs)
                    self.assertGreaterEqual(sum(m == "GET" and p == path
                                                for m, p, _ in transport.calls), 2)
                finally:
                    camera.close()

    def test_transient_get_exhaustion_errors_and_cleans_same_session(self) -> None:
        transport = FakeTransport()
        for _ in range(4):
            transport.fail_next("GET", "/camera/status", OSError("private diagnostic text"))
        camera = DeviceCamera(FakeLink(), FakeVoice(), http_connection_factory=transport.factory,
                              interval_sec=0.25, timeout_sec=0.2)
        try:
            camera.start()
            self.assertTrue(_wait_for(lambda: camera.status()["phase"] == "error"))
            status = camera.status()
            self.assertEqual(status["diagnostic"], "network_os_error")
            self.assertEqual(status["network_retry_count"], 4)
            self.assertEqual(status["reason"], "camera_error")
            public = json.dumps(status)
            self.assertNotIn("private diagnostic text", public)
            self.assertEqual(sum(m == "GET" and p == "/camera/status"
                                 for m, p, _ in transport.calls), 4)
            self.assertEqual(sum(m == "POST" and p == "/camera/start"
                                 for m, p, _ in transport.calls), 1)
            self.assertEqual(transport.stops, 1)
            self.assertFalse(status["frame_ready"])
        finally:
            camera.close()

    def test_session_change_during_get_retry_invalidates_without_resume(self) -> None:
        link, transport = FakeLink(), FakeTransport()
        transport.fail_next("GET", "/camera/status", TimeoutError())
        transport.on_failure = lambda: link.connection.update(
            token="new-private-session", boot_id="boot-b", connection_generation=2)
        camera = DeviceCamera(link, FakeVoice(), http_connection_factory=transport.factory,
                              interval_sec=0.25, timeout_sec=0.2)
        try:
            camera.start()
            self.assertTrue(_wait_for(lambda: camera.status()["reason"] == "connection_changed"))
            time.sleep(0.35)
            status = camera.status()
            self.assertFalse(status["active"])
            self.assertFalse(status["frame_ready"])
            self.assertEqual(status["reason"], "connection_changed")
            self.assertEqual(transport.starts, 1)
            self.assertEqual(transport.stops, 0)
        finally:
            camera.close()

    def test_post_start_transport_failure_is_not_replayed(self) -> None:
        transport = FakeTransport()
        transport.fail_next("POST", "/camera/start", TimeoutError())
        camera = DeviceCamera(FakeLink(), FakeVoice(), http_connection_factory=transport.factory,
                              interval_sec=0.25, timeout_sec=0.2)
        try:
            camera.start()
            self.assertTrue(_wait_for(lambda: camera.status()["phase"] == "error"))
            self.assertEqual(sum(m == "POST" and p == "/camera/start"
                                 for m, p, _ in transport.calls), 1)
            self.assertEqual(transport.stops, 1)
            self.assertEqual(camera.status()["diagnostic"], "transport_error")
        finally:
            camera.close()

    def test_failed_frame_best_effort_stops_same_session_without_leaking_token(self) -> None:
        link, transport = FakeLink(), FakeTransport(bad_checksum=True)
        camera = DeviceCamera(link, FakeVoice(), http_connection_factory=transport.factory,
                              interval_sec=0.25, timeout_sec=1.0)
        try:
            camera.start()
            self.assertTrue(_wait_for(lambda: transport.stops == 1))
            public = json.dumps(camera.status())
            self.assertNotIn(link.connection["token"], public)
            self.assertEqual(camera.status()["phase"], "error")
            self.assertEqual(camera.status()["diagnostic"], "frame_checksum_mismatch")
            self.assertEqual(camera.status()["device_error_code"], "ESP_ERR_UNRECOGNIZED")
            self.assertEqual(camera.status()["network_retry_count"], 0)
            self.assertEqual(sum(method == "GET" and path == "/camera/frame"
                                 for method, path, _ in transport.calls), 1)
            self.assertTrue(all(call[1] != "/camera/frame?token=" + link.connection["token"]
                                for call in transport.calls))
        finally:
            camera.close()

    def test_starting_with_firmware_paused_state_is_not_protocol_error(self) -> None:
        transport = FakeTransport(start_state="paused")
        camera = DeviceCamera(FakeLink(), FakeVoice(), http_connection_factory=transport.factory,
                              interval_sec=0.25, timeout_sec=1.0)
        try:
            self.assertEqual(camera.start()[0], 200)
            self.assertTrue(_wait_for(lambda: camera.status()["phase"] == "paused"))
            self.assertEqual(camera.status()["diagnostic"], None)
            self.assertEqual(camera.status()["reason"], "device_paused")
            self.assertEqual(transport.starts, 1)
        finally:
            camera.close()

    def test_remote_error_exposes_only_esp_enum_or_safe_fallback(self) -> None:
        for source, expected in (("ESP_ERR_INVALID_STATE", "ESP_ERR_INVALID_STATE"),
                                 ("ESP_FAIL", "ESP_FAIL"),
                                 ("ESP_ERR_BAD token=private", "ESP_ERR_UNRECOGNIZED")):
            transport = FakeTransport(remote_error=source)
            camera = DeviceCamera(FakeLink(), FakeVoice(), http_connection_factory=transport.factory,
                                  interval_sec=0.25, timeout_sec=1.0)
            try:
                camera.start()
                self.assertTrue(_wait_for(lambda: camera.status()["phase"] == "error"))
                public = json.dumps(camera.status())
                self.assertIn(expected, public)
                if source != expected:
                    self.assertNotIn(source, public)
                self.assertNotIn("private", public)
                self.assertEqual(camera.status()["diagnostic"], "device_reported_error")
            finally:
                camera.close()

    def test_init_diagnostics_are_range_checked_and_survive_failure_stop(self) -> None:
        values = {"camera_init_stage": "init", "internal_free_before_init": 123456,
                  "internal_largest_before_init": 65432, "dma_free_before_init": 45678,
                  "dma_largest_before_init": 23456}
        transport = FakeTransport(remote_error="ESP_FAIL", diagnostics=values)
        camera = DeviceCamera(FakeLink(), FakeVoice(), http_connection_factory=transport.factory,
                              interval_sec=0.25, timeout_sec=1.0)
        try:
            camera.start()
            self.assertTrue(_wait_for(lambda: camera.status()["phase"] == "error"))
            status = camera.status()
            self.assertEqual(status["device_error_code"], "ESP_FAIL")
            for key, value in values.items():
                self.assertEqual(status[key], value)
            self.assertEqual(transport.stops, 1)
        finally:
            camera.close()

        unsafe = {"camera_init_stage": "init token=leak", "internal_free_before_init": True,
                  "internal_largest_before_init": 0x1_0000_0000,
                  "dma_free_before_init": -1, "dma_largest_before_init": 2048}
        transport = FakeTransport(remote_error="ESP_FAIL", diagnostics=unsafe)
        camera = DeviceCamera(FakeLink(), FakeVoice(), http_connection_factory=transport.factory,
                              interval_sec=0.25, timeout_sec=1.0)
        try:
            camera.start()
            self.assertTrue(_wait_for(lambda: camera.status()["phase"] == "error"))
            status = camera.status()
            self.assertIsNone(status["camera_init_stage"])
            self.assertIsNone(status["internal_free_before_init"])
            self.assertIsNone(status["internal_largest_before_init"])
            self.assertIsNone(status["dma_free_before_init"])
            self.assertEqual(status["dma_largest_before_init"], 2048)
            self.assertNotIn("leak", json.dumps(status))
        finally:
            camera.close()

    def test_rtc_diagnostics_are_whitelisted_and_range_checked(self) -> None:
        camera = DeviceCamera(FakeLink(), FakeVoice())
        try:
            camera._record_remote_diagnostics({"rtc": {
                "stage": "peer_open", "last_rc": -7, "last_state": 3,
                "available": True, "peer_running": False, "peer_connected": False,
                "channel_open": False, "frames_sent": 1, "packets_sent": 2,
                "send_failures": 1, "internal_free": 123456,
                "internal_largest": 6400, "dma_free": 45678, "dma_largest": 4096,
                "sdp": "private SDP", "token": "private token", "extra": "discard",
            }})
            status = camera.status()
            rtc = status["rtc_diagnostics"]
            self.assertEqual(rtc["stage"], "peer_open")
            self.assertEqual(rtc["last_rc"], -7)
            self.assertEqual(rtc["internal_largest"], 6400)
            self.assertNotIn("sdp", rtc)
            self.assertNotIn("token", rtc)
            self.assertNotIn("extra", rtc)

            camera._record_remote_diagnostics({"rtc": {
                "stage": "peer_open", "last_rc": 1 << 40,
                "last_state": True, "frames_sent": -1,
                "peer_running": "yes", "internal_free": True,
            }})
            unsafe = camera.status()["rtc_diagnostics"]
            self.assertNotIn("last_rc", unsafe)
            self.assertNotIn("last_state", unsafe)
            self.assertNotIn("frames_sent", unsafe)
            self.assertNotIn("peer_running", unsafe)
            self.assertNotIn("internal_free", unsafe)
        finally:
            camera.close()

    def test_latched_error_survives_asynchronous_stop_cleanup_until_user_action(self) -> None:
        diagnostics = {"camera_init_stage": "init", "internal_free_before_init": 112000,
                       "internal_largest_before_init": 78000,
                       "dma_free_before_init": 64000, "dma_largest_before_init": 32000}
        transport = FakeTransport(remote_error="ESP_FAIL", delayed_stop=True,
                                  diagnostics=diagnostics,
                                  cleanup_diagnostics={"camera_init_stage": "ready",
                                                       "internal_free_before_init": 0,
                                                       "internal_largest_before_init": 0,
                                                       "dma_free_before_init": 0,
                                                       "dma_largest_before_init": 0})
        camera = DeviceCamera(FakeLink(), FakeVoice(), http_connection_factory=transport.factory,
                              interval_sec=0.25, timeout_sec=1.0)
        try:
            camera.start()
            self.assertTrue(_wait_for(lambda: camera.status()["phase"] == "error"))
            self.assertTrue(_wait_for(lambda: transport.state == "stopped" and
                                      not camera._remote_stopping))
            status = camera.status()
            self.assertEqual(status["phase"], "error")
            self.assertEqual(status["reason"], "device_error")
            self.assertEqual(status["device_error_code"], "ESP_FAIL")
            self.assertEqual(status["camera_init_stage"], "init")
            self.assertEqual(status["internal_free_before_init"], 112000)
            self.assertEqual(status["internal_largest_before_init"], 78000)
            self.assertTrue(status["stop_available"])
            self.assertEqual(transport.stops, 1)
            stopped, payload = camera.stop()
            self.assertEqual(stopped, 200)
            self.assertEqual(payload["phase"], "stopped")
            self.assertIsNone(payload["diagnostic"])
        finally:
            camera.close()


class FakeFrame:
    jpeg = _jpeg()


class FakeUiCamera:
    def status(self) -> dict:
        return {"ok": True, "phase": "running", "active": True,
                "supported": True, "frame_ready": True}

    def start(self):
        return 200, self.status()

    def stop(self):
        return 200, {"ok": True, "phase": "stopped", "active": False}

    def frame_snapshot(self):
        return 200, FakeFrame(), {"ok": True}


class DeviceCameraUiTests(unittest.TestCase):
    def test_binary_route_is_same_origin_and_never_cacheable(self) -> None:
        camera = FakeUiCamera()
        server = make_server("127.0.0.1", 0, {"device_camera": camera})
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=2)
            conn.request("GET", "/api/device/camera/frame.jpg?t=123")
            response = conn.getresponse()
            body = response.read()
            self.assertEqual(response.status, 200)
            self.assertEqual(response.getheader("Content-Type"), "image/jpeg")
            self.assertIn("no-store", response.getheader("Cache-Control"))
            self.assertEqual(response.getheader("Pragma"), "no-cache")
            self.assertEqual(response.getheader("Expires"), "0")
            self.assertEqual(body, FakeFrame.jpeg)
            conn.close()

            router = ApiRouter()
            status, payload = router.handle("GET", "/api/device/camera/status", {}, None,
                                            {"device_camera": camera})
            self.assertEqual(status, 200)
            self.assertNotIn("token", json.dumps(payload).lower())
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)


class CameraDeadlineTests(unittest.TestCase):
    def test_trickling_body_obeys_absolute_deadline(self) -> None:
        class TrickleHandler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Length", "20")
                self.end_headers()
                for _ in range(20):
                    try:
                        self.wfile.write(b"x")
                        self.wfile.flush()
                    except OSError:
                        return
                    time.sleep(0.035)

        server = HTTPServer(("127.0.0.1", 0), TrickleHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=1)
        try:
            conn.request("GET", "/")
            response = conn.getresponse()
            deadline = time.monotonic() + 0.15
            started = time.monotonic()
            with self.assertRaises(CameraProtocolError):
                _read_bounded_response(response, conn, 64, deadline)
            self.assertLess(time.monotonic() - started, 0.4)
        finally:
            conn.close()
            server.shutdown()
            server.server_close()
            thread.join(timeout=1)

    def test_frame_age_adds_device_age_and_local_residence(self) -> None:
        camera = DeviceCamera(FakeLink(), FakeVoice(), interval_sec=0.25)
        try:
            with patch("device_camera.time.monotonic", return_value=100.0):
                with camera._lock:
                    camera._frame = CameraFrame(
                        jpeg=_jpeg(), width=640, height=480, sequence=1,
                        frame_age_ms=2700, fetched_at=99.75,
                        connection_identity=("private",))
                    camera._desired = True
                    camera._phase = "running"
                status = camera.status()
                self.assertEqual(status["frame_age_ms"], 2950)

                with camera._lock:
                    camera._frame = CameraFrame(
                        jpeg=_jpeg(), width=640, height=480, sequence=2,
                        frame_age_ms=2700, fetched_at=99.5,
                        connection_identity=("private",))
                status = camera.status()
                self.assertFalse(status["frame_ready"])
        finally:
            camera.close()


if __name__ == "__main__":
    unittest.main()
