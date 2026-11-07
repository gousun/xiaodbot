import json
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from test_r34_chat_context_exit import Cloud, chunk, pipeline
from llm_request_journal import LLMRequestJournal


class FormatRecoveryTests(unittest.TestCase):
    def setup_pipeline(self, responses):
        cloud = Cloud()
        cloud.chat.completions.create = Mock(side_effect=[iter(events) for events in responses])
        p = pipeline(cloud)
        p.config['llm'] = {'model': 'synthetic'}
        return p, cloud.chat.completions.create

    def test_plain_text_retries_once_and_publishes_only_valid_reply(self):
        p, create = self.setup_pipeline([[chunk('unstructured', finish='stop')],
            [chunk('{"reply":"合成恢复成功","end_session":false}', finish='stop')]])
        emit = Mock()
        with tempfile.TemporaryDirectory() as folder:
            audit = LLMRequestJournal(Path(folder) / 'requests.json')
            p.runtime = SimpleNamespace(record_llm_request=audit.record, finish_llm_request=audit.finish)
            self.assertEqual(p._cloud_reply('合成输入', None, threading.Event(), emit), '合成恢复成功')
            rows = audit.records()
            self.assertEqual([r['result']['status'] for r in rows], ['reply', 'unavailable'])
            self.assertEqual(rows[1]['result']['error_code'], 'reply_control_invalid')
        self.assertEqual(create.call_count, 2)
        self.assertEqual(p._last_cloud_metrics['cloud_format_attempts'], 2)
        self.assertIsNone(p._last_cloud_metrics['cloud_error_code'])
        self.assertFalse(p._last_cloud_metrics['conversation_end']['requested'])
        emit.assert_called_once_with('reply.delta', {'text':'合成恢复成功'})
        self.assertNotIn('必须调用end_conversation工具', create.call_args_list[0].kwargs['messages'][0]['content'])
        self.assertEqual(create.call_args_list[1].kwargs['temperature'], 0.0)
        repair = create.call_args_list[1].kwargs['messages']
        data = json.loads(repair[1]['content'][0]['text'])
        self.assertEqual(data['user_input'], '合成输入')
        self.assertEqual(data['draft_reply'], 'unstructured')
        self.assertIn('history', data)
        self.assertIn('background', data)

    def test_repeated_invalid_output_is_bounded_and_never_published(self):
        p, create = self.setup_pipeline([[chunk('bad', finish='stop')]] * 2)
        emit = Mock()
        with self.assertRaisesRegex(RuntimeError, 'reply_control_invalid'):
            p._cloud_reply('合成输入', None, threading.Event(), emit)
        self.assertEqual(create.call_count, 2)
        emit.assert_not_called()
        self.assertFalse(p._last_cloud_metrics['conversation_end']['requested'])
        self.assertEqual(p._last_cloud_metrics['cloud_error_code'], 'reply_control_invalid')

    def test_truncated_exit_is_never_published_or_retried(self):
        p, create = self.setup_pipeline([[chunk('{"reply":"再见","end_session":true}', finish='length')]])
        emit = Mock()
        with self.assertRaisesRegex(RuntimeError, 'reply_control_incomplete'):
            p._cloud_reply('合成输入', None, threading.Event(), emit)
        self.assertEqual(create.call_count, 1)
        emit.assert_not_called()
        self.assertFalse(p._last_cloud_metrics['conversation_end']['requested'])

    def test_cancel_during_invalid_stream_prevents_retry(self):
        cancel = threading.Event()
        p, create = self.setup_pipeline([[chunk('bad')]])
        def events():
            cancel.set()
            yield chunk('bad')
        create.side_effect = None
        create.return_value = events()
        with self.assertRaises(InterruptedError):
            p._cloud_reply('合成输入', None, cancel, Mock())
        self.assertEqual(create.call_count, 1)

    def test_first_valid_reply_needs_no_retry(self):
        p, create = self.setup_pipeline([[chunk('{"reply":"合成回复","end_session":false}', finish='stop')]])
        self.assertEqual(p._cloud_reply('合成输入', None, threading.Event(), Mock()), '合成回复')
        self.assertEqual(create.call_count, 1)

    def test_invalid_boolean_cannot_request_exit(self):
        p, create = self.setup_pipeline([[chunk('{"reply":"再见","end_session":"true"}', finish='stop')]] * 2)
        emit = Mock()
        with self.assertRaises(RuntimeError):
            p._cloud_reply('合成输入', None, threading.Event(), emit)
        emit.assert_not_called()
        self.assertFalse(p._last_cloud_metrics['conversation_end']['requested'])
