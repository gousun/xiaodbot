from __future__ import annotations

import asyncio
import json
import queue
import unittest
from unittest import mock

from rtc_camera import (
    JpegDataChannelAssembler,
    RTC_CHANNEL_LABEL,
    RTC_FRAME_HEADER,
    RTC_FRAME_MAGIC,
    RTC_FRAME_VERSION,
    RTC_MAX_CHUNK_BYTES,
    RTCProtocolError,
    RtcCameraReceiver,
    TrialCamera,
    _install_esp_peer_sctp_compat,
    _sdp_diagnostic,
    filter_host_sdp,
)
from device_link import DeviceLink


def _synthetic_jpeg(width: int = 640, height: int = 480, app_payload_size: int = 15000) -> bytes:
    app_payload = b"A" * app_payload_size
    app = b"\xff\xe0" + (len(app_payload) + 2).to_bytes(2, "big") + app_payload
    sof = (b"\xff\xc0" + (11).to_bytes(2, "big") + b"\x08" +
           height.to_bytes(2, "big") + width.to_bytes(2, "big") +
           b"\x01\x01\x11\x00")
    sos = b"\xff\xda\x00\x08\x01\x01\x00\x00\x3f\x00"
    return b"\xff\xd8" + app + sof + sos + b"\x11\x22\x33\xff\xd9"


def _pack(sequence: int, jpeg: bytes, offset: int, age_ms: int = 10) -> bytes:
    chunk = jpeg[offset:offset + RTC_MAX_CHUNK_BYTES]
    header = RTC_FRAME_HEADER.pack(
        RTC_FRAME_MAGIC, RTC_FRAME_VERSION, 0, RTC_FRAME_HEADER.size,
        sequence, len(jpeg), offset, 640, 480, age_ms)
    return header + chunk


class TestJpegDataChannelAssembler(unittest.TestCase):
    def test_reassembles_reordered_chunks_and_adds_reassembly_age(self):
        now = [10.0]
        assembler = JpegDataChannelAssembler(clock=lambda: now[0])
        jpeg = _synthetic_jpeg()
        identity = ("192.168.31.78", "boot", 4, b"token-hash")
        second = _pack(7, jpeg, RTC_MAX_CHUNK_BYTES, age_ms=100)
        first = _pack(7, jpeg, 0, age_ms=100)
        self.assertIsNone(assembler.feed(second, identity))
        now[0] += 0.25
        frame = assembler.feed(first, identity)
        self.assertIsNotNone(frame)
        self.assertEqual(frame.jpeg, jpeg)
        self.assertEqual((frame.width, frame.height), (640, 480))
        self.assertEqual(frame.frame_age_ms, 350)
        self.assertEqual(frame.transport, "webrtc_jpeg_datachannel")

    def test_rejects_malformed_bounds_and_dimension_mismatch(self):
        assembler = JpegDataChannelAssembler()
        identity = ("192.168.31.78", "boot", 4, b"hash")
        jpeg = _synthetic_jpeg()
        bad_magic = bytearray(_pack(1, jpeg, 0))
        bad_magic[0] ^= 1
        with self.assertRaises(RTCProtocolError):
            assembler.feed(bytes(bad_magic), identity)
        with self.assertRaises(RTCProtocolError):
            assembler.feed(_pack(1, jpeg, 0)[:-1], identity)
        wrong_dimensions = RTC_FRAME_HEADER.pack(
            RTC_FRAME_MAGIC, RTC_FRAME_VERSION, 0, RTC_FRAME_HEADER.size,
            2, len(jpeg), 0, 320, 240, 0) + jpeg[:RTC_MAX_CHUNK_BYTES]
        with self.assertRaises(RTCProtocolError):
            assembler.feed(wrong_dimensions, identity)

    def test_rejects_expired_frame_after_reassembly(self):
        now = [1.0]
        assembler = JpegDataChannelAssembler(clock=lambda: now[0], max_age_ms=1000)
        identity = ("192.168.31.78", "boot", 4, b"hash")
        jpeg = _synthetic_jpeg()
        self.assertIsNone(assembler.feed(_pack(3, jpeg, 0, age_ms=900), identity))
        now[0] += 0.2
        with self.assertRaisesRegex(RTCProtocolError, "rtc_frame_stale"):
            assembler.feed(_pack(3, jpeg, RTC_MAX_CHUNK_BYTES, age_ms=900), identity)


