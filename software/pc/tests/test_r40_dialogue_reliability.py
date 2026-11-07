import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock
from conversation_journal import ConversationJournal
from test_r34_chat_context_exit import Cloud, chunk, pipeline

class StructuredReplyTests(unittest.TestCase):
    def test_end_boolean_and_reply_are_validated_before_publication(self):
        for end in (True, False):
            cloud = Cloud([chunk('{"reply":"下次聊。",'), chunk('"end_session":'+str(end).lower()+'}', finish='stop')])
            p = pipeline(cloud);p.config['llm']={'model':'synthetic'}
            emit=Mock()
            answer=p._cloud_reply('你去休息吧',None,threading.Event(),emit)
            self.assertEqual(answer,'下次聊。')
            self.assertIs(p._last_cloud_metrics['conversation_end']['requested'],end)
            self.assertEqual(cloud.calls[0]['response_format'],{'type':'json_object'})
            self.assertNotIn('tools',cloud.calls[0])
            emit.assert_called_once_with('reply.delta',{'text':'下次聊。'})

    def test_truncated_wrong_type_and_extra_control_fail_closed(self):
        for content,finish in [('{"reply":"未完"','stop'),
                ('{"reply":"好","end_session":"true"}','stop'),
                ('{"reply":"好","end_session":true,"action":"bad"}','stop'),
                ('{"reply":"好","end_session":true}','length')]:
            cloud=Cloud([chunk(content,finish=finish)]);p=pipeline(cloud);p.config['llm']={'model':'synthetic'};emit=Mock()
            with self.assertRaises(RuntimeError):p._cloud_reply('合成输入',None,threading.Event(),emit)
            emit.assert_not_called()
            self.assertFalse(p._last_cloud_metrics['conversation_end']['requested'])

class JournalTests(unittest.TestCase):
    def test_trial_router_exposes_read_only_saved_conversations(self):
        from trial_pipeline import TrialApiRouter
        from types import SimpleNamespace
        status,body=TrialApiRouter().handle('GET','/api/conversations',{'limit':'100'},None,
            {'runtime':SimpleNamespace(conversation_records=lambda limit:[{'turn_id':'synthetic'}])})
        self.assertEqual(status,200);self.assertEqual(body['retention_turns'],100)
        self.assertEqual(body['conversations'],[{'turn_id':'synthetic'}])

    def row(self,n):
        return {'turn_id':str(n),'text':'合成输入'+str(n),'status':'done','_source':'voice',
            'result':{'reply_text':'合成回复','metrics':{'conversation_end':{'requested':False},
                'provider_secret':'must-not-persist','reply_context':{'memory_chars':3,'people':['omit']}}},
            'raw_audio':'must-not-persist','raw_image':'must-not-persist'}

    def test_exact_100_retention_restart_upsert_and_allowlist(self):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'conversations.json';journal=ConversationJournal(path)
            for n in range(105):journal.record(self.row(n))
            rows=ConversationJournal(path).records()
            self.assertEqual(len(rows),100);self.assertEqual(rows[0]['turn_id'],'104');self.assertEqual(rows[-1]['turn_id'],'5')
            journal.record(self.row(104));self.assertEqual(len(journal.records()),100)
            text=path.read_text(encoding='utf-8');self.assertNotIn('must-not-persist',text);self.assertNotIn('people',text)
            self.assertEqual(rows[0]['input_text'],'合成输入104')

    def test_corrupt_journal_is_preserved_for_review(self):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'conversations.json';path.write_text('broken')
            with self.assertRaises(ValueError):ConversationJournal(path).record(self.row(1))
            self.assertEqual(path.read_text(),'broken')

    def test_runtime_lists_retained_turns_after_restart_without_duplicates(self):
        from app_runtime import AppRuntime
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as folder:
            journal=ConversationJournal(Path(folder)/'conversations.json');journal.record(self.row(1))
            runtime=AppRuntime(SimpleNamespace())
            try:
                runtime.bind_conversation_journal(journal)
                rows=runtime.turns(100)
                self.assertEqual(rows[0]['text'],'合成输入1');self.assertTrue(rows[0]['persisted'])
                runtime._turns['1']={'turn_id':'1','text':'live','status':'done'}
                self.assertEqual(len(runtime.turns(100)),1)
            finally:runtime.close(timeout=2)

if __name__=='__main__':unittest.main()
