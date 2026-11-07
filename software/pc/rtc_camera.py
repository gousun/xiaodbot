"""LAN-only JPEG-over-WebRTC DataChannel receiver for the ESP camera preview.

This is deliberately a data channel transport, not an RTP video track. Signalling
is carried only over the authenticated DeviceLink session which owns the camera.
"""
from __future__ import annotations

import asyncio
import importlib.util
import ipaddress
import socket
import struct
import threading
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable

from device_camera import CameraFrame, DeviceCamera

RTC_CHANNEL_LABEL = "xiaod.camera.jpeg.v1"
RTC_FRAME_MAGIC = b"XDJ1"
RTC_FRAME_VERSION = 1
RTC_FRAME_HEADER = struct.Struct("!4sBBHIIIHHI")
RTC_MAX_FRAME_BYTES = 128 * 1024
RTC_MAX_CHUNK_BYTES = 12 * 1024
RTC_MAX_PACKET_BYTES = RTC_FRAME_HEADER.size + RTC_MAX_CHUNK_BYTES
RTC_MAX_AGE_MS = 5000
RTC_ASSEMBLY_TIMEOUT_SEC = 1.5
RTC_MAX_ASSEMBLIES = 2
RTC_SIGNAL_MAX_BYTES = 2047
RTC_TARGET_FPS = 2
RTC_LEASE_MS = 15000
RTC_DIMENSIONS = ((640, 480),)
_NO_EXPECTED_PEER = object()
_ESP_PEER_COMPAT_SCTP_TYPE: type | None = None


def _sdp_diagnostic(sdp: str | None) -> dict[str, Any] | None:
    """Return only bounded, non-secret SDP metadata for diagnostics."""
    if not isinstance(sdp, str):
        return None
    raw = sdp.encode("utf-8")
    setup = None
    for line in sdp.splitlines():
        if line.startswith("a=setup:"):
            value = line[8:].strip().lower()
            if value in ("active", "passive", "actpass", "holdconn"):
                setup = value
            break
    return {
        "setup": setup,
        "candidate_count": sum(line.startswith("a=candidate:") for line in sdp.splitlines()),
        "bytes": len(raw),
    }


def _install_esp_peer_sctp_compat(pc: Any) -> None:
    """Adapt only this aiortc peer's SCTP role to the ESP peer DTLS role."""
    global _ESP_PEER_COMPAT_SCTP_TYPE
    try:
        from aiortc.rtcsctptransport import RTCSctpTransport
    except Exception:
        raise RTCProtocolError("sctp_compat_dependency_invalid") from None
    sctp = getattr(pc, "sctp", None)
    if type(sctp) is not RTCSctpTransport:
        raise RTCProtocolError("sctp_compat_transport_type_invalid")
    dtls = getattr(sctp, "transport", None)
    if (dtls is None or not hasattr(dtls, "_role") or
            not hasattr(sctp, "_data_channel_id") or
            not callable(getattr(sctp, "start", None)) or
            not callable(getattr(sctp, "_data_channel_flush", None))):
        raise RTCProtocolError("sctp_compat_interface_invalid")
    association_state = getattr(sctp, "_association_state", None)
    association_name = getattr(association_state, "name", None)
    started = getattr(sctp, "_RTCSctpTransport__started", None)
    if (getattr(sctp, "state", None) != "new" or association_name != "CLOSED" or
            started is not False):
        raise RTCProtocolError("sctp_compat_transport_not_new")
    if _ESP_PEER_COMPAT_SCTP_TYPE is None:
        class EspPeerRoleSctpTransport(RTCSctpTransport):
            __slots__ = ()

            @property
            def is_server(self) -> bool:
                role = getattr(self.transport, "_role", None)
                if role == "server":
                    return True
                if role == "client":
                    return False
                return super().is_server

            async def start(self, remoteCaps: Any, remotePort: int) -> None:
                role = getattr(self.transport, "_role", None)
                if role not in ("client", "server"):
                    raise RTCProtocolError("sctp_compat_dtls_role_unresolved")
                await super().start(remoteCaps, remotePort)

            async def _data_channel_flush(self) -> None:
                if (self._association_state == self.State.ESTABLISHED and
                        not getattr(self, "_esp_peer_parity_pinned", False)):
                    role = getattr(self.transport, "_role", None)
                    if role not in ("client", "server"):
                        raise RTCProtocolError("sctp_compat_dtls_role_unresolved")
                    # RFC 8832 stream ID parity follows DTLS role, independently
                    # of which side initiates the SCTP association.
                    self._data_channel_id = 1 if role == "server" else 0
                    self._esp_peer_parity_pinned = True
                await super()._data_channel_flush()

        _ESP_PEER_COMPAT_SCTP_TYPE = EspPeerRoleSctpTransport
    try:
        sctp.__class__ = _ESP_PEER_COMPAT_SCTP_TYPE
    except (TypeError, AttributeError):
        raise RTCProtocolError("sctp_compat_instance_adaptation_failed") from None
    sctp._esp_peer_sctp_role_compat = True
    sctp._esp_peer_parity_pinned = False


