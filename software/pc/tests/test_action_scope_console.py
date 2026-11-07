import json
import threading
import time
import unittest

import action_policy
from action_diagnostics import numeric_action, record_detail, sanitize_detail
from app_runtime import AppRuntime
from device_link import DeviceLink
from trial_pipeline import TrialPipeline


def nod_compact():
    return {'duration_ms': 1000, 'joints': {'head_lift': [[0, 90], [300, 70], [700, 105], [1000, 90]]}, 'tracks': {}}


class ActionScopeConsoleTests(unittest.TestCase):
    def test_nod_and_track_actions_never_add_unrequested_arm_channels(self):
        for expressive in (False, True):
            for phrase, compact, expected in (
                ('请点头。', nod_compact(), {'head_lift'}),
                ('原地转一圈。', {'duration_ms': 1000, 'joints': {},
                    'tracks': {'turn': [[0, 0], [300, .5], [700, .5], [1000, 0]]}}, set())):
                with self.subTest(expressive=expressive, phrase=phrase):
                    candidate = TrialPipeline._expand_compact_action(compact)
                    self.assertEqual(TrialPipeline._action_errors(candidate), [])
                    action, reason = action_policy.authorize_action(phrase, candidate,
                        expressive_actions_enabled=expressive)
                    self.assertIsNotNone(action, reason)
                    self.assertTrue(all(set(frame['joints']) == expected for frame in action['keyframes']))

    def test_real_runtime_keeps_model_validation_send_and_matching_device_receipt(self):
        pipeline = TrialPipeline({'pipeline': {'expressive_actions_enabled': False}},
                                 action_base_url='http://127.0.0.1:8081/v1')
        pipeline._local_action = lambda *_: TrialPipeline._expand_compact_action(nod_compact())
        pipeline._cloud_reply = lambda *_args, **_kwargs: '收到。'
        runtime = AppRuntime(pipeline)
        diagnostic_errors = []
        original_emit = runtime.emit
        def checked_emit(*args, **kwargs):
            try:
                return original_emit(*args, **kwargs)
            except Exception as exc:
                diagnostic_errors.append((type(exc).__name__, str(exc)))
                raise
        runtime.emit = checked_emit
        link = DeviceLink(runtime=runtime)
        with link._lock:
            link._epoch = 4
            link._diag_connection_generation = 2
            link._device.update(connected=True, session_id='s')
        runtime.add_event_listener(link.on_runtime_event)
        try:
            turn_id = runtime.submit('请点头。')
            self.assertIsNotNone(runtime.wait_turn(turn_id, timeout=3))
            row = runtime.turn_snapshot(turn_id)
            details = row['action_details']
            self.assertEqual(details['candidate']['compact'], nod_compact())
            self.assertEqual(details['validation']['status'], 'ready')
            self.assertEqual(details['dispatch']['stage'], 'queued')
            self.assertNotIn('device', details)
            stop = threading.Event()
            sent = []
            class Socket:
                def send(self, data):
                    sent.append(json.loads(data))
                    stop.set()
            link._send_session_commands(Socket(), 's', 2, link._out, stop)
            command = sent[0]
            self.assertEqual(diagnostic_errors, [])
            self.assertTrue(all(set(frame['joints']) == {'head_lift'} for frame in command['payload']['action']['keyframes']))
            self.assertEqual(runtime.turn_snapshot(turn_id)['action_details']['dispatch']['stage'], 'sent',
                [(e['type'], e.get('turn_id'), e.get('data', {}).get('stage')) for e in runtime._events])
            self.assertNotIn('device', runtime.turn_snapshot(turn_id)['action_details'])
            link._handle_device_message({'proto': 1, 'type': 'device.ack', 'command_id': command['command_id'],
                'seq': command['seq'], 'epoch': 4, 'status': 'done', 'error': None})
            self.assertEqual(runtime.turn_snapshot(turn_id)['action_details']['device']['status'], 'done')
            self.assertNotIn('device', details, 'published snapshots must not mutate under a later ACK')
            json.dumps(runtime.turn_snapshot(turn_id)['action_details'])
        finally:
            runtime.close()

    def test_diagnostics_drop_raw_body_prompts_and_unknown_fields(self):
        payload = {'prompt': 'synthetic-private-text', 'body': 'synthetic-token',
                   'status': 'error', 'error': 'synthetic-token', 'seq': 1,
                   'action': {'duration_ms': 1000, 'keyframes': [
                       {'t': 0, 'joints': {'waist': 90}, 'tracks': {}}]}}
        safe = sanitize_detail('action.device', payload)
        serialized = json.dumps(safe)
        self.assertNotIn('synthetic', serialized)
        self.assertEqual(safe['error'], 'other')
        self.assertIsNone(safe['action'])

    def test_cancelled_turn_suppresses_late_model_and_send_diagnostics(self):
        pipeline = TrialPipeline({}, action_base_url='http://127.0.0.1:8081/v1')
        runtime = AppRuntime(pipeline)
        try:
            with runtime._lock:
                runtime._turns['cancelled'] = {'turn_id': 'cancelled', 'status': 'cancelled'}
            for kind in ('action.candidate', 'action.validation', 'action.dispatch'):
                result = runtime.emit(kind, 'cancelled', {'status': 'ready'})
                self.assertTrue(result['suppressed'])
            self.assertNotIn('action_details', runtime.turn_snapshot('cancelled'))
        finally:
            runtime.close()

    def test_late_queue_notice_does_not_replace_sent_stage_and_timeline_is_bounded(self):
        row = {}
        record_detail(row, 'action.dispatch', {'stage': 'sent', 'seq': 1}, 1)
        record_detail(row, 'action.dispatch', {'stage': 'queued', 'seq': 1}, 2)
        self.assertEqual(row['action_details']['dispatch']['stage'], 'sent')
        for sequence in range(40):
            record_detail(row, 'action.device', {'status': 'running', 'seq': sequence}, sequence + 3)
        self.assertEqual(len(row['action_details']['timeline']), 24)


if __name__ == '__main__':
    unittest.main()