class TestTrialCameraStatus(unittest.TestCase):
    def test_http_transport_starts_http_capture_without_an_rtc_receiver(self):
        class Link:
            def rtc_camera_snapshot(self):
                return {"supported": True}

        class LegacyCamera:
            _require_wake_session = True

            def __init__(self):
                self.started_with_rtc_only = None

            def _gate(self):
                return True, None, {"ip": "192.168.31.78", "token": "x"}, ("identity",)

            def wait_for_rtc_lease(self, _timeout):
                return True

            def start(self, *, rtc_only=False):
                self.started_with_rtc_only = rtc_only
                return 200, {"ok": True, "state": "starting"}

            def status(self):
                return {"phase": "starting", "active": True, "frame_ready": False}

        legacy = LegacyCamera()
        camera = TrialCamera(Link(), legacy, None, transport="http")
        status, payload = camera.start()
        self.assertEqual(status, 200)
        self.assertFalse(legacy.started_with_rtc_only)
        self.assertEqual(payload["transport"], "http_jpeg")
        self.assertIsNone(payload["rtc_phase"])

    def test_idle_supported_wake_only_camera_is_inactive_not_http_fallback(self):
        class LegacyCamera:
            _require_wake_session = True

            def status(self):
                return {"phase": "stopped", "active": False,
                        "reason": "wake_required", "supported": True}

        class Receiver:
            def status(self):
                return {"supported": True, "phase": "unsupported",
                        "reason": None, "peer_state": "closed"}

        camera = TrialCamera(object(), LegacyCamera(), Receiver())
        status = camera.status()
        self.assertTrue(status["rtc_supported"])
        self.assertEqual(status["transport"], "inactive")
        self.assertEqual(status["reason"], "wake_required")

    def test_handshake_status_exposes_only_sanitized_transport_metadata(self):
        class Link:
            def rtc_camera_snapshot(self):
                return {"supported": True}

        class IceTransport:
            role = "controlling"

        class DtlsTransport:
            state = "connected"
            _role = "client"
            transport = IceTransport()

        class SctpTransport:
            state = "connecting"
            is_server = False
            port = 5000
            _remote_port = 5001
            _association_state = type("AssociationState", (), {"name": "COOKIE_WAIT"})()
            transport = DtlsTransport()

        class PeerConnection:
            connectionState = "connected"
            iceConnectionState = "connected"
            iceGatheringState = "complete"
            sctp = SctpTransport()

        class DataChannel:
            readyState = "connecting"

        secret_sdp = ("v=0\r\na=setup:actpass\r\na=candidate:1 1 UDP 1 192.168.1.2 5000 typ host\r\n"
                      "a=ice-pwd:secret-password\r\n")
        receiver = RtcCameraReceiver(Link())
        receiver._phase = "connecting"
        receiver._pc = PeerConnection()
        receiver._channel = DataChannel()
        receiver._offer_diagnostic = _sdp_diagnostic(secret_sdp)
        receiver._answer_diagnostic = {"setup": "passive", "candidate_count": 1, "bytes": 120}
        receiver._candidate_signals_received = 1

        class LegacyCamera:
            def status(self):
                return {"phase": "starting", "active": True}

        status = TrialCamera(Link(), LegacyCamera(), receiver).status()
        diagnostic = status["rtc_handshake"]
        self.assertTrue(diagnostic["live"])
        self.assertEqual(diagnostic["sctp_state"], "connecting")
        self.assertEqual(diagnostic["dtls_role"], "client")
        self.assertEqual(diagnostic["ice_role"], "controlling")
        self.assertEqual(diagnostic["sctp_role"], "client")
        self.assertEqual(diagnostic["sctp_association_state"], "COOKIE_WAIT")
        self.assertEqual(diagnostic["sctp_local_port"], 5000)
        self.assertEqual(diagnostic["sctp_remote_port"], 5001)
        self.assertEqual(diagnostic["channel_ready_state"], "connecting")
        self.assertEqual(diagnostic["offer"]["setup"], "actpass")
        self.assertEqual(diagnostic["offer"]["candidate_count"], 1)
        self.assertEqual(diagnostic["answer"]["setup"], "passive")
        self.assertEqual(diagnostic["candidate_signals_received"], 1)
        self.assertNotIn("secret-password", json.dumps(status))
        self.assertNotIn("192.168.1.2", json.dumps(status))


