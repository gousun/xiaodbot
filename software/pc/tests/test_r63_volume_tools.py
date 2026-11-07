import json
from pathlib import Path
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock
from conversation_agent import ConversationAgent, _finish_error
from trial_pipeline import TrialPipeline
from volume_tools import VolumeTools


class Voice:
    def __init__(self):
        self.percent = 50
        self.saved = 50
        self.online = True
        self.fail = False
        self.calls = []
        self.link = SimpleNamespace(status=lambda: {'device': {'connected': self.online}})

    def status(self):
        return {'voice': {'volume_percent': self.percent, 'volume_target_percent': self.saved,
                          'volume_synced': self.online}}

    def set_volume(self, percent):
        self.calls.append(percent)
        if self.fail: return 502, {'ok': False, 'error': 'no device confirmation'}
        self.percent = percent
        return 200, {'ok': True, 'volume': percent}

    def remember_saved_volume(self, percent):
        self.saved = percent


def call(name, **args):
    return {'tool_calls': [{'id': name, 'type': 'function',
                           'function': {'name': name, 'arguments': json.dumps(args)}}]}


class VolumeToolTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'config.json'
        self.path.write_text(json.dumps({'speech': {'volume_percent': 50}, 'other': {'keep': True}}))
        self.voice = Voice()
        self.tools = VolumeTools(self.voice, self.path)

    def test_read_requires_live_confirmation(self):
        self.assertEqual(self.tools.read()['percent'], 50)
        self.voice.online = False
        self.assertFalse(self.tools.read()['ok'])
        self.assertIsNone(self.tools.read()['percent'])

    def test_set_reuses_device_confirmation_and_preserves_other_config(self):
        result = self.tools.set(30)
        self.assertTrue(result['volume_applied'])
        self.assertTrue(result['persisted'])
        config = json.loads(self.path.read_text())
        self.assertEqual(config['speech']['volume_percent'], 30)
        self.assertEqual(config['other'], {'keep': True})
        self.assertEqual(self.voice.saved, 30)

    def test_unconfirmed_volume_never_updates_saved_setting(self):
        self.voice.fail = True
        before = self.path.read_bytes()
        self.assertFalse(self.tools.set(20)['volume_applied'])
        self.assertEqual(self.path.read_bytes(), before)

    def test_save_failure_reports_applied_but_not_persisted(self):
        self.path.write_text('invalid json')
        result = self.tools.set(25)
        self.assertTrue(result['volume_applied'])
        self.assertFalse(result['persisted'])
        self.assertEqual(result['error'], 'volume_save_failed')

    def test_invalid_bounds_and_boolean_never_reach_device(self):
        for percent in (-1, 101, True, 50.5):
            self.assertFalse(self.tools.set(percent)['ok'])
        self.assertEqual(self.voice.calls, [])

    def test_zero_and_hundred_are_valid(self):
        self.assertTrue(self.tools.set(0)['ok'])
        self.assertTrue(self.tools.set(100)['ok'])

    def run_agent(self, text, responses):
        iterator = iter(responses)
        agent = ConversationAgent(volume=self.tools, complete=lambda *a, **k: next(iterator))
        pipeline = TrialPipeline({}, action_base_url='http://127.0.0.1:1/v1')
        reply = agent.reply(pipeline, text, None, threading.Event(), lambda *a: None)
        return reply, pipeline._last_cloud_metrics

    def test_relative_read_then_change_and_retry_does_not_apply_twice(self):
        reply, metrics = self.run_agent('音量小一点。', [call('get_volume'), call('set_volume', percent=40),
            call('set_volume', percent=40), call('finish', reply='音量已调小到40%。', end_session=False)])
        self.assertEqual(self.voice.calls, [40])
        self.assertEqual(self.voice.saved, 40)
        self.assertIn('40%', reply)
        self.assertFalse(metrics['agent_tools']['partial'])

    def test_quoted_request_cannot_change_volume(self):
        self.run_agent('把“音量设为30%”翻译成英文。', [call('set_volume', percent=30),
            call('finish', reply='Set the volume to thirty percent.', end_session=False)])
        self.assertEqual(self.voice.calls, [])

    def test_volume_receipt_does_not_authorize_memory_or_reminder_claims(self):
        receipts = [{'volume_applied': True, 'percent': 30, 'persisted': True}]
        self.assertEqual(_finish_error('已记住你的偏好。', False, '音量设为30%', receipts, None), 'memory_success_receipt_required')
        self.assertEqual(_finish_error('已设置提醒。', False, '音量设为30%', receipts, None), 'reminder_success_receipt_required')
        self.assertIsNone(_finish_error('已设置音量为30%。', False, '音量设为30%', receipts, None))


if __name__ == '__main__':
    unittest.main()