class RTCProtocolError(ValueError):
    """A bounded, public-safe protocol failure code."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


@dataclass
class _FrameAssembly:
    sequence: int
    total: int
    width: int
    height: int
    age_ms: int
    created_at: float
    chunks: dict[int, bytes] = field(default_factory=dict)


def jpeg_dimensions(jpeg: bytes) -> tuple[int, int]:
    """Read dimensions from a JPEG SOF marker without decoding image pixels."""
    if not isinstance(jpeg, bytes) or len(jpeg) < 12 or not jpeg.startswith(b"\xff\xd8"):
        raise RTCProtocolError("jpeg_marker_invalid")
    pos = 2
    sof_markers = {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
                   0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}
    while pos < len(jpeg):
        if jpeg[pos] != 0xFF:
            raise RTCProtocolError("jpeg_marker_invalid")
        while pos < len(jpeg) and jpeg[pos] == 0xFF:
            pos += 1
        if pos >= len(jpeg):
            break
        marker = jpeg[pos]
        pos += 1
        if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7 or marker == 0x01:
            if marker == 0xD9:
                break
            continue
        if pos + 2 > len(jpeg):
            raise RTCProtocolError("jpeg_marker_invalid")
        segment_len = int.from_bytes(jpeg[pos:pos + 2], "big")
        if segment_len < 2 or pos + segment_len > len(jpeg):
            raise RTCProtocolError("jpeg_marker_invalid")
        if marker in sof_markers:
            if segment_len < 8:
                raise RTCProtocolError("jpeg_marker_invalid")
            height = int.from_bytes(jpeg[pos + 3:pos + 5], "big")
            width = int.from_bytes(jpeg[pos + 5:pos + 7], "big")
            if width <= 0 or height <= 0:
                raise RTCProtocolError("jpeg_dimensions_invalid")
            return width, height
        if marker == 0xDA:  # Start of scan before a frame header is invalid here.
            break
        pos += segment_len
    raise RTCProtocolError("jpeg_sof_missing")


def _candidate_fields(line: str) -> tuple[str, str] | None:
    if not line.startswith("a=candidate:"):
        return None
    fields = line[len("a=candidate:"):].split()
    if len(fields) < 8 or fields[6].lower() != "typ":
        return None
    return fields[4], fields[7].lower()


def filter_host_sdp(sdp: str, expected_ip: str) -> str:
    """Keep only host candidates for the exact LAN interface/device address."""
    try:
        expected = str(ipaddress.ip_address(expected_ip))
    except ValueError:
        raise RTCProtocolError("sdp_peer_address_invalid") from None
    if not isinstance(sdp, str) or len(sdp.encode("utf-8")) > RTC_SIGNAL_MAX_BYTES:
        raise RTCProtocolError("sdp_size_invalid")
    output = []
    retained = 0
    for line in sdp.replace("\r\n", "\n").split("\n"):
        if line.startswith("a=candidate:"):
            parsed = _candidate_fields(line)
            if parsed is None:
                continue
            address, candidate_type = parsed
            try:
                addr = ipaddress.ip_address(address)
            except ValueError:
                continue
            if candidate_type != "host" or str(addr) != expected:
                continue
            if not addr.is_private and not addr.is_loopback:
                continue
            retained += 1
        output.append(line)
    if not retained:
        raise RTCProtocolError("sdp_lan_host_candidate_missing")
    return "\r\n".join(output)


class JpegDataChannelAssembler:
    """Reassemble at most two bounded, reordered JPEG frames."""

    def __init__(self, *, dimensions: tuple[tuple[int, int], ...] = RTC_DIMENSIONS,
                 max_frame_bytes: int = RTC_MAX_FRAME_BYTES,
                 max_chunk_bytes: int = RTC_MAX_CHUNK_BYTES,
                 max_age_ms: int = RTC_MAX_AGE_MS,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.dimensions = tuple(dimensions)
        self.max_frame_bytes = max_frame_bytes
        self.max_chunk_bytes = max_chunk_bytes
        self.max_age_ms = max_age_ms
        self.clock = clock
        self._assemblies: OrderedDict[int, _FrameAssembly] = OrderedDict()
        self._last_sequence: int | None = None

    def reset(self) -> None:
        self._assemblies.clear()
        self._last_sequence = None

    @property
    def pending_count(self) -> int:
        return len(self._assemblies)

    def _is_newer(self, sequence: int) -> bool:
        if self._last_sequence is None:
            return True
        delta = (sequence - self._last_sequence) & 0xFFFFFFFF
        return 0 < delta < 0x80000000

    def feed(self, packet: bytes, identity: tuple[Any, ...]) -> CameraFrame | None:
        now = self.clock()
        for seq, assembly in tuple(self._assemblies.items()):
            if now - assembly.created_at > RTC_ASSEMBLY_TIMEOUT_SEC:
                self._assemblies.pop(seq, None)
        if not isinstance(packet, bytes) or len(packet) <= RTC_FRAME_HEADER.size or len(packet) > RTC_MAX_PACKET_BYTES:
            raise RTCProtocolError("rtc_packet_size_invalid")
        magic, version, flags, header_len, sequence, total, offset, width, height, age_ms = \
            RTC_FRAME_HEADER.unpack_from(packet)
        chunk = packet[RTC_FRAME_HEADER.size:]
        if magic != RTC_FRAME_MAGIC or version != RTC_FRAME_VERSION or flags != 0 or header_len != RTC_FRAME_HEADER.size:
            raise RTCProtocolError("rtc_header_invalid")
        if total <= 0 or total > self.max_frame_bytes or not chunk or len(chunk) > self.max_chunk_bytes:
            raise RTCProtocolError("rtc_frame_size_invalid")
        if width <= 0 or height <= 0 or (width, height) not in self.dimensions:
            raise RTCProtocolError("rtc_dimensions_invalid")
        if age_ms > self.max_age_ms or offset >= total or offset + len(chunk) > total:
            raise RTCProtocolError("rtc_frame_range_invalid")
        if offset % self.max_chunk_bytes != 0:
            raise RTCProtocolError("rtc_chunk_alignment_invalid")
        expected_len = min(self.max_chunk_bytes, total - offset)
        if len(chunk) != expected_len:
            raise RTCProtocolError("rtc_chunk_length_invalid")
        if self._last_sequence is not None and not self._is_newer(sequence):
            return None
        assembly = self._assemblies.get(sequence)
        if assembly is None:
            if len(self._assemblies) >= RTC_MAX_ASSEMBLIES:
                self._assemblies.popitem(last=False)
            assembly = _FrameAssembly(sequence, total, width, height, age_ms, now)
            self._assemblies[sequence] = assembly
        elif (assembly.total, assembly.width, assembly.height, assembly.age_ms) != (total, width, height, age_ms):
            self._assemblies.pop(sequence, None)
            raise RTCProtocolError("rtc_frame_metadata_changed")
        if offset in assembly.chunks:
            if assembly.chunks[offset] == chunk:
                return None
            self._assemblies.pop(sequence, None)
            raise RTCProtocolError("rtc_duplicate_chunk_conflict")
        assembly.chunks[offset] = chunk
        expected_offsets = range(0, total, self.max_chunk_bytes)
        if not all(position in assembly.chunks for position in expected_offsets):
            return None
        jpeg = b"".join(assembly.chunks[position] for position in expected_offsets)
        self._assemblies.pop(sequence, None)
        effective_age_ms = assembly.age_ms + round((now - assembly.created_at) * 1000)
        if effective_age_ms > self.max_age_ms:
            raise RTCProtocolError("rtc_frame_stale")
        if len(jpeg) != total or not jpeg.startswith(b"\xff\xd8") or not jpeg.endswith(b"\xff\xd9"):
            raise RTCProtocolError("rtc_jpeg_invalid")
        if jpeg_dimensions(jpeg) != (width, height):
            raise RTCProtocolError("rtc_jpeg_dimensions_mismatch")
        self._last_sequence = sequence
        return CameraFrame(jpeg=jpeg, width=width, height=height, sequence=sequence,
                           frame_age_ms=effective_age_ms, fetched_at=now, connection_identity=identity,
                           transport="webrtc_jpeg_datachannel")


def _route_local_ip(remote_ip: str) -> str:
    """Ask the local route table which IPv4 interface reaches the device; sends no packet."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as route:
            route.connect((remote_ip, 9))
            local_ip = route.getsockname()[0]
        ip = ipaddress.ip_address(local_ip)
        if not isinstance(ip, ipaddress.IPv4Address) or not ip.is_private or ip.is_loopback:
            raise ValueError("not a private LAN interface")
        return str(ip)
    except Exception:
        raise RTCProtocolError("lan_interface_unavailable") from None


