import json
from pathlib import Path
import tempfile
import unittest
from conversation_journal import ConversationJournal


class TimingJournalTests(unittest.TestCase):
    def test_reopen_preserves_phase_and_tool_times_without_extra_payload(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'journal.json'
            ConversationJournal(path).record({
                'turn_id': 'synthetic', 'status': 'done', 'text': '测试',
                'metrics': {'queue_ms': 4.25},
                'result': {'reply_text': '收到', 'latency_ms': 1234.5, 'metrics': {
                    'local_action_ms': 800.2,
                    'conversation_timing': {'total_ms': 900.5, 'llm_ms': 800.0,
                        'tool_ms': 12.5, 'other_ms': 88.0, 'private_prompt': 'must-not-leak',
                        'llm_steps': [{'step': 1, 'elapsed_ms': 800.0, 'ok': True, 'body': 'must-not-leak'}]},
                    'agent_tools': {'calls': 1, 'steps': 1, 'events': [
                        {'name': 'search_memory', 'status': 'ok', 'elapsed_ms': 12.5,
                         'step': 1, 'arguments': 'must-not-leak'}]}}}})
            metrics = ConversationJournal(path).records()[0]['metrics']
            self.assertEqual(metrics['queue_ms'], 4.25)
            self.assertEqual(metrics['pipeline_foreground_ms'], 1234.5)
            self.assertEqual(metrics['local_action_ms'], 800.2)
            self.assertEqual(metrics['conversation_timing']['llm_steps'][0]['elapsed_ms'], 800)
            self.assertEqual(metrics['agent_tools']['events'][0]['elapsed_ms'], 12.5)
            self.assertNotIn('must-not-leak', path.read_text(encoding='utf-8'))

    def test_invalid_duration_values_cannot_break_persistence(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'journal.json'
            ConversationJournal(path).record({'turn_id': 'invalid-durations', 'metrics': {
                'queue_ms': True, 'local_action_ms': float('nan'),
                'conversation_timing': {'total_ms': -1, 'llm_ms': float('inf'),
                    'tool_ms': 'secret', 'llm_steps': [{'step': True, 'elapsed_ms': 1},
                        {'step': 1, 'elapsed_ms': float('nan'), 'ok': True}]},
                'agent_tools': {'events': [{'name': 'finish', 'elapsed_ms': -5, 'step': False}]}}})
            metrics = ConversationJournal(path).records()[0]['metrics']
            self.assertNotIn('queue_ms', metrics)
            self.assertNotIn('local_action_ms', metrics)
            self.assertIsNone(metrics['conversation_timing']['llm_ms'])
            self.assertEqual(len(metrics['conversation_timing']['llm_steps']), 1)
            self.assertIsNone(metrics['agent_tools']['events'][0]['elapsed_ms'])
            json.loads(path.read_text(encoding='utf-8'))


if __name__ == '__main__':
    unittest.main()