class TestRtcFailureCloseIsolation(unittest.TestCase):
    def test_failure_closes_only_the_current_negotiation(self):
        class Link:
            def __init__(self):
                self.signals = []

            def send_camera_rtc_signal(self, session, generation, signal, *, negotiation_id=None):
                self.signals.append((session, generation, signal, negotiation_id))
                return True

        class Peer:
            def __init__(self):
                self.closed = False

            async def close(self):
                self.closed = True

        link = Link()
        receiver = RtcCameraReceiver(link)
        active_pc = Peer()
        receiver._session_id = "current-session"
        receiver._generation = 7
        receiver._negotiation_id = "a" * 32
        receiver._phase = "connecting"
        receiver._pc = active_pc
        asyncio.run(receiver._set_failure("current-session", 7, "a" * 32,
                                          active_pc, "negotiation_timeout"))
        self.assertTrue(active_pc.closed)
        self.assertEqual(len(link.signals), 1)
        self.assertEqual(link.signals[0], (
            "current-session", 7, {"type": "close"}, "a" * 32))

        link.signals.clear()
        new_pc = Peer()
        receiver._session_id = "new-session"
        receiver._generation = 8
        receiver._negotiation_id = "b" * 32
        receiver._phase = "connecting"
        receiver._pc = new_pc
        stale_pc = Peer()
        asyncio.run(receiver._set_failure("old-session", 7, "a" * 32,
                                          stale_pc, "negotiation_timeout"))
        self.assertEqual(link.signals, [])
        self.assertFalse(new_pc.closed)

    def test_connection_generation_change_invalidates_receiver_session(self):
        class Link:
            def rtc_camera_snapshot(self):
                return {"supported": True, "allowed": False}

        receiver = RtcCameraReceiver(Link())
        receiver._session_id = "session-a"
        receiver._generation = 10
        receiver._identity = ("192.168.31.78", "boot-a", 10, b"hash")
        receiver.on_link_session("session-b", 11)
        self.assertIsNone(receiver._session_id)
        self.assertIsNone(receiver._generation)
        self.assertEqual(receiver.status()["reason"], "connection_changed")

    def test_receiver_rejects_stale_negotiation_signal_in_same_ws_session(self):
        class Link:
            def rtc_camera_snapshot(self):
                return {"supported": True, "allowed": True}

        receiver = RtcCameraReceiver(Link())
        receiver._session_id = "test-session"
        receiver._generation = 4
        receiver._negotiation_id = "a" * 32
        receiver._phase = "connecting"
        submitted = []
        receiver._submit = lambda coroutine: submitted.append(coroutine)
        receiver.on_device_signal("test-session", 4, "b" * 32,
                                  {"type": "answer", "sdp": "v=0"})
        self.assertEqual(submitted, [])

    def test_sdp_filter_keeps_only_exact_private_host_candidate(self):
        sdp = (
            "v=0\r\n"
            "a=candidate:1 1 udp 100 192.168.31.199 5000 typ host\r\n"
            "a=candidate:2 1 udp 90 203.0.113.4 6000 typ srflx\r\n"
            "a=candidate:3 1 udp 80 192.168.31.200 7000 typ host\r\n"
            "a=end-of-candidates\r\n"
        )
        filtered = filter_host_sdp(sdp, "192.168.31.199")
        self.assertIn("192.168.31.199", filtered)
        self.assertNotIn("203.0.113.4", filtered)
        self.assertNotIn("192.168.31.200", filtered)


