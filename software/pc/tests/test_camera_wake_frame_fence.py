from __future__ import annotations
import threading
import time
import unittest
from types import SimpleNamespace

from device_camera import CameraFrame, DeviceCamera
from test_device_camera import FakeTransport
from test_host_wiring import WiringHarness
from trial_pipeline import TrialPipeline
from wake_rtc_session import WakeRtcSessionCoordinator


class MutableWakeVoice:
    def __init__(self, epoch=1):
        self.epoch = epoch
        self.active = True

    def status(self):
        return {"ok": True, "voice": {
            "busy": True, "worker_active": True, "device_playback_busy": False,
            "phase": "idle", "session": {"active": self.active, "epoch": self.epoch},
        }}


class FakeLease:
    def start(self):
        return True

    def refresh(self):
        return True

    def stop(self):
        return True


class FakeRtcReceiver:
    def stop(self, *, reason):
        return None


class CameraFacade:
    def __init__(self, camera):
        self.camera = camera

    def start(self):
        return self.camera.start()

    def stop(self, *, manual=True):
        return self.camera.stop()

    def status(self):
        return self.camera.status()


class CameraWakeFrameFenceTests(WiringHarness):
    def setUp(self):
        super().setUp()
        self.wiring.detach()
        self.clock.now = time.monotonic()
        self.pipeline = TrialPipeline({}, action_base_url="http://127.0.0.1:1")
        self.pipeline._device_link = self.link
        self.pipeline.bind_session_epoch_provider(self.voice.current_session_epoch)
        from host_wiring import HostWiring
        self.wiring = HostWiring(runtime=self.runtime, pipeline=self.pipeline,
                                 voice=self.voice, link=self.link,
                                 conversation_log=self.bus, clock=self.clock)
        self.wiring.attach()

    def _frame(self, *, epoch, identity=None, sequence=90):
        identity = identity or DeviceCamera._connection_identity(self.link.connection)
        return CameraFrame(jpeg=b"synthetic", width=640, height=480, sequence=sequence,
                           frame_age_ms=1, fetched_at=time.monotonic(),
                           connection_identity=identity, wake_epoch=epoch)

    def test_no_session_frame_never_enters_pipeline_or_face(self):
        result = self.wiring.on_camera_frame(self._frame(epoch=1))
        self.assertEqual(result["reason"], "no_session")
        self.assertEqual(len(self.pipeline._frames), 0)
        self.assertEqual(self.face.submitted, [])

    def test_old_connection_and_old_wake_never_enter_pipeline_or_face(self):
        self.open_session(epoch=7)
        source = DeviceCamera._connection_identity(self.link.connection)
        old_token = (source[0], "old-device-token", source[2], source[3])
        result_connection = self.wiring.on_camera_frame(
            self._frame(epoch=7, identity=old_token, sequence=91))
        self.assertEqual(result_connection["reason"], "stale_source")
        self.assertEqual(len(self.pipeline._frames), 0)
        self.assertEqual(self.face.submitted, [])
        result_epoch = self.wiring.on_camera_frame(self._frame(epoch=6, sequence=92))
        self.assertEqual(result_epoch["reason"], "stale_wake")
        self.assertEqual(len(self.pipeline._frames), 0)
        self.assertEqual(self.face.submitted, [])

    def test_unknown_source_shape_fails_closed_before_consumers(self):
        self.open_session(epoch=7)
        result = self.wiring.on_camera_frame(
            self._frame(epoch=7, identity=("one", "two", "three"), sequence=96))
        self.assertEqual(result["reason"], "unknown_source")
        self.assertEqual(len(self.pipeline._frames), 0)
        self.assertEqual(self.face.submitted, [])

    def test_frame_snapshot_rejects_cached_old_wake_then_accepts_new_epoch_frame(self):
        self.voice.active = True
        self.voice.epoch = 1
        camera = DeviceCamera(self.link, self.voice,
                              http_connection_factory=FakeTransport().factory,
                              require_wake_session=True)
        identity = DeviceCamera._connection_identity(self.link.connection)
        old_frame = self._frame(epoch=1, identity=identity, sequence=97)
        new_frame = self._frame(epoch=2, identity=identity, sequence=98)
        try:
            with camera._lock:
                camera._desired = True
                camera._identity = identity
                camera._phase = "running"
                camera._frame = old_frame
            status, frame, _payload = camera.frame_snapshot()
            self.assertEqual(status, 200)
            self.assertIs(frame, old_frame)

            # No coordinator tick/stop occurs between the wake epochs.
            self.voice.epoch = 2
            status, frame, payload = camera.frame_snapshot()
            self.assertEqual(status, 409)
            self.assertIsNone(frame)
            self.assertEqual(payload["reason"], "stale_wake")
            self.assertIs(camera._frame, old_frame,
                          "a stale read must not clear or mutate camera ownership")

            with camera._lock:
                camera._frame = new_frame
            status, frame, _payload = camera.frame_snapshot()
            self.assertEqual(status, 200)
            self.assertIs(frame, new_frame)
        finally:
            camera.stop()
            camera.close(timeout=1)

    def test_old_status_or_snapshot_gate_cannot_invalidate_new_activation(self):
        for reader_name in ("status", "frame_snapshot"):
            with self.subTest(reader=reader_name):
                link = self.link
                link.connection.update({"boot_id": "boot-old", "connection_generation": 30})
                voice = MutableWakeVoice(epoch=1)
                camera = DeviceCamera(link, voice,
                                      http_connection_factory=FakeTransport().factory,
                                      require_wake_session=True)
                camera._cycle = lambda: None
                entered, release = threading.Event(), threading.Event()
                original_gate = camera._gate

                def gated_gate(snapshot=None):
                    result = original_gate(snapshot)
                    if threading.current_thread().name == "old-camera-read":
                        entered.set()
                        if not release.wait(2):
                            raise TimeoutError("old_read_gate_timeout")
                    return result

                camera._gate = gated_gate
                try:
                    self.assertEqual(camera.start()[0], 200)
                    old_identity = camera._identity
                    old_generation = camera._activation_generation
                    read_result = []
                    reader = threading.Thread(
                        target=lambda: read_result.append(getattr(camera, reader_name)()),
                        name="old-camera-read", daemon=True)
                    reader.start()
                    self.assertTrue(entered.wait(1))

                    camera.stop()
                    link.connection.update({"token": "new-device-token",
                                            "boot_id": "boot-new"})
                    voice.epoch = 2
                    self.assertEqual(camera.start()[0], 200)
                    new_generation = camera._activation_generation
                    new_identity = camera._identity
                    self.assertGreater(new_generation, old_generation)
                    self.assertNotEqual(new_identity, old_identity)
                    release.set()
                    reader.join(1)
                    self.assertFalse(reader.is_alive())
                    with camera._lock:
                        self.assertTrue(camera._desired,
                                        "an old read snapshot must not invalidate the new activation")
                        self.assertEqual(camera._activation_generation, new_generation)
                        self.assertEqual(camera._identity, new_identity)
                finally:
                    release.set()
                    camera.stop()
                    camera.close(timeout=1)

    def test_current_http_vga_frame_reaches_real_pipeline_and_fake_face_worker(self):
        self.open_session(epoch=8)
        result = self.wiring.on_camera_frame(self._frame(epoch=8, sequence=93))
        self.assertTrue(result["submitted"], result)
        self.assertEqual(len(self.face.submitted), 1)
        self.assertEqual(len(self.pipeline._frames), 1)
        retained, metadata = self.pipeline.vision_snapshot(now=time.monotonic())
        self.assertIsNotNone(retained)
        self.assertTrue(metadata["included"])
        self.assertEqual(metadata["sequence"], 93)

    def test_face_disabled_does_not_disable_pipeline_vision(self):
        self.open_session(epoch=9)
        self.runtime._face = None
        result = self.wiring.on_camera_frame(self._frame(epoch=9, sequence=94))
        self.assertFalse(result["submitted"])
        self.assertEqual(result["reason"], "face_disabled")
        self.assertEqual(len(self.pipeline._frames), 1)
        retained, metadata = self.pipeline.vision_snapshot(now=time.monotonic())
        self.assertIsNotNone(retained)
        self.assertTrue(metadata["included"])

    def test_pipeline_read_fence_rejects_frame_if_epoch_changes_after_host_fence(self):
        self.open_session(epoch=10)
        entered, release = threading.Event(), threading.Event()
        actual_pipeline = self.pipeline

        class GatedPipeline:
            def on_frame(self, frame):
                entered.set()
                if not release.wait(2):
                    raise TimeoutError("pipeline_frame_gate_timeout")
                actual_pipeline.on_frame(frame)

            def vision_snapshot(self, now=None):
                return actual_pipeline.vision_snapshot(now=now)

        from host_wiring import HostWiring
        self.wiring.detach()
        self.wiring = HostWiring(runtime=self.runtime, pipeline=GatedPipeline(),
                                 voice=self.voice, link=self.link,
                                 conversation_log=self.bus, clock=self.clock)
        self.wiring.attach()
        frame = self._frame(epoch=10, sequence=95)
        result_box = []
        thread = threading.Thread(target=lambda: result_box.append(
            self.wiring.on_camera_frame(frame)), daemon=True)
        thread.start()
        try:
            self.assertTrue(entered.wait(1), "HostWiring did not reach pipeline fanout")
            self.voice.epoch = 11
            self.wiring.poll()
            release.set()
            thread.join(2)
            self.assertFalse(thread.is_alive())
            self.assertEqual(len(result_box), 1)
            self.assertFalse(result_box[0]["submitted"])
            self.assertEqual(self.face.submitted, [])
            retained, metadata = actual_pipeline.vision_snapshot(now=time.monotonic())
            self.assertIsNone(retained)
            self.assertEqual(metadata["reason"], "no_frame")
        finally:
            release.set()

    def test_device_camera_discards_inflight_old_activation_response(self):
        link = self.link
        voice = MutableWakeVoice(epoch=1)
        transport = FakeTransport()
        first_entered, release_first = threading.Event(), threading.Event()
        second_entered, release_second = threading.Event(), threading.Event()
        lock = threading.Lock()
        frame_gets = 0
        callbacks = []
        original = transport.respond

        def gated_respond(method, path, headers):
            nonlocal frame_gets
            if method == "GET" and path == "/camera/frame":
                with lock:
                    frame_gets += 1
                    current = frame_gets
                if current == 1:
                    first_entered.set()
                    if not release_first.wait(3):
                        raise TimeoutError("old_frame_gate_timeout")
                elif current == 2:
                    second_entered.set()
                    if not release_second.wait(3):
                        raise TimeoutError("new_frame_gate_timeout")
            return original(method, path, headers)

        transport.respond = gated_respond
        camera = DeviceCamera(link, voice, http_connection_factory=transport.factory,
                              interval_sec=5, timeout_sec=1, on_frame=callbacks.append,
                              require_wake_session=True)
        try:
            self.assertEqual(camera.start()[0], 200)
            self.assertTrue(first_entered.wait(2))
            old_generation = camera._activation_generation
            camera.stop()
            voice.epoch = 2
            self.assertEqual(camera.start()[0], 200)
            self.assertGreater(camera._activation_generation, old_generation)
            release_first.set()
            self.assertTrue(second_entered.wait(2), "new activation did not reach its own GET")
            self.assertEqual(callbacks, [], "old response must not invoke the frame callback")
            release_second.set()
            deadline = time.monotonic() + 2
            while not callbacks and time.monotonic() < deadline:
                time.sleep(.01)
            self.assertEqual([frame.wake_epoch for frame in callbacks], [2])
        finally:
            release_first.set()
            release_second.set()
            camera.stop()
            camera.close(timeout=1)

    def test_old_activation_timeout_cannot_fail_or_cleanup_new_activation(self):
        voice = MutableWakeVoice(epoch=1)
        transport = FakeTransport()
        first_entered, release_first = threading.Event(), threading.Event()
        second_entered, release_second = threading.Event(), threading.Event()
        lock = threading.Lock()
        frame_gets = 0
        callbacks = []
        original = transport.respond

        def gated_respond(method, path, headers):
            nonlocal frame_gets
            if method == "GET" and path == "/camera/frame":
                with lock:
                    frame_gets += 1
                    current = frame_gets
                if current == 1:
                    first_entered.set()
                    if not release_first.wait(3):
                        raise TimeoutError("old_frame_gate_timeout")
                    raise TimeoutError("old_activation_request_timeout")
                if current == 2:
                    second_entered.set()
                    if not release_second.wait(3):
                        raise TimeoutError("new_frame_gate_timeout")
            return original(method, path, headers)

        transport.respond = gated_respond
        camera = DeviceCamera(self.link, voice, http_connection_factory=transport.factory,
                              interval_sec=5, timeout_sec=1, on_frame=callbacks.append,
                              require_wake_session=True)
        try:
            self.assertEqual(camera.start()[0], 200)
            self.assertTrue(first_entered.wait(2))
            old_identity = camera._identity
            camera.stop()
            voice.epoch = 2
            self.assertEqual(camera.start()[0], 200)
            release_first.set()
            self.assertTrue(second_entered.wait(2), "new activation did not retry with its own GET")
            with camera._lock:
                self.assertTrue(camera._desired)
                self.assertEqual(camera._identity, old_identity)
                self.assertFalse(camera._error_latched)
            self.assertEqual(callbacks, [], "old timeout must not publish or clean up the new activation")
            release_second.set()
            deadline = time.monotonic() + 2
            while not callbacks and time.monotonic() < deadline:
                time.sleep(.01)
            self.assertEqual([frame.wake_epoch for frame in callbacks], [2])
            with camera._lock:
                self.assertTrue(camera._desired)
                self.assertEqual(camera._identity, old_identity)
                self.assertFalse(camera._error_latched)
        finally:
            release_first.set()
            release_second.set()
            camera.stop()
            camera.close(timeout=1)

    def test_fail_helper_rechecks_generation_atomically_after_entry_gap(self):
        voice = MutableWakeVoice(epoch=1)
        transport = FakeTransport()
        camera = DeviceCamera(self.link, voice, http_connection_factory=transport.factory,
                              interval_sec=5, timeout_sec=1, require_wake_session=True)
        camera._cycle = lambda: None
        entered, release = threading.Event(), threading.Event()
        original_fail = camera._fail

        def gated_fail(*args, **kwargs):
            entered.set()
            if not release.wait(2):
                raise TimeoutError("fail_entry_gate_timeout")
            return original_fail(*args, **kwargs)

        camera._fail = gated_fail
        try:
            self.assertEqual(camera.start()[0], 200)
            old_generation = camera._activation_generation
            identity = camera._identity
            worker = threading.Thread(target=lambda: camera._fail(
                "camera_error", identity=identity, expected_generation=old_generation),
                daemon=True)
            worker.start()
            self.assertTrue(entered.wait(1))
            camera.stop()
            voice.epoch = 2
            self.assertEqual(camera.start()[0], 200)
            release.set()
            worker.join(1)
            self.assertFalse(worker.is_alive())
            with camera._lock:
                self.assertTrue(camera._desired)
                self.assertEqual(camera._identity, identity)
                self.assertFalse(camera._error_latched)
            self.assertEqual(transport.stops, 0)
        finally:
            release.set()
            camera.stop()
            camera.close(timeout=1)

    def test_failure_stop_helper_rechecks_generation_before_http_stop(self):
        voice = MutableWakeVoice(epoch=1)
        transport = FakeTransport()
        camera = DeviceCamera(self.link, voice, http_connection_factory=transport.factory,
                              interval_sec=5, timeout_sec=1, require_wake_session=True)
        camera._cycle = lambda: None
        entered, release = threading.Event(), threading.Event()
        original_stop = camera._stop_with_connection

        def gated_stop(*args, **kwargs):
            if kwargs.get("origin") == "failure_cleanup":
                entered.set()
                if not release.wait(2):
                    raise TimeoutError("failure_stop_gate_timeout")
            return original_stop(*args, **kwargs)

        camera._stop_with_connection = gated_stop
        try:
            self.assertEqual(camera.start()[0], 200)
            old_generation = camera._activation_generation
            identity = camera._identity
            with camera._lock:
                camera._remote_may_be_active = True
            worker = threading.Thread(target=lambda: camera._fail(
                "camera_error", identity=identity,
                expected_generation=old_generation), daemon=True)
            worker.start()
            self.assertTrue(entered.wait(1), "failure did not capture cleanup work")
            camera.stop()
            voice.epoch = 2
            self.assertEqual(camera.start()[0], 200)
            release.set()
            worker.join(1)
            self.assertFalse(worker.is_alive())
            with camera._lock:
                self.assertTrue(camera._desired)
                self.assertEqual(camera._identity, identity)
                self.assertFalse(camera._error_latched)
            self.assertEqual(transport.stops, 0,
                             "stale failure cleanup must not stop the new activation")
        finally:
            release.set()
            camera.stop()
            camera.close(timeout=1)

    def test_submitted_old_stop_finishes_before_new_start_post(self):
        voice = MutableWakeVoice(epoch=1)
        transport = FakeTransport()
        callbacks = []
        camera = DeviceCamera(self.link, voice, http_connection_factory=transport.factory,
                              interval_sec=5, timeout_sec=1, on_frame=callbacks.append,
                              require_wake_session=True)
        real_cycle = camera._cycle
        camera._cycle = lambda: None
        stop_entered, release_stop, start_entered = (
            threading.Event(), threading.Event(), threading.Event())
        order = []
        original_respond = transport.respond

        def controlled_respond(method, path, headers):
            if method == "POST" and path == "/camera/stop":
                order.append("stop")
                stop_entered.set()
                if not release_stop.wait(3):
                    raise TimeoutError("submitted_stop_gate_timeout")
            elif method == "POST" and path == "/camera/start":
                order.append("start")
                start_entered.set()
            return original_respond(method, path, headers)

        transport.respond = controlled_respond
        try:
            self.assertEqual(camera.start()[0], 200)
            old_generation = camera._activation_generation
            connection = dict(self.link.connection)
            with camera._lock:
                camera._remote_may_be_active = True
            stop_thread = threading.Thread(target=lambda: camera._stop_with_connection(
                connection, origin="failure_cleanup", expected_generation=old_generation),
                daemon=True)
            stop_thread.start()
            self.assertTrue(stop_entered.wait(1))

            camera.stop()
            voice.epoch = 2
            self.assertEqual(camera.start()[0], 200)
            start_thread = threading.Thread(target=real_cycle, daemon=True)
            start_thread.start()
            self.assertFalse(start_entered.wait(.1),
                             "new start POST must wait behind an already submitted stop")
            release_stop.set()
            self.assertTrue(start_entered.wait(2))
            stop_thread.join(1)
            start_thread.join(2)
            self.assertFalse(stop_thread.is_alive())
            self.assertFalse(start_thread.is_alive())
            self.assertEqual(order[:2], ["stop", "start"])
            self.assertTrue(callbacks)
            self.assertEqual(callbacks[-1].wake_epoch, 2)
        finally:
            release_stop.set()
            camera.stop()
            camera.close(timeout=1)

    def test_coordinator_epoch_handoff_rejects_old_response_and_accepts_new_frame(self):
        self.voice.active = True
        self.voice.epoch = 2
        self.wiring.poll()
        transport = FakeTransport()
        first_entered, release_first = threading.Event(), threading.Event()
        second_entered, release_second = threading.Event(), threading.Event()
        lock = threading.Lock()
        frame_gets = 0
        published = []
        original = transport.respond

        def gated_respond(method, path, headers):
            nonlocal frame_gets
            if method == "GET" and path == "/camera/frame":
                with lock:
                    frame_gets += 1
                    current = frame_gets
                event_entered, event_release = ((first_entered, release_first) if current == 1
                                                else (second_entered, release_second)
                                                if current == 2 else (None, None))
                if event_entered is not None:
                    event_entered.set()
                    if not event_release.wait(3):
                        raise TimeoutError("coordinator_frame_gate_timeout")
            return original(method, path, headers)

        transport.respond = gated_respond
        camera = DeviceCamera(self.link, self.voice,
                              http_connection_factory=transport.factory,
                              interval_sec=5, timeout_sec=1, require_wake_session=True)
        def host_sink(frame):
            published.append(frame)
            self.wiring.on_camera_frame(frame)
        camera._on_frame = host_sink
        coordinator = WakeRtcSessionCoordinator(
            self.voice, self.link, CameraFacade(camera), FakeRtcReceiver(), self.pipeline,
            transport="http", camera_lease=FakeLease())
        try:
            coordinator._tick()
            self.assertTrue(first_entered.wait(2), {"coordinator": coordinator.status(), "paths": [(m, p) for m, p, _h in transport.calls], "camera": camera.status().get("reason")})
            self.assertEqual(camera._frame, None)
            self.voice.epoch = 3
            self.wiring.poll()
            coordinator._tick()
            release_first.set()
            self.assertTrue(second_entered.wait(2), "new epoch did not start a fresh HTTP fetch")
            self.assertEqual(published, [], "old-epoch response must not reach HostWiring")
            self.assertEqual(len(self.pipeline._frames), 0)
            self.assertEqual(self.face.submitted, [])
            release_second.set()
            deadline = time.monotonic() + 2
            # The sink appends to published before forwarding to HostWiring.
            # Wait for the complete callback, preserving the downstream fences.
            while not (published and self.face.submitted and self.pipeline._frames) and time.monotonic() < deadline:
                time.sleep(.01)
            self.assertEqual([frame.wake_epoch for frame in published], [3])
            self.assertEqual(len(self.face.submitted), 1)
            self.assertEqual(len(self.pipeline._frames), 1)
            retained, metadata = self.pipeline.vision_snapshot(now=time.monotonic())
            self.assertIsNotNone(retained)
            self.assertTrue(metadata["included"])
        finally:
            release_first.set()
            release_second.set()
            coordinator.close()
            camera.stop()
            camera.close(timeout=1)


if __name__ == "__main__":
    unittest.main(verbosity=2)





