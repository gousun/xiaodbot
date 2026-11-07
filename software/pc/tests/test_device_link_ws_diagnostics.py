"""Privacy and bounds tests for the device WebSocket diagnostics."""

from __future__ import annotations

import json
import queue
import sys
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from device_link import DeviceLink, _U32_MAX, _ws_exception_diagnostics


class _Close:
    def __init__(self, code: object, reason: str) -> None:
        self.code = code
        self.reason = reason


class ConnectionClosedError(Exception):
    def __init__(self) -> None:
        self.rcvd = _Close(1006, "private raw close reason token=SECRET_TOKEN")
        self.sent = _Close(1011, "keepalive ping timeout")

    def __str__(self) -> str:
        return "private exception text SECRET_EXCEPTION"


class _FailingWebSocket:
    def __init__(self) -> None:
        self._first = True

    def recv(self, timeout: float | None = None) -> str:
        if self._first:
            self._first = False
            return json.dumps({"type": "hello", "proto": 1, "device_id": "test"})
        raise ConnectionClosedError()

    def send(self, payload: str) -> None:
        pass

    def close(self, timeout: float | None = None) -> None:
        pass


class _SendFailingWebSocket:
    def send(self, payload: str) -> None:
        raise ConnectionClosedError()

    def close(self, timeout: float | None = None) -> None:
        pass


class DeviceLinkWebSocketDiagnosticsTests(unittest.TestCase):
    def test_close_diagnostics_are_bounded_and_do_not_leak_remote_text(self) -> None:
        link = DeviceLink()
        link._handler(_FailingWebSocket())
        status = link.status()
        diagnostics = status["diagnostics"]
        self.assertEqual(diagnostics["ws_error_count"], 1)
        self.assertEqual(diagnostics["ws_disconnect_count"], 1)
        self.assertEqual(diagnostics["last_ws_error_kind"], "connection_closed")
        self.assertEqual(diagnostics["last_ws_close_reason"], "keepalive_timeout")
        self.assertEqual(diagnostics["last_ws_received_close_code"], 1006)
        self.assertEqual(diagnostics["last_ws_sent_close_code"], 1011)
        self.assertEqual(status["device"]["last_error"], "WebSocket client error: connection_closed")
        serialized = json.dumps(status)
        for secret in ("private raw close reason", "SECRET_TOKEN", "SECRET_EXCEPTION",
                       "keepalive ping timeout"):
            self.assertNotIn(secret, serialized)

    def test_bad_numeric_close_codes_are_rejected(self) -> None:
        class BadCodes(ConnectionClosedError):
            def __init__(self) -> None:
                self.rcvd = _Close(True, "x")
                self.sent = _Close(65536, "y")

        diagnostics = _ws_exception_diagnostics(BadCodes())
        self.assertNotIn("received_close_code", diagnostics)
        self.assertNotIn("sent_close_code", diagnostics)

    def test_sender_error_event_keeps_only_safe_codes_and_reason_enum(self) -> None:
        link = DeviceLink()
        link._device.update(connected=True, session_id="session")
        link._diag_connection_generation = 1
        outbox: queue.Queue = queue.Queue()
        outbox.put({"type": "device.command", "proto": 1, "session_id": "session",
                    "seq": 1, "epoch": 0, "op": "stop", "payload": {},
                    "_enqueued_mono": time.monotonic()})
        stop_event = threading.Event()
        link._send_session_commands(_SendFailingWebSocket(), "session", 1, outbox, stop_event)

        status = link.status()
        self.assertEqual(status["diagnostics"]["ws_error_count"], 1)
        event = next(row for row in status["diagnostics"]["events"]
                     if row["event"] == "ws_send_error")
        self.assertEqual(event["error_class"], "connection_closed")
        self.assertEqual(event["close_reason"], "keepalive_timeout")
        self.assertEqual(event["received_close_code"], 1006)
        self.assertEqual(event["sent_close_code"], 1011)
        serialized = json.dumps(status)
        for secret in ("private raw close reason", "SECRET_TOKEN", "SECRET_EXCEPTION",
                       "keepalive ping timeout"):
            self.assertNotIn(secret, serialized)

    def test_transport_array_requires_exact_uint32_values(self) -> None:
        link = DeviceLink()
        valid = [0, 65535, 1, 2, 3, 4, 5, 1006, 6, _U32_MAX, 123456]
        link._handle_device_message({"type": "device.status", "proto": 1,
                                     "net_diagnostics": {"transport": valid}})
        got = link.status()["device"].get("telemetry", {}).get("net_diagnostics", {}).get("transport")
        self.assertIsNotNone(got)
        self.assertEqual(got["ws_send_short_count"], _U32_MAX)
        self.assertEqual(got["max_send_text_us"], 123456)

        invalid_fields = ((0, True), (1, 65536), (5, 5), (7, 65536),
                          (8, -1), (10, _U32_MAX + 1), (10, 1.0))
        for index, invalid in invalid_fields:
            candidate = list(valid)
            candidate[index] = invalid
            link._handle_device_message({"type": "device.status", "proto": 1,
                                         "net_diagnostics": {"transport": candidate}})
        telemetry = link.status()["device"].get("telemetry") or {}
        self.assertNotIn("transport", (telemetry.get("net_diagnostics") or {}))


if __name__ == "__main__":
    unittest.main()