class TestDeviceLinkRTCSignalling(unittest.TestCase):
    def setUp(self):
        self.link = DeviceLink()
        with self.link._lock:
            self.link._device.update(connected=True, session_id="test-session",
                                     capabilities=["camera", "camera_rtc"])
            self.link._diag_connection_generation = 7
            self.link._epoch = 3
            self.link._out = queue.Queue(maxsize=64)

    def tearDown(self):
        self.link.close()

    def test_outgoing_signal_is_bounded_and_generation_bound(self):
        self.assertTrue(self.link.send_camera_rtc_signal(
            "test-session", 7, {"type": "offer", "sdp": "v=0"},
            negotiation_id="a" * 32))
        wire = self.link._out.get_nowait()
        self.assertEqual(wire["type"], "camera.rtc.signal")
        self.assertEqual(wire["session_id"], "test-session")
        self.assertEqual(wire["connection_generation"], 7)
        self.assertEqual(wire["negotiation_id"], "a" * 32)
        self.assertEqual(wire["signal"]["type"], "offer")
        self.assertFalse(self.link.send_camera_rtc_signal(
            "old-session", 7, {"type": "offer", "sdp": "v=0"},
            negotiation_id="a" * 32))
        self.assertFalse(self.link.send_camera_rtc_signal(
            "test-session", 6, {"type": "offer", "sdp": "v=0"},
            negotiation_id="a" * 32))
        self.assertFalse(self.link.send_camera_rtc_signal(
            "test-session", 7, {"type": "offer", "sdp": "x" * 2048},
            negotiation_id="a" * 32))

    def test_incoming_answer_requires_current_authenticated_session(self):
        class Sink:
            def __init__(self):
                self.signals = []

            def on_device_signal(self, session, generation, negotiation_id, signal):
                self.signals.append((session, generation, negotiation_id, signal))

        sink = Sink()
        self.link.bind_rtc_camera_receiver(sink)
        message = {"type": "camera.rtc.signal", "proto": 1,
                   "negotiation_id": "b" * 32,
                   "signal": {"type": "answer", "sdp": "v=0"}}
        self.link._handle_device_message(message, session="test-session",
                                        connection_generation=7)
        self.link._handle_device_message(message, session="stale-session",
                                        connection_generation=7)
        self.link._handle_device_message(message, session="test-session",
                                        connection_generation=6)
        self.assertEqual(len(sink.signals), 1)
        self.assertEqual(sink.signals[0][:3], ("test-session", 7, "b" * 32))

    def test_incoming_candidate_preserves_explicit_single_mline_fields(self):
        class Sink:
            def __init__(self):
                self.signals = []

            def on_device_signal(self, session, generation, negotiation_id, signal):
                self.signals.append(signal)

        sink = Sink()
        self.link.bind_rtc_camera_receiver(sink)
        message = {"type": "camera.rtc.signal", "proto": 1,
                   "negotiation_id": "c" * 32,
                   "signal": {"type": "candidate", "candidate": "candidate:1 1 udp 1 192.168.31.78 5000 typ host",
                              "sdpMid": "0", "sdpMLineIndex": 0}}
        self.link._handle_device_message(message, session="test-session",
                                        connection_generation=7)
        self.assertEqual(len(sink.signals), 1)
        self.assertEqual(sink.signals[0]["sdpMid"], "0")
        self.assertEqual(sink.signals[0]["sdpMLineIndex"], 0)


