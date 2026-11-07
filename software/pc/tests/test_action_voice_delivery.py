from __future__ import annotations

import queue
import threading
import time
import unittest

from device_link import DeviceLink


class ActionVoiceDeliveryTests(unittest.TestCase):
    def setUp(self):
        self.link = DeviceLink()
        with self.link._lock:
            self.link._epoch = 4
            self.link._diag_connection_generation = 2
            self.link._device.update(
                connected=True,
                session_id="session-test",
                telemetry={"epoch": 4, "last_seq": 0, "control_busy": True, "action_active": False},
            )
            self.link._diag_last_status_at = time.monotonic()

    def action_event(self, turn_id: str, *, voice_handoff_required=False):
        self.link.on_runtime_event({
            "type": "action.ready",
            "turn_id": turn_id,
            "data": {"action": {"duration_ms": 100, "keyframes": [{"t_ms": 0, "joints": {}}]},
                     "voice_handoff_required": voice_handoff_required},
        })

    def drain_one(self):
        try:
            return self.link._out.get_nowait()
        except queue.Empty:
            self.fail("expected one queued action")

    def mark_sent(self, item):
        self.link._sent_commands[item["command_id"]] = {
            "seq": item["seq"], "epoch": item["epoch"], "op": item["op"],
            "payload": item["payload"], "sent_at": time.monotonic(),
        }

    def ack(self, item, *, status="error", error="ESP_ERR_INVALID_STATE", retryable=False):
        self.link._handle_device_message({
            "type": "device.ack", "proto": 1,
            "command_id": item["command_id"], "seq": item["seq"], "epoch": item["epoch"],
            "status": status, "error": error, "retryable": retryable,
        })

    def status(self, *, busy, active=False, last_seq=0, turn_id="", action_status="idle"):
        self.link._handle_device_message({
            "type": "device.status", "proto": 1,
            "epoch": 4, "last_seq": last_seq,
            "control_busy": busy, "action_active": active,
            "action_turn_id": turn_id, "action_status": action_status,
        })

    def test_only_explicit_busy_ack_creates_pending_retry(self):
        self.action_event("turn-a")
        first = self.drain_one()
        self.mark_sent(first)
        self.ack(first, error="ESP_ERR_INVALID_STATE", retryable=False)

        self.assertIsNone(self.link._pending_voice_action)
        self.assertTrue(self.link._sent_actions.__contains__("turn-a"))
        with self.assertRaises(queue.Empty):
            self.link._out.get_nowait()

    def test_busy_action_waits_for_idle_then_uses_fresh_command_identity(self):
        self.action_event("turn-a")
        first = self.drain_one()
        self.mark_sent(first)
        self.ack(first, error="ESP_ERR_NOT_FINISHED", retryable=True)

        pending = self.link._pending_voice_action
        self.assertEqual(pending["turn_id"], "turn-a")
        self.assertFalse(pending["awaiting_ack"])
        with self.assertRaises(queue.Empty):
            self.link._out.get_nowait()

        time.sleep(0.16)
        self.status(busy=False, last_seq=first["seq"])
        retry = self.drain_one()
        self.assertNotEqual(retry["command_id"], first["command_id"])
        self.assertGreater(retry["seq"], first["seq"])
        self.assertTrue(self.link._pending_voice_action["awaiting_ack"])

        # A lost ACK is uncertain: later idle telemetry cannot trigger another send.
        self.status(busy=False, last_seq=first["seq"])
        with self.assertRaises(queue.Empty):
            self.link._out.get_nowait()

    def test_new_action_cannot_overtake_one_pending_busy_action(self):
        self.action_event("turn-a")
        first = self.drain_one()
        self.mark_sent(first)
        self.ack(first, error="ESP_ERR_NOT_FINISHED", retryable=True)

        self.action_event("turn-b")
        self.assertIn("turn-b", self.link._sent_actions)
        self.assertEqual(self.link._pending_voice_action["turn_id"], "turn-a")
        with self.assertRaises(queue.Empty):
            self.link._out.get_nowait()

    def test_handoff_waits_until_matching_action_is_terminal(self):
        self.action_event("turn-a")
        first = self.drain_one()
        self.mark_sent(first)
        self.ack(first, error="ESP_ERR_NOT_FINISHED", retryable=True)
        time.sleep(0.16)
        self.status(busy=False, last_seq=first["seq"])
        retry = self.drain_one()
        self.mark_sent(retry)
        self.ack(retry, status="accepted", error=None)

        result = []
        waiter = threading.Thread(target=lambda: result.append(
            self.link.wait_for_action_handoff(threading.Event(), 2, timeout=2.0)))
        waiter.start()
        time.sleep(0.05)
        self.status(busy=False, active=True, last_seq=retry["seq"],
                    turn_id="turn-a", action_status="running")
        time.sleep(0.05)
        self.assertTrue(waiter.is_alive())
        self.status(busy=False, active=False, last_seq=retry["seq"],
                    turn_id="turn-a", action_status="done")
        waiter.join(timeout=1.0)
        self.assertEqual(result, ["completed"])

    def test_trial_voice_first_accepted_action_is_pending_until_terminal(self):
        self.action_event("turn-a", voice_handoff_required=True)
        first = self.drain_one()
        self.mark_sent(first)
        pending = self.link._pending_voice_action
        self.assertEqual(pending["attempt_seq"], first["seq"])
        self.assertTrue(pending["awaiting_ack"])
        self.assertFalse(pending["accepted"])

        result = []
        waiter = threading.Thread(target=lambda: result.append(
            self.link.wait_for_action_handoff(threading.Event(), 2, timeout=1.0)))
        waiter.start()
        self.ack(first, status="accepted", error=None)
        self.assertTrue(pending["accepted"])
        self.assertFalse(pending["awaiting_ack"])
        self.status(busy=True, active=True, last_seq=first["seq"],
                    turn_id="turn-a", action_status="running")
        time.sleep(0.03)
        self.assertTrue(waiter.is_alive(), "accepted/running is not a terminal handoff")
        self.status(busy=False, active=False, last_seq=first["seq"],
                    turn_id="turn-a", action_status="done")
        waiter.join(timeout=0.5)
        self.assertFalse(waiter.is_alive())
        self.assertEqual(result, ["completed"])
        self.assertIsNone(self.link._pending_voice_action)

    def test_trial_voice_terminal_is_retrievable_if_it_precedes_wait_call(self):
        self.action_event("turn-a", voice_handoff_required=True)
        first = self.drain_one()
        self.mark_sent(first)
        self.ack(first, status="accepted", error=None)
        self.status(busy=False, active=False, last_seq=first["seq"],
                    turn_id="turn-a", action_status="done")
        self.assertIsNone(self.link._pending_voice_action)
        self.assertEqual(self.link.wait_for_action_handoff(
            threading.Event(), 2, timeout=0.0, turn_id="turn-a"), "completed")

    def test_trial_voice_unknown_first_ack_times_out_and_fences_without_retry(self):
        self.action_event("turn-a", voice_handoff_required=True)
        first = self.drain_one()
        self.mark_sent(first)
        result = []
        waiter = threading.Thread(target=lambda: result.append(
            self.link.wait_for_action_handoff(threading.Event(), 2, timeout=0.04)))
        waiter.start()
        # A fresh idle report cannot resend while the first ACK is uncertain.
        self.status(busy=False, last_seq=first["seq"])
        waiter.join(timeout=0.5)
        self.assertEqual(result, ["timeout"])
        self.assertIsNone(self.link._pending_voice_action)
        fence = self.drain_one()
        self.assertEqual(fence["op"], "stop")
        self.assertGreater(fence["epoch"], first["epoch"])
        with self.assertRaises(queue.Empty):
            self.link._out.get_nowait()

    def test_trial_voice_pending_is_cleared_on_cancel_and_epoch_change(self):
        self.action_event("cancel-turn", voice_handoff_required=True)
        self.link.on_runtime_event({"type": "turn.cancelled", "turn_id": "cancel-turn"})
        self.assertIsNone(self.link._pending_voice_action)
        self.assertEqual(self.drain_one()["op"], "stop")

        self.action_event("epoch-turn", voice_handoff_required=True)
        with self.link._lock:
            self.link._advance_epoch_locked()
        self.assertIsNone(self.link._pending_voice_action)
        self.assertEqual(self.link.wait_for_action_handoff(threading.Event(), 2, timeout=0),
                         "no_pending")

    def test_epoch_change_drops_pending_action_and_wakes_waiter(self):
        self.action_event("turn-a")
        first = self.drain_one()
        self.mark_sent(first)
        self.ack(first, error="ESP_ERR_NOT_FINISHED", retryable=True)

        with self.link._lock:
            self.link._advance_epoch_locked()
        self.assertIsNone(self.link._pending_voice_action)
        self.assertEqual(self.link.wait_for_action_handoff(threading.Event(), 2, timeout=0.0), "no_pending")

    def test_cancel_event_clears_not_yet_requeued_action(self):
        self.action_event("turn-a")
        first = self.drain_one()
        self.mark_sent(first)
        self.ack(first, error="ESP_ERR_NOT_FINISHED", retryable=True)

        cancel = threading.Event()
        cancel.set()
        self.assertEqual(self.link.wait_for_action_handoff(cancel, 2), "cancelled")
        self.assertIsNone(self.link._pending_voice_action)
        self.status(busy=False, last_seq=first["seq"])
        with self.assertRaises(queue.Empty):
            self.link._out.get_nowait()

    def test_zero_timeout_cannot_leave_future_retry_armed(self):
        self.action_event("turn-a")
        first = self.drain_one()
        self.mark_sent(first)
        self.ack(first, error="ESP_ERR_NOT_FINISHED", retryable=True)

        self.assertEqual(self.link.wait_for_action_handoff(threading.Event(), 2, timeout=0), "timeout")
        self.assertIsNone(self.link._pending_voice_action)
        self.status(busy=False, last_seq=first["seq"])
        with self.assertRaises(queue.Empty):
            self.link._out.get_nowait()

    def test_zero_timeout_after_retry_send_fences_unknown_ack(self):
        self.action_event("turn-a")
        first = self.drain_one()
        self.mark_sent(first)
        self.ack(first, error="ESP_ERR_NOT_FINISHED", retryable=True)
        time.sleep(0.16)
        self.status(busy=False, last_seq=first["seq"])
        retry = self.drain_one()
        self.mark_sent(retry)

        self.assertEqual(self.link.wait_for_action_handoff(threading.Event(), 2, timeout=0), "timeout")
        self.assertIsNone(self.link._pending_voice_action)
        fence = self.drain_one()
        self.assertEqual(fence["op"], "stop")
        self.assertGreater(fence["epoch"], retry["epoch"])

    def test_active_voice_owner_holds_busy_action_until_full_playback_then_handoff(self):
        self.assertTrue(self.link.begin_action_voice_playback("turn-a", "job-a:2", 2))
        self.action_event("turn-a")
        first = self.drain_one()
        self.mark_sent(first)
        self.ack(first, error="ESP_ERR_NOT_FINISHED", retryable=True)

        pending = self.link._pending_voice_action
        self.assertEqual(pending["phase"], "waiting_voice")
        owner_deadline = self.link._active_action_voice_playbacks["job-a:2"]["deadline"]
        voice_started = owner_deadline - 120.0
        self.assertEqual(pending["deadline"], owner_deadline)
        self.status(busy=False, last_seq=first["seq"])
        self.assertEqual(pending["phase"], "waiting_voice")
        with self.assertRaises(queue.Empty):
            self.link._out.get_nowait()

        self.assertTrue(self.link.end_action_voice_playback("turn-a", "job-a:2", 2, True))
        handoff_deadline = pending["deadline"]
        self.assertEqual(pending["phase"], "handoff")
        self.assertGreater(handoff_deadline, time.monotonic())
        self.assertLessEqual(handoff_deadline, voice_started + 135.0)
        self.status(busy=False, last_seq=first["seq"])
        retry = self.drain_one()
        self.assertNotEqual(retry["command_id"], first["command_id"])
        self.assertTrue(self.link._pending_voice_action["awaiting_ack"])

    def test_pending_busy_ack_can_attach_to_voice_owner_started_before_action(self):
        self.action_event("turn-a")
        first = self.drain_one()
        self.mark_sent(first)
        self.ack(first, error="ESP_ERR_NOT_FINISHED", retryable=True)
        original_deadline = self.link._pending_voice_action["deadline"]

        self.assertTrue(self.link.begin_action_voice_playback("turn-a", "job-a:2", 2))
        pending = self.link._pending_voice_action
        self.assertEqual(pending["phase"], "waiting_voice")
        self.assertGreater(pending["deadline"], original_deadline)
        self.assertTrue(self.link.end_action_voice_playback("turn-a", "job-a:2", 2, True))
        self.assertEqual(pending["phase"], "handoff")

    def test_begin_voice_owner_removes_retry_still_waiting_in_outbox(self):
        self.action_event("turn-a")
        first = self.drain_one()
        self.mark_sent(first)
        self.ack(first, error="ESP_ERR_NOT_FINISHED", retryable=True)
        time.sleep(0.16)
        self.status(busy=False, last_seq=first["seq"])
        queued_retry = self.drain_one()
        self.assertEqual(queued_retry["op"], "action")
        self.link._out.put_nowait(queued_retry)

        self.assertTrue(self.link.begin_action_voice_playback("turn-a", "job-a:2", 2))
        pending = self.link._pending_voice_action
        self.assertEqual(pending["phase"], "waiting_voice")
        self.assertFalse(pending["awaiting_ack"])
        self.assertIsNone(pending["attempt_seq"])
        with self.assertRaises(queue.Empty):
            self.link._out.get_nowait()

    def test_incomplete_voice_playback_drops_pending_and_late_busy_ack(self):
        self.assertTrue(self.link.begin_action_voice_playback("turn-a", "job-a:2", 2))
        self.action_event("turn-a")
        first = self.drain_one()
        self.mark_sent(first)
        self.ack(first, error="ESP_ERR_NOT_FINISHED", retryable=True)

        self.assertTrue(self.link.end_action_voice_playback("turn-a", "job-a:2", 2, False))
        self.assertIsNone(self.link._pending_voice_action)
        self.status(busy=False, last_seq=first["seq"])
        with self.assertRaises(queue.Empty):
            self.link._out.get_nowait()

        # A delayed explicit busy ACK after failed playback must not recreate it.
        self.ack(first, error="ESP_ERR_NOT_FINISHED", retryable=True)
        self.assertIsNone(self.link._pending_voice_action)

    def test_successful_voice_opens_only_its_remaining_handoff_window(self):
        self.assertTrue(self.link.begin_action_voice_playback("turn-a", "job-a:2", 2))
        self.action_event("turn-a")
        first = self.drain_one()
        self.mark_sent(first)
        self.assertTrue(self.link.end_action_voice_playback("turn-a", "job-a:2", 2, True))
        outcome = self.link._action_voice_playback_outcomes["turn-a"]
        self.ack(first, error="ESP_ERR_NOT_FINISHED", retryable=True)

        pending = self.link._pending_voice_action
        self.assertEqual(pending["phase"], "handoff")
        self.assertEqual(pending["deadline"], outcome["handoff_deadline"])
        self.assertFalse(self.link.begin_action_voice_playback("turn-a", "job-a:3", 2))

    def test_voice_playback_hard_cap_and_epoch_cleanup(self):
        self.assertTrue(self.link.begin_action_voice_playback("turn-a", "job-a:2", 2))
        self.link._active_action_voice_playbacks["job-a:2"]["deadline"] = time.monotonic() - 1
        self.assertTrue(self.link.end_action_voice_playback("turn-a", "job-a:2", 2, True))

        self.assertTrue(self.link.begin_action_voice_playback("turn-b", "job-b:2", 2))
        with self.link._lock:
            self.link._advance_epoch_locked()
        self.assertFalse(self.link.end_action_voice_playback("turn-b", "job-b:2", 2, True))
        self.assertFalse(self.link._active_action_voice_playbacks)

    def test_busy_ack_after_voice_hard_cap_does_not_fall_back_to_legacy_retry(self):
        self.assertTrue(self.link.begin_action_voice_playback("turn-a", "job-a:2", 2))
        self.link._active_action_voice_playbacks["job-a:2"]["deadline"] = time.monotonic() - 1
        self.action_event("turn-a")
        first = self.drain_one()
        self.mark_sent(first)
        self.ack(first, error="ESP_ERR_NOT_FINISHED", retryable=True)

        self.assertIsNone(self.link._pending_voice_action)
        self.status(busy=False, last_seq=first["seq"])
        with self.assertRaises(queue.Empty):
            self.link._out.get_nowait()

    def test_late_busy_ack_after_successful_handoff_deadline_cannot_start_legacy_window(self):
        self.assertTrue(self.link.begin_action_voice_playback("turn-a", "job-a:2", 2))
        self.action_event("turn-a")
        first = self.drain_one()
        self.mark_sent(first)
        self.assertTrue(self.link.end_action_voice_playback("turn-a", "job-a:2", 2, True))
        self.link._action_voice_playback_outcomes["turn-a"]["handoff_deadline"] = time.monotonic() - 1

        self.ack(first, error="ESP_ERR_NOT_FINISHED", retryable=True)

        self.assertIsNone(self.link._pending_voice_action)
        self.status(busy=False, last_seq=first["seq"])
        with self.assertRaises(queue.Empty):
            self.link._out.get_nowait()

    def test_pruning_expired_owner_keeps_failed_outcome_for_late_ack(self):
        self.assertTrue(self.link.begin_action_voice_playback("turn-a", "job-a:2", 2))
        self.link._active_action_voice_playbacks["job-a:2"]["deadline"] = time.monotonic() - 1
        self.assertTrue(self.link.begin_action_voice_playback("turn-b", "job-b:2", 2))
        self.assertFalse(self.link._active_action_voice_playbacks.get("job-a:2"))
        self.assertFalse(self.link._action_voice_playback_outcomes["turn-a"]["playback_complete"])

        self.action_event("turn-a")
        first = self.drain_one()
        self.mark_sent(first)
        self.ack(first, error="ESP_ERR_NOT_FINISHED", retryable=True)

        self.assertIsNone(self.link._pending_voice_action)
        self.status(busy=False, last_seq=first["seq"])
        with self.assertRaises(queue.Empty):
            self.link._out.get_nowait()

    def test_generation_change_finishes_pending_without_cross_session_stop(self):
        self.action_event("turn-a")
        first = self.drain_one()
        self.mark_sent(first)
        self.ack(first, error="ESP_ERR_NOT_FINISHED", retryable=True)

        with self.link._lock:
            self.link._diag_connection_generation += 1
            self.link._device.update(connected=False, session_id="new-session")
        self.assertEqual(self.link.wait_for_action_handoff(threading.Event(), 2), "disconnected")
        self.assertIsNone(self.link._pending_voice_action)
        with self.assertRaises(queue.Empty):
            self.link._out.get_nowait()

    def test_cancelling_unknown_sent_retry_queues_epoch_stop_fence(self):
        self.action_event("turn-a")
        first = self.drain_one()
        self.mark_sent(first)
        self.ack(first, error="ESP_ERR_NOT_FINISHED", retryable=True)
        time.sleep(0.16)
        self.status(busy=False, last_seq=first["seq"])
        retry = self.drain_one()
        self.mark_sent(retry)

        cancel = threading.Event()
        cancel.set()
        self.assertEqual(self.link.wait_for_action_handoff(cancel, 2), "cancelled")
        self.assertIsNone(self.link._pending_voice_action)
        queued = self.drain_one()
        self.assertEqual(queued["op"], "stop")
        self.assertGreater(queued["epoch"], retry["epoch"])


if __name__ == "__main__":
    unittest.main()