class RtcCameraReceiver:
    """Owns a serialized asyncio loop for one WebRTC camera peer."""

    def __init__(self, device_link: Any, *, on_frame: Callable[[CameraFrame], Any] | None = None,
                 esp_peer_sctp_compat: bool = False) -> None:
        if not isinstance(esp_peer_sctp_compat, bool):
            raise ValueError("esp_peer_sctp_compat must be a boolean")
        self.device_link = device_link
        self.on_frame = on_frame
        self._esp_peer_sctp_compat = esp_peer_sctp_compat
        self._lock = threading.RLock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._loop_ready = threading.Event()
        self._pc: Any = None
        self._channel: Any = None
        self._session_id: str | None = None
        self._generation: int | None = None
        self._identity: tuple[Any, ...] | None = None
        self._negotiation_id: str | None = None
        self._deadline_handle: asyncio.TimerHandle | None = None
        self._assembler = JpegDataChannelAssembler()
        self._started_at: float | None = None
        self._received = 0
        self._rate_samples: list[float] = []
        self._phase = "stopped"
        self._reason: str | None = None
        self._error_code: str | None = None
        self._peer_state = "closed"
        self._offer_diagnostic: dict[str, Any] | None = None
        self._answer_diagnostic: dict[str, Any] | None = None
        self._candidate_signals_received = 0
        self._handshake_diagnostic: dict[str, Any] = self._empty_handshake_diagnostic()

    @staticmethod
    def _empty_handshake_diagnostic() -> dict[str, Any]:
        return {
            "live": False,
            "sampled_at": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "phase": "stopped",
            "connection_state": None,
            "ice_connection_state": None,
            "ice_gathering_state": None,
            "sctp_state": None,
            "sctp_association_state": None,
            "sctp_local_port": None,
            "sctp_remote_port": None,
            "dtls_state": None,
            "dtls_role": None,
            "ice_role": None,
            "sctp_role": None,
            "sctp_role_policy": "ice_role",
            "channel_id": None,
            "channel_ready_state": None,
            "offer": None,
            "answer": None,
            "candidate_signals_received": 0,
            "failure": None,
        }

    def _sample_handshake_locked(self, *, pc: Any = None, channel: Any = None,
                                 live: bool, phase: str | None = None,
                                 failure: str | None = None) -> dict[str, Any]:
        """Keep a whitelist-only snapshot; never retain an SDP body or transport secrets."""
        sctp = getattr(pc, "sctp", None) if pc is not None else None
        dtls = getattr(sctp, "transport", None) if sctp is not None else None

        def safe_state(owner: Any, attr: str) -> str | None:
            value = getattr(owner, attr, None) if owner is not None else None
            return value if isinstance(value, str) and len(value) <= 32 else None

        dtls_role = getattr(dtls, "_role", None) if dtls is not None else None
        if dtls_role not in ("client", "server"):
            dtls_role = None
        ice = getattr(dtls, "transport", None) if dtls is not None else None
        ice_role = getattr(ice, "role", None) if ice is not None else None
        if ice_role not in ("controlling", "controlled"):
            ice_role = None
        sctp_server = getattr(sctp, "is_server", None) if sctp is not None else None
        sctp_role = "server" if sctp_server is True else "client" if sctp_server is False else None
        association_state = getattr(sctp, "_association_state", None) if sctp is not None else None
        association_name = getattr(association_state, "name", None)
        if association_name not in {
                "CLOSED", "COOKIE_WAIT", "COOKIE_ECHOED", "ESTABLISHED",
                "SHUTDOWN_PENDING", "SHUTDOWN_SENT", "SHUTDOWN_RECEIVED",
                "SHUTDOWN_ACK_SENT"}:
            association_name = None

        def safe_port(value: Any) -> int | None:
            return value if isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= 65535 else None

        local_port = safe_port(getattr(sctp, "port", None) if sctp is not None else None)
        remote_port = safe_port(getattr(sctp, "_remote_port", None) if sctp is not None else None)
        channel_id = getattr(channel, "id", None) if channel is not None else None
        if (not isinstance(channel_id, int) or isinstance(channel_id, bool) or
                not 0 <= channel_id <= 65534):
            channel_id = None
        role_policy = ("dtls_role_esp_peer"
                       if getattr(sctp, "_esp_peer_sctp_role_compat", False) is True
                       else "ice_role")
        self._handshake_diagnostic = {
            "live": bool(live),
            "sampled_at": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "phase": phase or self._phase,
            "connection_state": safe_state(pc, "connectionState"),
            "ice_connection_state": safe_state(pc, "iceConnectionState"),
            "ice_gathering_state": safe_state(pc, "iceGatheringState"),
            "sctp_state": safe_state(sctp, "state"),
            "sctp_association_state": association_name,
            "sctp_local_port": local_port,
            "sctp_remote_port": remote_port,
            "dtls_state": safe_state(dtls, "state"),
            "dtls_role": dtls_role,
            "ice_role": ice_role,
            "sctp_role": sctp_role,
            "sctp_role_policy": role_policy,
            "channel_id": channel_id,
            "channel_ready_state": safe_state(channel, "readyState"),
            "offer": dict(self._offer_diagnostic) if self._offer_diagnostic else None,
            "answer": dict(self._answer_diagnostic) if self._answer_diagnostic else None,
            "candidate_signals_received": self._candidate_signals_received,
            "failure": failure,
        }
        return dict(self._handshake_diagnostic)

    @staticmethod
    def available() -> bool:
        return importlib.util.find_spec("aiortc") is not None

    def _ensure_loop(self) -> bool:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return True
            self._loop_ready.clear()
            self._thread = threading.Thread(target=self._loop_main, name="rtc-camera-loop", daemon=True)
            self._thread.start()
        return self._loop_ready.wait(timeout=2.0)

    def _loop_main(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        with self._lock:
            self._loop = loop
        self._loop_ready.set()
        loop.run_forever()
        pending = asyncio.all_tasks(loop)
        for task in pending:
            task.cancel()
        if pending:
            loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
        loop.close()

    def _submit(self, coroutine: Any) -> Any:
        with self._lock:
            loop = self._loop
        if loop is None or loop.is_closed():
            coroutine.close()
            return None
        return asyncio.run_coroutine_threadsafe(coroutine, loop)

    def start(self) -> tuple[int, dict[str, Any]]:
        snapshot = self.device_link.rtc_camera_snapshot()
        if not snapshot.get("supported"):
            return 409, {"ok": False, "phase": "unsupported", "reason": "unsupported"}
        if not self.available():
            return 503, {"ok": False, "phase": "unsupported", "reason": "rtc_dependency_missing"}
        if not snapshot.get("allowed"):
            return 409, {"ok": False, "phase": "stopped",
                         "reason": snapshot.get("reason") or "disconnected"}
        connection = snapshot.get("connection")
        identity = DeviceCamera._connection_identity(connection) if isinstance(connection, dict) else None
        session = snapshot.get("session_id")
        generation = snapshot.get("connection_generation")
        if identity is None or not isinstance(session, str) or not isinstance(generation, int):
            return 409, {"ok": False, "phase": "stopped", "reason": "disconnected"}
        with self._lock:
            if (self._phase in ("starting", "connecting", "connected") and
                    self._session_id == session and self._generation == generation):
                return 200, self.status()
            prior_pc = self._pc
        if not self._ensure_loop():
            return 503, {"ok": False, "phase": "error", "reason": "rtc_loop_unavailable"}
        with self._lock:
            self._session_id = session
            self._generation = generation
            self._identity = identity
            negotiation_id = uuid.uuid4().hex
            self._negotiation_id = negotiation_id
            self._assembler.reset()
            self._received = 0
            self._rate_samples.clear()
            self._started_at = time.monotonic()
            self._phase = "starting"
            self._reason = None
            self._error_code = None
            self._peer_state = "new"
            self._offer_diagnostic = None
            self._answer_diagnostic = None
            self._candidate_signals_received = 0
            self._sample_handshake_locked(phase="starting", live=False)
        if not self.device_link.send_camera_rtc_signal(
                session, generation, {"type": "lease", "lease_ms": RTC_LEASE_MS},
                negotiation_id=negotiation_id):
            with self._lock:
                self._phase = "error"
                self._reason = "signaling_session_rejected"
                self._error_code = "signaling_session_rejected"
            return 409, {"ok": False, "phase": "error", "reason": "signaling_session_rejected"}
        self._submit(self._create_offer(session, generation, negotiation_id, identity,
                                        connection["ip"], prior_pc))
        return 202, self.status()

    def refresh_lease(self) -> bool:
        with self._lock:
            session, generation = self._session_id, self._generation
            negotiation_id = self._negotiation_id
            active = self._phase in ("starting", "connecting", "connected")
        if not active or not session or generation is None or not negotiation_id:
            return False
        return self.device_link.send_camera_rtc_signal(
            session, generation, {"type": "lease", "lease_ms": RTC_LEASE_MS},
            negotiation_id=negotiation_id)

    def stop(self, *, reason: str = "stopped") -> tuple[int, dict[str, Any]]:
        with self._lock:
            session, generation = self._session_id, self._generation
            negotiation_id, pc = self._negotiation_id, self._pc
            if pc is not None:
                self._sample_handshake_locked(pc=pc, channel=self._channel, live=True,
                                              phase=self._phase)
            self._negotiation_id = None
            self._phase = "stopping" if pc is not None else "stopped"
            self._reason = reason
            deadline, self._deadline_handle = self._deadline_handle, None
        if deadline is not None:
            deadline.cancel()
        if session and generation is not None and negotiation_id:
            self.device_link.send_camera_rtc_signal(
                session, generation, {"type": "close"}, negotiation_id=negotiation_id)
        future = self._submit(self._close_peer(reason, expected_pc=pc,
                                               preserve_diagnostic=pc is not None))
        if future is not None:
            try:
                future.result(timeout=1.0)
            except Exception:
                pass
        with self._lock:
            self._assembler.reset()
            self._phase = "stopped"
            self._peer_state = "closed"
            self._session_id = None
            self._generation = None
            self._identity = None
        return 200, self.status()

    def close(self) -> None:
        self.stop(reason="process_close")
        with self._lock:
            loop, thread = self._loop, self._thread
        if loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(loop.stop)
        if thread is not None and thread.is_alive():
            thread.join(timeout=1.0)
        with self._lock:
            self._thread = None
            self._loop = None

    def on_link_session(self, session_id: str | None, generation: int | None) -> None:
        with self._lock:
            if self._session_id == session_id and self._generation == generation:
                return
            active = self._session_id is not None
        if active:
            self.invalidate("connection_changed")

    def invalidate(self, reason: str) -> None:
        with self._lock:
            pc = self._pc
            deadline, self._deadline_handle = self._deadline_handle, None
            self._phase = "stopped"
            self._reason = reason if reason in {"disconnected", "connection_changed"} else "disconnected"
            self._error_code = None
            self._assembler.reset()
            self._session_id = None
            self._generation = None
            self._identity = None
            self._negotiation_id = None
        if deadline is not None:
            deadline.cancel()
        self._submit(self._close_peer(reason, expected_pc=pc))

    def on_device_signal(self, session: str, generation: int, negotiation_id: str,
                         signal: dict[str, Any]) -> None:
        with self._lock:
            if (session != self._session_id or generation != self._generation or
                    self._phase not in ("starting", "connecting", "connected")):
                return
            if (not isinstance(negotiation_id, str) or
                    negotiation_id != self._negotiation_id):
                return
        if not isinstance(signal, dict) or signal.get("type") not in ("answer", "candidate", "close"):
            return
        try:
            if len(str(signal).encode("utf-8")) > RTC_SIGNAL_MAX_BYTES:
                return
        except Exception:
            return
        self._submit(self._apply_device_signal(session, generation, negotiation_id, signal))

    async def _create_offer(self, session: str, generation: int, negotiation_id: str,
                            identity: tuple[Any, ...], remote_ip: str,
                            prior_pc: Any = None) -> None:
        try:
            from aiortc import RTCConfiguration, RTCPeerConnection
            if prior_pc is not None:
                await self._close_peer("renegotiated", expected_pc=prior_pc)
            local_ip = _route_local_ip(remote_ip)
            pc = RTCPeerConnection(RTCConfiguration(iceServers=[]))
            channel = pc.createDataChannel(RTC_CHANNEL_LABEL, ordered=False,
                                           maxPacketLifeTime=500)
            with self._lock:
                current = (self._session_id == session and self._generation == generation and
                           self._negotiation_id == negotiation_id)
                if current:
                    self._pc, self._channel = pc, channel
                    self._peer_state = pc.connectionState
                    self._sample_handshake_locked(pc=pc, channel=channel, live=True)
            if not current:
                await pc.close()
                return
            if self._esp_peer_sctp_compat:
                _install_esp_peer_sctp_compat(pc)
                with self._lock:
                    if self._is_current_locked(pc, session, generation, negotiation_id):
                        self._sample_handshake_locked(pc=pc, channel=channel, live=True)

            @channel.on("open")
            def _on_open() -> None:
                with self._lock:
                    if self._is_current_locked(pc, session, generation, negotiation_id):
                        self._phase = "connected"
                        self._peer_state = pc.connectionState
                        self._sample_handshake_locked(pc=pc, channel=channel, live=True)
                        deadline, self._deadline_handle = self._deadline_handle, None
                    else:
                        deadline = None
                if deadline is not None:
                    deadline.cancel()

            @channel.on("message")
            def _on_message(message: Any) -> None:
                self._on_channel_message(pc, session, generation, negotiation_id, identity, message)

            @channel.on("close")
            def _on_channel_close() -> None:
                with self._lock:
                    if self._is_current_locked(pc, session, generation, negotiation_id):
                        if self._phase == "connected":
                            self._phase = "connecting"
                        self._sample_handshake_locked(pc=pc, channel=channel, live=True)

            @pc.on("connectionstatechange")
            async def _on_connection_state() -> None:
                with self._lock:
                    if not self._is_current_locked(pc, session, generation, negotiation_id):
                        return
                    self._peer_state = pc.connectionState
                    self._sample_handshake_locked(pc=pc, channel=channel, live=True)
                    if pc.connectionState in ("failed", "closed", "disconnected"):
                        self._phase = "error" if pc.connectionState == "failed" else "stopped"
                        self._error_code = "peer_" + pc.connectionState
                        self._assembler.reset()

            @pc.on("iceconnectionstatechange")
            def _on_ice_connection_state() -> None:
                with self._lock:
                    if self._is_current_locked(pc, session, generation, negotiation_id):
                        self._sample_handshake_locked(pc=pc, channel=channel, live=True)

            @pc.on("icegatheringstatechange")
            def _on_ice_gathering_state() -> None:
                with self._lock:
                    if self._is_current_locked(pc, session, generation, negotiation_id):
                        self._sample_handshake_locked(pc=pc, channel=channel, live=True)

            @pc.sctp.on("statechange")
            def _on_sctp_state() -> None:
                with self._lock:
                    if self._is_current_locked(pc, session, generation, negotiation_id):
                        self._sample_handshake_locked(pc=pc, channel=channel, live=True)

            dtls_transport = pc.sctp.transport

            @dtls_transport.on("statechange")
            def _on_dtls_state() -> None:
                with self._lock:
                    if self._is_current_locked(pc, session, generation, negotiation_id):
                        self._sample_handshake_locked(pc=pc, channel=channel, live=True)

            offer = await pc.createOffer()
            await pc.setLocalDescription(offer)  # waits for host ICE gathering; no STUN/TURN configured
            local_sdp = filter_host_sdp(pc.localDescription.sdp, local_ip)
            if len(local_sdp.encode("utf-8")) > RTC_SIGNAL_MAX_BYTES:
                raise RTCProtocolError("sdp_size_invalid")
            with self._lock:
                current = self._is_current_locked(pc, session, generation, negotiation_id)
                if current:
                    self._phase = "connecting"
                    self._offer_diagnostic = _sdp_diagnostic(local_sdp)
                    self._sample_handshake_locked(pc=pc, channel=channel, live=True)
            if not current:
                await pc.close()
                return
            sent = self.device_link.send_camera_rtc_signal(
                session, generation, {"type": "offer", "sdp": local_sdp,
                                      }, negotiation_id=negotiation_id)
            if not sent:
                raise RTCProtocolError("signaling_session_rejected")
            loop = asyncio.get_running_loop()
            with self._lock:
                if (self._is_current_locked(pc, session, generation, negotiation_id) and
                        self._phase != "connected"):
                    self._deadline_handle = loop.call_later(
                        15.0, lambda: asyncio.create_task(self._expire_negotiation(
                            pc, session, generation, negotiation_id)))
        except RTCProtocolError as exc:
            await self._set_failure(session, generation, negotiation_id, locals().get("pc"), exc.code)
        except Exception:
            await self._set_failure(session, generation, negotiation_id, locals().get("pc"), "rtc_offer_failed")

    async def _apply_device_signal(self, session: str, generation: int, negotiation_id: str,
                                  signal: dict[str, Any]) -> None:
        with self._lock:
            pc = self._pc
            identity = self._identity
            if (pc is None or identity is None or
                    not self._is_current_locked(pc, session, generation, negotiation_id)):
                return
        if pc is None or identity is None:
            return
        snapshot = self.device_link.rtc_camera_snapshot()
        if (snapshot.get("session_id") != session or
                snapshot.get("connection_generation") != generation or
                not snapshot.get("allowed")):
            self.invalidate("connection_changed")
            return
        try:
            kind = signal["type"]
            if kind == "close":
                with self._lock:
                    if not self._is_current_locked(pc, session, generation, negotiation_id):
                        return
                    self._negotiation_id = None
                    self._phase = "stopped"
                    self._reason = "device_closed"
                    self._assembler.reset()
                await self._close_peer("device_closed", expected_pc=pc)
                return
            if kind == "answer":
                sdp = signal.get("sdp")
                if not isinstance(sdp, str):
                    raise RTCProtocolError("sdp_invalid")
                answer_diagnostic = _sdp_diagnostic(sdp)
                filtered = filter_host_sdp(sdp, snapshot["connection"]["ip"])
                from aiortc import RTCSessionDescription
                await pc.setRemoteDescription(RTCSessionDescription(sdp=filtered, type="answer"))
                with self._lock:
                    if self._is_current_locked(pc, session, generation, negotiation_id):
                        self._phase = "connecting"
                        self._answer_diagnostic = answer_diagnostic
                        self._sample_handshake_locked(pc=pc, channel=self._channel, live=True)
                return
            candidate_text = signal.get("candidate")
            if not isinstance(candidate_text, str) or len(candidate_text) > 1024:
                raise RTCProtocolError("candidate_invalid")
            _prefix, _candidate, address, candidate_type = self._parse_candidate(candidate_text)
            if candidate_type != "host" or address != snapshot["connection"]["ip"]:
                raise RTCProtocolError("candidate_not_lan_host")
            mid = signal.get("sdpMid")
            mline_index = signal.get("sdpMLineIndex")
            # This peer uses a single data-channel m-line. Accept older firmware
            # that omitted the fields, while refusing candidates for any other m-line.
            if mid is None:
                mid = "0"
            if mline_index is None:
                mline_index = 0
            if mid != "0" or type(mline_index) is not int or mline_index != 0:
                raise RTCProtocolError("candidate_mline_invalid")
            from aiortc.sdp import candidate_from_sdp
            candidate = candidate_from_sdp(candidate_text.removeprefix("candidate:"))
            candidate.sdpMid = mid
            candidate.sdpMLineIndex = mline_index
            await pc.addIceCandidate(candidate)
            with self._lock:
                if self._is_current_locked(pc, session, generation, negotiation_id):
                    self._candidate_signals_received += 1
                    self._sample_handshake_locked(pc=pc, channel=self._channel, live=True)
        except RTCProtocolError as exc:
            await self._set_failure(session, generation, negotiation_id, pc, exc.code)
        except Exception:
            await self._set_failure(session, generation, negotiation_id, pc, "rtc_answer_failed")

    @staticmethod
    def _parse_candidate(candidate: str) -> tuple[str, str, str, str]:
        line = candidate if candidate.startswith("a=candidate:") else "a=" + candidate
        fields = _candidate_fields(line)
        if fields is None:
            raise RTCProtocolError("candidate_invalid")
        return "candidate", candidate, fields[0], fields[1]

    def _on_channel_message(self, pc: Any, session: str, generation: int, negotiation_id: str,
                            identity: tuple[Any, ...], message: Any) -> None:
        with self._lock:
            if (not self._is_current_locked(pc, session, generation, negotiation_id) or
                    self._identity != identity or self._phase not in ("connecting", "connected")):
                return
        if not isinstance(message, bytes) or len(message) > RTC_MAX_PACKET_BYTES:
            return
        snapshot = self.device_link.rtc_camera_snapshot()
        if (snapshot.get("session_id") != session or
                snapshot.get("connection_generation") != generation or
                not snapshot.get("allowed")):
            self.invalidate("connection_changed")
            return
        try:
            frame = self._assembler.feed(message, identity)
        except RTCProtocolError as exc:
            with self._lock:
                if self._is_current_locked(pc, session, generation, negotiation_id):
                    self._error_code = exc.code
            return
        if frame is None:
            return
        with self._lock:
            if (not self._is_current_locked(pc, session, generation, negotiation_id) or
                    self._identity != identity):
                return
            self._received += 1
            self._rate_samples.append(frame.fetched_at)
            cutoff = frame.fetched_at - 5.0
            self._rate_samples = [stamp for stamp in self._rate_samples if stamp >= cutoff]
        if self.on_frame is not None:
            try:
                self.on_frame(frame)
            except Exception:
                with self._lock:
                    self._error_code = "frame_callback_failed"

    def _is_current_locked(self, pc: Any, session: str, generation: int,
                           negotiation_id: str) -> bool:
        return (self._pc is pc and self._session_id == session and
                self._generation == generation and self._negotiation_id == negotiation_id)

    async def _expire_negotiation(self, pc: Any, session: str, generation: int,
                                  negotiation_id: str) -> None:
        with self._lock:
            if (not self._is_current_locked(pc, session, generation, negotiation_id) or
                    self._phase == "connected"):
                return
        await self._set_failure(session, generation, negotiation_id, pc, "negotiation_timeout")

    async def _set_failure(self, session: str, generation: int, negotiation_id: str,
                           expected_pc: Any, code: str) -> None:
        with self._lock:
            if not self._is_current_locked(expected_pc, session, generation, negotiation_id):
                return
            self._phase = "error"
            self._reason = None
            self._error_code = code
            self._assembler.reset()
            self._sample_handshake_locked(pc=expected_pc, channel=self._channel,
                                          live=expected_pc is not None,
                                          phase="error", failure=code)
            pc, self._pc = self._pc, None
            self._channel = None
            self._negotiation_id = None
            deadline, self._deadline_handle = self._deadline_handle, None
        if deadline is not None:
            deadline.cancel()
        try:
            self.device_link.send_camera_rtc_signal(
                session, generation, {"type": "close"}, negotiation_id=negotiation_id)
        except Exception:
            pass
        if pc is not None:
            try:
                await pc.close()
            except Exception:
                pass
        with self._lock:
            if (self._session_id == session and self._generation == generation and
                    self._negotiation_id is None and self._pc is None):
                self._peer_state = "closed"
                self._handshake_diagnostic["live"] = False

    async def _close_peer(self, reason: str, *, expected_pc: Any = _NO_EXPECTED_PEER,
                          expected_token: str | None = None,
                          preserve_diagnostic: bool = False) -> None:
        with self._lock:
            pc = self._pc
            if expected_pc is not _NO_EXPECTED_PEER and pc is not expected_pc:
                return
            if expected_token is not None and self._negotiation_id != expected_token:
                return
            if pc is not None:
                if not preserve_diagnostic:
                    self._sample_handshake_locked(pc=pc, channel=self._channel,
                                                  live=True, phase=self._phase)
                self._pc = None
                self._channel = None
                self._peer_state = "closed"
                deadline, self._deadline_handle = self._deadline_handle, None
            else:
                deadline = None
        if deadline is not None:
            deadline.cancel()
        if pc is not None:
            try:
                await pc.close()
            except Exception:
                pass
            with self._lock:
                self._handshake_diagnostic["live"] = False

    def status(self) -> dict[str, Any]:
        with self._lock:
            snapshot = self.device_link.rtc_camera_snapshot()
            supported = bool(snapshot.get("supported"))
            available = self.available()
            if self._pc is not None:
                self._sample_handshake_locked(pc=self._pc, channel=self._channel, live=True)
            now = time.monotonic()
            elapsed = max(0.001, now - self._started_at) if self._started_at else 0.0
            self._rate_samples = [stamp for stamp in self._rate_samples if now - stamp <= 5.0]
            rate = 0.0
            if len(self._rate_samples) >= 2:
                span = max(0.001, self._rate_samples[-1] - self._rate_samples[0])
                rate = (len(self._rate_samples) - 1) / span
            return {"supported": supported,
                    "available": available,
                    "transport": "webrtc_jpeg_datachannel" if supported else "http_legacy",
                    "phase": self._phase if supported else "unsupported",
                    "reason": (self._reason if self._reason else
                               ("rtc_dependency_missing" if supported and not available else None))
                    if supported else "firmware_rtc_unsupported",
                    "error_code": self._error_code,
                    "peer_state": self._peer_state,
                    "handshake": dict(self._handshake_diagnostic),
                    "channel_label": RTC_CHANNEL_LABEL if supported else None,
                    "target_fps": RTC_TARGET_FPS,
                    "received_fps": round(rate, 2),
                    "frames_received": self._received,
                    "frame_age_ms": None,
                    "session_bound": bool(self._session_id and self._generation is not None),
                    "assemblies_pending": self._assembler.pending_count,
                    "uptime_sec": round(elapsed, 2)}


class TrialCamera:
    """Explicit HTTP JPEG or RTC DataChannel transport for the isolated trial."""

    def __init__(self, device_link: Any, legacy_camera: Any,
                 rtc_receiver: RtcCameraReceiver | None, *, transport: str = "rtc") -> None:
        if transport not in ("http", "rtc"):
            raise ValueError("transport must be 'http' or 'rtc'")
        if transport == "rtc" and rtc_receiver is None:
            raise ValueError("RTC transport requires an RtcCameraReceiver")
        self.device_link = device_link
        self.legacy_camera = legacy_camera
        self.rtc_receiver = rtc_receiver
        self._configured_transport = transport
        self._lock = threading.RLock()
        self._transport: str | None = None
        self._wake_session_coordinator: Any = None

    def bind_wake_session_coordinator(self, coordinator: Any) -> None:
        self._wake_session_coordinator = coordinator

    def start(self) -> tuple[int, dict[str, Any]]:
        use_rtc = self._configured_transport == "rtc"
        allowed, reason, _connection, _identity = self.legacy_camera._gate()
        if not allowed:
            return 409, {"ok": False, "state": "stopped", "reason": reason or "disconnected"}
        if use_rtc:
            snapshot = self.device_link.rtc_camera_snapshot()
            if not snapshot.get("supported") or not self.rtc_receiver.available():
                return 503, {"ok": False, "phase": "unsupported", "reason": "rtc_unavailable"}
            rtc_phase = self.rtc_receiver.status().get("phase")
            if rtc_phase not in ("starting", "connecting", "connected"):
                rtc_status, rtc_payload = self.rtc_receiver.start()
                if rtc_status >= 400:
                    return rtc_status, rtc_payload
        if not self.legacy_camera.wait_for_rtc_lease(2.0):
            _allowed, wait_reason, _conn, _identity = self.legacy_camera._gate()
            return 409, {"ok": False, "state": "stopped",
                         "reason": wait_reason or "wake_required"}
        status, payload = self.legacy_camera.start(rtc_only=use_rtc)
        if status >= 400:
            if use_rtc:
                self.rtc_receiver.stop(reason="camera_start_failed")
            return status, payload
        with self._lock:
            self._transport = "rtc" if use_rtc else "http_jpeg"
        if use_rtc:
            payload = self.status()
            return 202, payload
        return status, self.status()

    def stop(self, *, manual: bool = True) -> tuple[int, dict[str, Any]]:
        with self._lock:
            self._transport = None
        status, payload = self.legacy_camera.stop()
        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline:
            state = self.legacy_camera.status()
            if state.get("phase") == "stopped" and state.get("active") is not True:
                break
            time.sleep(0.05)
        if self.rtc_receiver is not None:
            self.rtc_receiver.stop(reason="explicit_stop" if manual else "session_end")
        with self._lock:
            self._transport = None
        return status, {**payload, **self.status()}

    def status(self) -> dict[str, Any]:
        camera = self.legacy_camera.status()
        if self.rtc_receiver is None or self._configured_transport == "http":
            snapshot = self.device_link.rtc_camera_snapshot()
            rtc = {"supported": snapshot.get("supported") is True,
                   "phase": None, "reason": None, "error_code": None,
                   "peer_state": None, "handshake": None}
        else:
            rtc = self.rtc_receiver.status()
        with self._lock:
            transport = self._transport
        rtc_selected = transport == "rtc"
        supported = bool(rtc.get("supported"))
        selected = ("webrtc_jpeg_datachannel" if rtc_selected else
                    "http_jpeg" if transport == "http_jpeg" else "inactive")
        rtc_phase = rtc.get("phase")
        if rtc_selected:
            if camera.get("phase") == "paused":
                # Preserve explicit device gates, especially voice ownership.
                pass
            elif rtc_phase == "error":
                camera["phase"] = "error"
                camera["reason"] = "camera_error"
            elif rtc_phase in ("starting", "connecting") and camera.get("frame_ready") is not True:
                camera["phase"] = "starting"
        camera.update({
            "activation_policy": ("wake_session_only"
                                  if getattr(self.legacy_camera, "_require_wake_session", False)
                                  else None),
            "transport": selected,
            "rtc_supported": supported,
            "rtc_phase": rtc_phase,
            "rtc_reason": rtc.get("reason"),
            "rtc_error_code": rtc.get("error_code"),
            "rtc_peer_state": rtc.get("peer_state"),
            "rtc_handshake": rtc.get("handshake"),
            "channel_label": rtc.get("channel_label") if rtc_selected else None,
            "target_fps": RTC_TARGET_FPS if rtc_selected else camera.get("fps",RTC_TARGET_FPS),
            "received_fps": rtc.get("received_fps") if rtc_selected else None,
            "frames_received": rtc.get("frames_received") if rtc_selected else None,
            "vision_sampling": "per_turn_cloud",
        })
        coordinator = self._wake_session_coordinator
        if coordinator is not None:
            try:
                diagnostic = coordinator.status()
                if isinstance(diagnostic, dict):
                    camera["wake_session"] = diagnostic
            except Exception:
                camera["wake_session"] = {"phase": "unavailable",
                                           "last_reason": "coordinator_error"}
        return camera

    def frame_snapshot(self):
        return self.legacy_camera.frame_snapshot()

    def close(self) -> None:
        if self.rtc_receiver is not None:
            self.rtc_receiver.close()
        self.legacy_camera.close()

    def accept_rtc_frame(self, frame: CameraFrame) -> bool:
        return self.legacy_camera.accept_rtc_frame(frame)