class TestAiortcDataChannelIntegration(unittest.TestCase):
    def test_esp_peer_sctp_adapter_rejects_already_started_transport(self):
        asyncio.run(self._reject_live_transport())

    async def _reject_live_transport(self):
        from aiortc import RTCConfiguration, RTCPeerConnection

        pc = RTCPeerConnection(RTCConfiguration(iceServers=[]))
        pc.createDataChannel("not_started")
        pc.sctp._RTCSctpTransport__started = True
        try:
            with self.assertRaises(RTCProtocolError) as raised:
                _install_esp_peer_sctp_compat(pc)
            self.assertEqual(str(raised.exception), "sctp_compat_transport_not_new")
        finally:
            await pc.close()

    def test_esp_peer_compat_install_failure_closes_owned_peer_and_is_reported(self):
        asyncio.run(self._compat_install_failure_is_reported())

    async def _compat_install_failure_is_reported(self):
        class Link:
            def __init__(self):
                self.signals = []

            def rtc_camera_snapshot(self):
                return {"supported": True}

            def send_camera_rtc_signal(self, session, generation, signal, *, negotiation_id=None):
                self.signals.append((session, generation, signal, negotiation_id))
                return True

        link = Link()
        receiver = RtcCameraReceiver(link, esp_peer_sctp_compat=True)
        identity = ("192.168.31.20", "boot", 1, b"identity-hash")
        with receiver._lock:
            receiver._session_id = "test-session"
            receiver._generation = 1
            receiver._identity = identity
            receiver._negotiation_id = "a" * 32
            receiver._phase = "starting"
        with mock.patch("rtc_camera._route_local_ip", return_value="192.168.31.10"), \
                mock.patch("rtc_camera._install_esp_peer_sctp_compat",
                           side_effect=RTCProtocolError("sctp_compat_interface_invalid")):
            await receiver._create_offer("test-session", 1, "a" * 32, identity,
                                          "192.168.31.20")
        status = receiver.status()
        self.assertEqual(status["phase"], "error")
        self.assertEqual(status["error_code"], "sctp_compat_interface_invalid")
        self.assertFalse(status["handshake"]["live"])
        self.assertEqual(status["handshake"]["failure"], "sctp_compat_interface_invalid")
        self.assertTrue(any(signal[2]["type"] == "close" for signal in link.signals))

    def test_loopback_peer_pair_completes_dtls_and_transfers_datachannel_frame(self):
        asyncio.run(self._run_loopback_pair())

    async def _run_loopback_pair(self):
        from aiortc import RTCConfiguration, RTCPeerConnection, RTCSessionDescription

        config = RTCConfiguration(iceServers=[])
        offerer = RTCPeerConnection(config)
        answerer = RTCPeerConnection(config)
        channel = offerer.createDataChannel(RTC_CHANNEL_LABEL, ordered=False, maxPacketLifeTime=500)
        opened = asyncio.Event()
        received = asyncio.Event()
        identity = ("192.168.31.78", "test-boot", 1, b"test-session-hash")
        assembler = JpegDataChannelAssembler()
        received_frames = []
        remote_channel = None

        @channel.on("open")
        def _opened():
            opened.set()

        @answerer.on("datachannel")
        def _on_datachannel(remote):
            nonlocal remote_channel
            remote_channel = remote

            @remote.on("message")
            def _on_message(message):
                if isinstance(message, bytes):
                    frame = assembler.feed(message, identity)
                    if frame is not None:
                        received_frames.append(frame)
                        received.set()

        try:
            offer = await offerer.createOffer()
            await asyncio.wait_for(offerer.setLocalDescription(offer), timeout=10)
            host_candidates = []
            for line in offerer.localDescription.sdp.splitlines():
                fields = line.split()
                if len(fields) >= 8 and line.startswith("a=candidate:") and fields[6] == "typ" and fields[7] == "host":
                    host_candidates.append(fields[4])
            filtered_offer = None
            for address in host_candidates:
                try:
                    candidate_sdp = filter_host_sdp(offerer.localDescription.sdp, address)
                except RTCProtocolError:
                    continue
                envelope = {"type": "camera.rtc.signal", "proto": 1,
                            "session_id": "0" * 32, "connection_generation": 1,
                            "epoch": 1, "seq": 1,
                            "signal": {"type": "offer", "sdp": candidate_sdp}}
                if len(json.dumps(envelope, separators=(",", ":")).encode("utf-8")) <= 2047:
                    filtered_offer = candidate_sdp
                    break
            self.assertIsNotNone(filtered_offer)
            await asyncio.wait_for(answerer.setRemoteDescription(offerer.localDescription), timeout=10)
            answer = await answerer.createAnswer()
            await asyncio.wait_for(answerer.setLocalDescription(answer), timeout=10)
            await asyncio.wait_for(offerer.setRemoteDescription(answerer.localDescription), timeout=10)
            await asyncio.wait_for(opened.wait(), timeout=15)
            self.assertIsNotNone(remote_channel)
            self.assertEqual(offerer.sctp.transport.state, "connected")
            self.assertEqual(answerer.sctp.transport.state, "connected")
            payload = _pack(1, _synthetic_jpeg(app_payload_size=200), 0)
            channel.send(payload)
            await asyncio.wait_for(received.wait(), timeout=5)
            self.assertEqual(len(received_frames), 1)
            self.assertEqual((received_frames[0].width, received_frames[0].height), (640, 480))
            self.assertEqual(received_frames[0].transport, "webrtc_jpeg_datachannel")
        finally:
            await offerer.close()
            await answerer.close()

    def test_esp_peer_dtls_sctp_roles_require_adapter_and_keep_stream_id_parity(self):
        asyncio.run(self._run_esp_role_compat())

    async def _run_esp_role_compat(self):
        from aiortc import RTCConfiguration, RTCPeerConnection, RTCSessionDescription

        async def wait_for(predicate, timeout=8.0):
            deadline = asyncio.get_running_loop().time() + timeout
            while asyncio.get_running_loop().time() < deadline:
                if predicate():
                    return
                await asyncio.sleep(0.02)
            self.fail("timed out waiting for aiortc transport state")

        async def negotiate(*, adapt_host):
            offerer = RTCPeerConnection(RTCConfiguration(iceServers=[]))
            answerer = RTCPeerConnection(RTCConfiguration(iceServers=[]))
            host_channel = offerer.createDataChannel("host_to_esp", ordered=False,
                                                    maxPacketLifeTime=500)
            if adapt_host:
                _install_esp_peer_sctp_compat(offerer)
            host_open = asyncio.Event()
            device_open = asyncio.Event()
            frame_received = asyncio.Event()
            identity = ("127.0.0.1", "simulated-esp", 1, b"sctp-role-test")
            assembler = JpegDataChannelAssembler()
            frames = []
            remote_host_channel = None

            @host_channel.on("open")
            def _host_opened():
                host_open.set()

            @answerer.on("datachannel")
            def _on_host_channel(remote):
                nonlocal remote_host_channel
                remote_host_channel = remote

                @remote.on("message")
                def _on_host_message(message):
                    if isinstance(message, bytes):
                        frame = assembler.feed(message, identity)
                        if frame is not None:
                            frames.append(frame)
                            frame_received.set()

            try:
                offer = await offerer.createOffer()
                await offerer.setLocalDescription(offer)
                await answerer.setRemoteDescription(offerer.localDescription)
                # Model the ESP peer mapping: DTLS client means SCTP client.
                _install_esp_peer_sctp_compat(answerer)
                esp_channel = answerer.createDataChannel("esp_to_host", ordered=True)

                @esp_channel.on("open")
                def _device_opened():
                    device_open.set()

                answer = await answerer.createAnswer()
                active_sdp = "\r\n".join(
                    "a=setup:active" if line.startswith("a=setup:") else line
                    for line in answer.sdp.split("\r\n"))
                await answerer.setLocalDescription(
                    RTCSessionDescription(sdp=active_sdp, type="answer"))
                await offerer.setRemoteDescription(answerer.localDescription)
                await wait_for(lambda: (
                    offerer.sctp.transport.state == "connected" and
                    answerer.sctp.transport.state == "connected"))
                if not adapt_host:
                    await asyncio.sleep(0.25)
                    self.assertEqual(offerer.sctp.state, "connecting")
                    self.assertEqual(answerer.sctp.state, "connecting")
                    self.assertEqual(offerer.sctp._association_state.name, "COOKIE_WAIT")
                    self.assertEqual(answerer.sctp._association_state.name, "COOKIE_WAIT")
                    self.assertNotEqual(host_channel.readyState, "open")
                    return

                await asyncio.wait_for(host_open.wait(), timeout=8)
                await asyncio.wait_for(device_open.wait(), timeout=8)
                self.assertTrue(offerer.sctp.is_server)
                self.assertFalse(answerer.sctp.is_server)
                self.assertEqual(offerer.sctp.transport._role, "server")
                self.assertEqual(answerer.sctp.transport._role, "client")
                self.assertIsNotNone(remote_host_channel)
                self.assertEqual(host_channel.id % 2, 1)  # DTLS server: odd stream ID
                self.assertEqual(esp_channel.id % 2, 0)  # DTLS client: even stream ID

                class Link:
                    def rtc_camera_snapshot(self):
                        return {"supported": True}

                class LegacyCamera:
                    def status(self):
                        return {"phase": "running", "active": True}

                receiver = RtcCameraReceiver(Link(), esp_peer_sctp_compat=True)
                receiver._pc = offerer
                receiver._channel = host_channel
                receiver._phase = "connected"
                status = TrialCamera(Link(), LegacyCamera(), receiver).status()
                self.assertEqual(status["rtc_handshake"]["sctp_role_policy"],
                                 "dtls_role_esp_peer")
                self.assertEqual(status["rtc_handshake"]["channel_id"], host_channel.id)

                jpeg = _synthetic_jpeg(app_payload_size=15000)
                for offset in range(0, len(jpeg), RTC_MAX_CHUNK_BYTES):
                    host_channel.send(_pack(27, jpeg, offset))
                await asyncio.wait_for(frame_received.wait(), timeout=5)
                self.assertEqual(len(frames), 1)
                self.assertEqual(frames[0].jpeg, jpeg)
                self.assertEqual((frames[0].width, frames[0].height), (640, 480))
                return {
                    "host_channel_id": host_channel.id,
                    "device_channel_id": esp_channel.id,
                    "host_role": offerer.sctp.is_server and "server" or "client",
                    "device_role": answerer.sctp.is_server and "server" or "client",
                }
            finally:
                await offerer.close()
                await answerer.close()

        await negotiate(adapt_host=False)
        result = await negotiate(adapt_host=True)
        self.assertEqual(result["host_channel_id"] % 2, 1)
        self.assertEqual(result["device_channel_id"] % 2, 0)


if __name__ == "__main__":
    unittest.main()
