import tempfile
import io
import json
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from agent_memory import AgentMemoryBackend
from automatic_memory import AutomaticMemory, validated_facts


def fact(text='我喜欢绿茶', kind='preference', **kwargs):
    return {'text': text, 'evidence': text, 'kind': kind, 'persist': True,
            'subject': 'self', 'replaces': '', **kwargs}


class AutomaticTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.memory = AgentMemoryBackend(str(Path(self.tmp.name)/'test.db'), migrate_on_init=True)
        self.scope = {'person_id': 'a', 'person_name': '测试', 'session_token': 'synthetic',
                      'voice_epoch': 1, 'connection_generation': 1}
        self.row = {'turn_id': 'turn', 'text': '我喜欢绿茶', 'status': 'done', '_source': 'voice'}
        self.runtime = SimpleNamespace(add_event_listener=lambda f: None, remove_event_listener=lambda f: None,
                                      turn_snapshot=lambda ident: self.row.copy())
        self.pipeline = SimpleNamespace(action_base_url='http://127.0.0.1:8081/v1', action_model_name='xiaod-action')
        self.worker = AutomaticMemory(self.pipeline, self.runtime,
            SimpleNamespace(conversation_tool_scope=lambda: self.scope.copy()), self.memory)
        self.calls = []
        self.value = {'facts': [fact()]}
        def infer(task, payload, **kwargs):
            self.calls.append((task, payload))
            return self.value
        self.worker.local.infer = infer

    def tearDown(self):
        self.worker.close(); self.memory.close(); self.tmp.cleanup()

    def run_turn(self):
        previous = len(self.worker.status()['items'])
        self.worker.on_event({'type': 'turn.done', 'turn_id': 'turn'})
        deadline = time.monotonic()+2
        while time.monotonic() < deadline:
            if len(self.worker.status()['items']) > previous:
                return self.worker.status()['items'][0]
            time.sleep(.01)
        self.fail('background writer did not finish')

    def rows(self):
        return self.memory.store._conn.execute('SELECT id,reply_text,index_path FROM memory').fetchall()

    def test_ordinary_statement_is_saved_with_local_category(self):
        result = self.run_turn()
        self.assertTrue(result['saved'])
        self.assertEqual(self.rows()[0]['reply_text'], '我喜欢绿茶')
        self.assertEqual(self.rows()[0]['index_path'], 'user_info/automatic/preference')
        self.assertEqual(self.calls[0][0], 'auto_memory')

    def test_explicit_memory_uses_original_route_only(self):
        for text in ('记住我喜欢绿茶', '更正，我喜欢红茶', '帮我记录我的专业是物理'):
            self.row['text'] = text
            self.worker.on_event({'type': 'turn.done', 'turn_id': 'turn'})
        time.sleep(.05)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.rows(), [])

    def test_model_decides_noop_without_creating_memory(self):
        self.row['text'] = '今天聊得真开心'
        self.value = {'facts': []}
        self.assertFalse(self.run_turn()['saved'])
        self.assertTrue(self.calls)
        self.assertEqual(self.rows(), [])

    def test_repeated_foreground_interruptions_defer_instead_of_dropping_memory(self):
        started = [threading.Event() for _ in range(4)]
        attempts = []
        def infer(*args, cancel=None, **kwargs):
            index = len(attempts)
            attempts.append(index)
            started[index].set()
            if index < 3:
                if not cancel.wait(1): raise AssertionError('missing_cancel')
                raise InterruptedError('cancelled')
            return self.value
        self.worker.local.infer = infer
        self.worker.on_event({'type':'turn.done','turn_id':'turn'})
        for index in range(3):
            self.assertTrue(started[index].wait(1))
            self.worker.on_event({'type':'turn.started','turn_id':'foreground'})
            time.sleep(.03)
            self.row['_source'] = 'event'
            self.worker.on_event({'type':'turn.done','turn_id':'foreground'})
        self.assertTrue(started[3].wait(1))
        until = time.monotonic()+1
        while not self.rows() and time.monotonic()<until: time.sleep(.01)
        self.assertEqual(len(self.rows()),1)

    def test_stable_occupation_is_not_skipped_for_update_word(self):
        self.row['text'] = '我的工作是更新固件'
        self.value = {'facts': [fact(self.row['text'], 'profile')]}
        self.assertTrue(self.run_turn()['saved'])

    def test_text_and_device_events_never_impersonate_speaker(self):
        for source in ('text', 'event'):
            self.row['_source'] = source
            self.worker.on_event({'type': 'turn.done', 'turn_id': 'turn'})
        time.sleep(.05)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.rows(), [])

    def test_unconfirmed_person_does_not_write(self):
        self.scope['person_id'] = None
        self.worker.on_event({'type': 'turn.done', 'turn_id': 'turn'})
        self.assertEqual(self.worker.status()['error'], 'confirmed_identity_required')
        self.assertEqual(self.rows(), [])

    def test_scope_change_after_inference_rejects_write(self):
        def infer(*args, **kwargs):
            self.scope['person_id'] = 'b'
            return self.value
        self.worker.local.infer = infer
        self.worker.on_event({'type': 'turn.done', 'turn_id': 'turn'})
        time.sleep(.1)
        self.assertEqual(self.rows(), [])

    def test_stop_discards_inflight_job_without_retrying_it(self):
        entered, release = threading.Event(), threading.Event()
        def infer(*args, **kwargs):
            entered.set(); release.wait(1)
            return self.value
        self.worker.local.infer = infer
        self.worker.on_event({'type': 'turn.done', 'turn_id': 'turn'})
        self.assertTrue(entered.wait(1))
        self.worker.on_event({'type': 'stop'})
        release.set(); time.sleep(.1)
        self.assertEqual(self.rows(), [])
        self.assertTrue(self.worker.queue.empty())

    def test_classifier_failure_does_not_claim_saved(self):
        def infer(*args, **kwargs):
            raise TimeoutError()
        self.worker.local.infer = infer
        self.worker.on_event({'type': 'turn.done', 'turn_id': 'turn'})
        deadline = time.monotonic()+1
        while not self.worker.status()['error'] and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertEqual(self.rows(), [])
        self.assertEqual(self.worker.status()['error'], 'automatic_memory_inference_unavailable')

    def test_fabricated_and_temporary_facts_are_rejected(self):
        for candidate in (fact('我喜欢咖啡'), fact(kind='plan', persist=False), fact(persist=False),
                          fact(subject='other'), fact(replaces='999')):
            self.assertEqual(validated_facts({'facts': [candidate]}, self.row['text'], set()), [])

    def test_repeated_fact_is_idempotent(self):
        self.run_turn(); self.run_turn()
        self.assertEqual(len(self.rows()), 1)

    def test_update_requires_scoped_real_id(self):
        self.run_turn()
        ident = self.rows()[0]['id']
        self.row['text'] = '我现在改喝红茶了'
        self.value = {'facts': [fact(self.row['text'], replaces=str(ident))]}
        self.assertTrue(self.run_turn()['saved'])
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(self.rows()[0]['reply_text'], self.row['text'])
        self.assertEqual(self.calls[-1][1]['known_facts'][0]['id'], str(ident))

    def test_explicit_write_classification_keeps_original_fact(self):
        from agent_decider import AgentDecider
        from memory_search_assistant import MemorySearchAssistant
        adapter = SimpleNamespace(decide=lambda *a, **kw: {
            'relevant_0': {'noul': 1.0}, 'category_0': {'choice': 'profile', 'confidence': 1.0}})
        decider = AgentDecider(adapter=adapter)
        try:
            self.memory.bind_search_assistant(MemorySearchAssistant(decider))
            result = self.memory.conversation_fact('remember', person_id='a', text='我的专业是物理', guard=lambda: None)
            self.assertEqual(result['category'], 'profile')
            self.assertEqual(self.rows()[0]['reply_text'], '我的专业是物理')
            self.assertEqual(self.rows()[0]['index_path'], 'user_info/explicit/profile')
        finally:
            decider.close()

    def test_old_known_fact_cannot_become_current_evidence(self):
        from local_assistant_extensions import LocalAssistant
        old = fact('我喜欢咖啡', replaces='1')
        data = {'choices': [{'finish_reason': 'stop', 'message': {'content': json.dumps({'facts': [old]})}}]}
        client = LocalAssistant(opener=lambda *a, **kw: io.BytesIO(json.dumps(data).encode()))
        with self.assertRaisesRegex(ValueError, 'memory_evidence_mismatch'):
            client.infer('auto_memory', {'current_user': '我的饮品改为红茶',
                                       'known_facts': [{'id': '1', 'text': '我喜欢咖啡'}]})

    def test_automatic_model_cannot_invent_a_target_id(self):
        from local_assistant_extensions import LocalAssistant
        proposal = fact('我喜欢红茶', replaces='999')
        data = {'choices': [{'finish_reason': 'stop', 'message': {'content': json.dumps({'facts': [proposal]})}}]}
        client = LocalAssistant(opener=lambda *a, **kw: io.BytesIO(json.dumps(data).encode()))
        with self.assertRaisesRegex(ValueError, 'memory_id_unknown'):
            client.infer('auto_memory', {'current_user': '我喜欢红茶', 'known_facts': []})

    def test_natural_change_can_use_exact_clause_without_inventing_a_pronoun(self):
        from local_assistant_extensions import LocalAssistant
        source = '我的饮品偏好变了，现在最喜欢喝红茶，原来的咖啡不算了。'
        proposal = fact('现在最喜欢喝红茶', evidence=source, replaces='1')
        captured = []
        def open_request(request, **kwargs):
            captured.append(json.loads(request.data))
            data = {'choices': [{'finish_reason': 'stop', 'message': {'content': json.dumps({'facts': [proposal]})}}]}
            return io.BytesIO(json.dumps(data).encode())
        client = LocalAssistant(opener=open_request)
        result = client.infer('auto_memory', {'current_user': source, 'known_facts': [{'id': '1', 'text': '我喜欢咖啡'}]})
        self.assertEqual(result['facts'][0]['text'], '现在最喜欢喝红茶')
        fields = captured[0]['response_format']['json_schema']['schema']['properties']['facts']['items']['properties']
        self.assertNotIn('我喜欢咖啡', fields['text']['enum'])
        self.assertIn('现在最喜欢喝红茶', fields['text']['enum'])

    def test_explicit_new_marker_preserves_unrelated_existing_fact(self):
        from local_assistant_extensions import LocalAssistant
        initial = self.memory.conversation_fact('remember', person_id='a', text='我喜欢红茶', guard=lambda: None)['memory_id']
        self.row['text'] = '我的职业是工程师。'
        proposal = fact(self.row['text'], 'profile', replaces='new')
        data = {'choices': [{'finish_reason': 'stop', 'message': {'content': json.dumps({'facts': [proposal]})}}]}
        self.worker.local = LocalAssistant(opener=lambda *a, **kw: io.BytesIO(json.dumps(data).encode()))
        self.assertTrue(self.run_turn()['saved'])
        rows = self.rows()
        self.assertEqual(len(rows), 2)
        self.assertEqual(next(row['reply_text'] for row in rows if row['id'] == initial), '我喜欢红茶')

    def test_ordinary_statements_and_explicit_memory_have_different_tool_routes(self):
        from conversation_agent import ConversationAgent
        from trial_pipeline import TrialPipeline
        pipeline = TrialPipeline({'local_context': {'network_location_enabled': False}}, action_base_url='http://127.0.0.1:1/v1')
        pipeline._automatic_memory_writer = True
        seen = []
        def complete(messages, **kwargs):
            seen.append({tool['function']['name'] for tool in kwargs['tools']})
            return {'tool_calls': [{'id': 'finish', 'type': 'function', 'function': {'name': 'finish',
                'arguments': json.dumps({'reply': '收到。', 'end_session': False})}}]}
        agent = ConversationAgent(SimpleNamespace(conversation_tool_scope=lambda: self.scope.copy()), self.memory, complete=complete)
        for text in ('我的饮品偏好变了，现在喜欢红茶。', '记住我喜欢红茶。'):
            agent.reply(pipeline, text, None, threading.Event(), lambda *a: None, turn_source='voice')
        self.assertIn('search_memory', seen[0])
        self.assertNotIn('remember', seen[0])
        self.assertNotIn('update_memory', seen[0])
        self.assertIn('remember', seen[1])
        self.assertIn('update_memory', seen[1])


if __name__ == '__main__':
    unittest.main()
