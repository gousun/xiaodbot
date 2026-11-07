import tempfile
import threading
import time
import unittest
from pathlib import Path
from agent_decider import AgentDecider, DecisionPolicy, build_questions
from agent_memory import AgentMemoryBackend
from memory_search_assistant import MemorySearchAssistant, LocalTypedMemoryAdapter, search_terms
from trial_pipeline import TrialPipeline


class Adapter:
    def __init__(self, failure=None):
        self.calls = []
        self.failure = failure

    def decide(self, state, questions, **kwargs):
        self.calls.append((state, questions))
        if self.failure:
            raise self.failure
        answers = {}
        for key, question in questions.items():
            evidence = question['instructions']['candidate']
            if key.startswith('relevant_'):
                answers[key] = {'noul': .95 if '绿茶' in evidence else .1}
            else:
                answers[key] = {'type': 'choice', 'choice': 'preference', 'confidence': .9}
        return answers


class MemorySearchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.memory = AgentMemoryBackend(str(Path(self.tmp.name)/'test.db'), migrate_on_init=True)
        self.adapter = Adapter()
        self.decider = AgentDecider(adapter=self.adapter)
        self.memory.bind_search_assistant(MemorySearchAssistant(self.decider))

    def tearDown(self):
        self.decider.close()
        self.memory.close()
        self.tmp.cleanup()

    def seed(self, text, person='a'):
        assistant = self.memory._search_assistant
        self.memory.bind_search_assistant(None)
        try:
            return self.memory.conversation_fact('remember', person_id=person,
                text=text, keywords=text, guard=lambda: None)['memory_id']
        finally:
            self.memory.bind_search_assistant(assistant)

    def search(self, query, **kwargs):
        return self.memory.conversation_fact('search', person_id='a', query=query,
                                            guard=kwargs.pop('guard', lambda: None), **kwargs)

    def test_long_question_finds_tail_keyword_and_classifies(self):
        target = self.seed('我喜欢喝绿茶')
        self.seed('我喜欢踢足球')
        result = self.search('你能不能帮我查一下我之前说过喜欢喝什么茶')
        self.assertEqual(result['memories'][0]['id'], target)
        self.assertEqual(result['memories'][0]['category'], 'preference')
        self.assertTrue(result['search_assistance']['available'])
        self.assertIn('么茶', search_terms('之前说过喜欢喝什么茶'))

    def test_semantic_recent_candidates_and_scope(self):
        target = self.seed('我喜欢喝绿茶')
        foreign = self.seed('我喜欢喝绿茶，每天三杯', 'b')
        self.seed('我喜欢足球')
        result = self.search('饮品偏好')
        self.assertEqual(result['memories'][0]['id'], target)
        self.assertNotIn(foreign, [row['id'] for row in result['memories']])
        self.assertTrue(all('memory_attribution' not in q for _, q in self.adapter.calls))

    def test_failure_retains_literal_hits(self):
        target = self.seed('我喜欢喝绿茶')
        self.adapter.failure = TimeoutError()
        result = self.search('绿茶')
        self.assertEqual(result['memories'][0]['id'], target)
        self.assertFalse(result['search_assistance']['available'])

    def test_cancelled_search_never_calls_model(self):
        self.seed('我喜欢喝绿茶')
        cancel = threading.Event(); cancel.set()
        result = self.search('绿茶', cancel_event=cancel)
        self.assertFalse(result['search_assistance']['available'])
        self.assertEqual(self.adapter.calls, [])

    def test_scope_change_during_model_call_rejects_result(self):
        self.seed('我喜欢喝绿茶')
        count = [0]
        def guard():
            count[0] += 1
            if self.adapter.calls:
                raise InterruptedError('scope_changed')
        with self.assertRaises(InterruptedError):
            self.search('绿茶', guard=guard)

    def test_no_model_under_database_lock(self):
        self.seed('我喜欢喝绿茶')
        original = self.adapter.decide
        def decide(*args, **kwargs):
            acquired = []
            def check():
                with self.memory.store._lock:
                    acquired.append(True)
            thread = threading.Thread(target=check); thread.start(); thread.join(.5)
            self.assertEqual(acquired, [True])
            return original(*args, **kwargs)
        self.adapter.decide = decide
        self.search('绿茶')

    def test_passive_retrieval_uses_same_assistant(self):
        self.seed('我喜欢喝绿茶')
        self.memory.on_session_start('test')
        result = self.memory.retrieve('绿茶', session_token='test', turn_index=1)
        self.assertTrue(self.adapter.calls)
        self.assertEqual(result.items[0].kind, 'preference')

    def test_memory_routing_does_not_request_attribution(self):
        pipeline = TrialPipeline({}, action_base_url='http://127.0.0.1:1/v1')
        pipeline.bind_decider(self.decider)
        pipeline.bind_program_routing('memory_search')
        self.assertIsNone(pipeline._decide_turn('把记忆归属给我', 'test', 1))
        self.assertEqual(self.adapter.calls, [])
        self.assertNotIn('memory_attribution', build_questions(include_attribution=True))

    def test_local_adapter_maps_compact_output_without_changing_ids(self):
        from types import SimpleNamespace
        client = SimpleNamespace(infer=lambda *a, **kw: {'scores': [95, 3], 'categories': [1, 4]})
        local = AgentDecider(adapter=LocalTypedMemoryAdapter(lambda: client))
        try:
            rows, status = MemorySearchAssistant(local).rank('饮料',
                [{'id': 42, 'text': '绿茶'}, {'id': 73, 'text': '明天出门'}])
            self.assertTrue(status['available'])
            self.assertEqual([row['id'] for row in rows], [42, 73])
            self.assertEqual([row['category'] for row in rows], ['preference', 'plan'])
        finally:
            local.close()

    def test_local_adapter_rejects_invalid_categories_and_missing_candidates(self):
        from types import SimpleNamespace
        for response in ({'scores': [80], 'categories': [99]}, {'scores': [], 'categories': []}):
            client = SimpleNamespace(infer=lambda *a, value=response, **kw: value)
            local = AgentDecider(adapter=LocalTypedMemoryAdapter(lambda: client))
            try:
                original = [{'id': 42, 'text': '绿茶'}]
                rows, status = MemorySearchAssistant(local).rank('饮料', original)
                self.assertEqual(rows, original)
                self.assertFalse(status['available'])
            finally:
                local.close()

    def test_deadline_is_bounded_and_falls_back(self):
        self.seed('我喜欢喝绿茶')
        started = time.monotonic()
        result = self.search('绿茶', deadline=started-.1)
        self.assertLess(time.monotonic()-started, .2)
        self.assertFalse(result['search_assistance']['available'])

    def test_partial_or_fabricated_labels_do_not_replace_facts(self):
        self.seed('我喜欢喝绿茶')
        original = self.adapter.decide
        def decide(*args, **kwargs):
            answers = original(*args, **kwargs)
            answers['category_0'] = {'choice': 'invented', 'confidence': 1}
            return answers
        self.adapter.decide = decide
        result = self.search('绿茶')
        self.assertEqual(result['memories'][0]['category'], 'other')
        self.assertEqual(result['memories'][0]['reply_text'], '我喜欢喝绿茶')


if __name__ == '__main__':
    unittest.main()
