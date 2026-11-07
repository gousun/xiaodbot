"""Stage-1 integration tests: DeviceLink flag parsing and 50-pair history."""
from __future__ import annotations

import unittest

import device_link as dl
import trial_pipeline as tp
from device_link import DeviceLink
from trial_pipeline import TrialPipeline


class Recorder:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def on_device_request(self, request_id, action, *, session_id=None,
                          connection_generation=None, local_cancel_requested=None):
        self.calls.append({"request_id": request_id, "action": action,
                           "local_cancel_requested": local_cancel_requested,
                           "generation": connection_generation})


class LegacyRecorder:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def on_device_request(self, request_id, action, *, session_id=None,
                          connection_generation=None):
        self.calls.append({"request_id": request_id, "action": action})


class FlagParsingTests(unittest.TestCase):
    def test_only_real_booleans_are_accepted(self) -> None:
        self.assertIs(dl._coerce_bool_flag(True), True)
        self.assertIs(dl._coerce_bool_flag(False), False)
        for value in ("true", 1, 0, [], {}, None, "1"):
            self.assertIsNone(dl._coerce_bool_flag(value), msg=repr(value))

    def test_keyword_detection(self) -> None:
        self.assertTrue(dl._accepts_keyword(Recorder().on_device_request,
                                            "local_cancel_requested"))
        self.assertFalse(dl._accepts_keyword(LegacyRecorder().on_device_request,
                                             "local_cancel_requested"))


class VoiceRequestRoutingTests(unittest.TestCase):
    def _link(self, controller) -> DeviceLink:
        link = DeviceLink(None, port=8765)
        link.bind_voice_controller(controller)
        with link._lock:  # noqa: SLF001 - test harness setup
            link._device.update(connected=True, session_id="sess-1",  # noqa: SLF001
                                capabilities=["voice", "wake_word"],
                                telemetry={"ip": "127.0.0.1"})
            link._diag_connection_generation = 7  # noqa: SLF001
        return link

    def _send(self, link, **fields) -> None:
        message = {"proto": 1, "type": "voice.request", "action": "wake"}
        message.update(fields)
        link._handle_device_message(message, session="sess-1",  # noqa: SLF001
                                    connection_generation=7)

    def test_true_flag_is_forwarded(self) -> None:
        recorder = Recorder()
        link = self._link(recorder)
        self._send(link, request_id="r1", local_cancel_requested=True)
        self.assertEqual(recorder.calls[0]["local_cancel_requested"], True)

    def test_string_flag_is_forwarded_as_absent(self) -> None:
        recorder = Recorder()
        link = self._link(recorder)
        self._send(link, request_id="r2", local_cancel_requested="true")
        self.assertIsNone(recorder.calls[0]["local_cancel_requested"])

    def test_duplicate_request_id_is_dropped(self) -> None:
        recorder = Recorder()
        link = self._link(recorder)
        self._send(link, request_id="r3", local_cancel_requested=True)
        self._send(link, request_id="r3", local_cancel_requested=True)
        self.assertEqual(len(recorder.calls), 1)

    def test_legacy_controller_is_called_without_the_keyword(self) -> None:
        recorder = LegacyRecorder()
        link = self._link(recorder)
        self._send(link, request_id="r4", local_cancel_requested=True)
        self.assertEqual(len(recorder.calls), 1)
        self.assertEqual(recorder.calls[0]["action"], "wake")


class HistoryWindowTests(unittest.TestCase):
    def _pipeline(self) -> TrialPipeline:
        return TrialPipeline({}, action_base_url="http://127.0.0.1:1/v1")

    def test_fifty_pairs_are_kept(self) -> None:
        pipeline = self._pipeline()
        for index in range(51):
            pipeline._remember_turn("u%d" % index, "a%d" % index)  # noqa: SLF001
        history = list(pipeline._history)  # noqa: SLF001
        self.assertEqual(tp.MAX_HISTORY_TURNS, 50)
        self.assertEqual(len(history), 100)
        self.assertEqual(history[0]["role"], "user")
        self.assertEqual(history[0]["content"], "u1")
        self.assertEqual(history[-1]["role"], "assistant")
        roles = [row["role"] for row in history]
        self.assertEqual(roles, ["user", "assistant"] * 50)

    def test_stop_result_clears_history(self) -> None:
        pipeline = self._pipeline()
        pipeline._remember_turn("u", "a")  # noqa: SLF001
        pipeline.process_stop_result("停")
        self.assertEqual(len(pipeline._history), 0)  # noqa: SLF001


if __name__ == "__main__":
    unittest.main()
