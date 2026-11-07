import threading
import io
import json
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from conversation_agent import _finish_error
from memory_candidates import MemoryCandidates,validated_facts

class HybridTests(unittest.TestCase):
    def test_informal_memory_claims_require_a_success_receipt(self):
        for reply in ('好呀，我记住啦。','我会记住你喜欢绿茶。','记下啦。'):
            self.assertEqual(_finish_error(reply,False,'你好',[],None),'memory_success_receipt_required')
        self.assertIsNone(_finish_error('我还没记住这条信息。',False,'你好',[],None))
        self.assertIsNone(_finish_error('我记住啦。',False,'记住我喜欢茶',[{'saved':True}],None))
    def test_future_reminder_promises_require_a_real_task(self):
        self.assertEqual(_finish_error('我会明天提醒你喝水。',False,'你好',[],None),'reminder_success_receipt_required')
        self.assertIsNone(_finish_error('我会明天提醒你喝水。',False,'明天6点提醒我喝水',[{'created':True}],None))
    def test_candidates_filter_commands_unknown_evidence_and_temporal_permanence(self):
        text='我喜欢豆浆。别做身体动作。我明天六点出门。'
        facts=[{'text':v,'evidence':v,'kind':kind,'persist':True} for v,kind in
               [('我喜欢豆浆。','preference'),('别做身体动作。','schedule'),('我明天六点出门。','schedule'),('我喜欢咖啡。','preference')]]
        result=validated_facts({'facts':facts},text)
        self.assertEqual([f['text'] for f in result],['我喜欢豆浆。','我明天六点出门。'])
        self.assertEqual([f['long_term'] for f in result],[True,False])
    def test_extracted_clause_punctuation_normalizes_to_verbatim_source_only(self):
        from local_assistant_extensions import LocalAssistant
        def client(text):
            value={'facts':[{'text':text,'evidence':text,'kind':'schedule','persist':False,'replaces':''}],'expired_ids':[]}
            raw=json.dumps({'choices':[{'finish_reason':'stop','message':{'content':json.dumps(value)}}]}).encode()
            return LocalAssistant(opener=lambda *a,**kw:io.BytesIO(raw))
        source='我明天六点要去图书馆，只是在告诉你。'
        result=client('我明天六点要去图书馆。').infer('memory',{'current_user':source})
        self.assertEqual(result['facts'][0]['text'],'我明天六点要去图书馆')
        with self.assertRaises(ValueError):client('我明天七点要去图书馆。').infer('memory',{'current_user':source})
    def make_worker(self,text='我喜欢豆浆。'):
        self.scope={'person_id':'fixture-a','session_token':'fixture','voice_epoch':1,'turn_index':2}
        self.finished=threading.Event();self.release=threading.Event()
        self.row={'status':'done','text':text,'turn_id':'fixture-turn'}
        runtime=SimpleNamespace(add_event_listener=lambda fn:None,remove_event_listener=lambda fn:None,
                                turn_snapshot=lambda ident:self.row)
        pipeline=SimpleNamespace(action_base_url='http://127.0.0.1:8081/v1',action_model_name='xiaod-action')
        worker=MemoryCandidates(pipeline,runtime,SimpleNamespace(conversation_tool_scope=lambda:dict(self.scope)))
        self.addCleanup(worker.close)
        def infer(*args,**kwargs):
            self.finished.set();self.release.wait(1)
            return {'facts':[{'text':'我喜欢豆浆。','evidence':'我喜欢豆浆。','kind':'preference','persist':True}]}
        worker.local.infer=infer
        return worker
    def test_background_candidates_are_local_proposals_without_database_writes(self):
        worker=self.make_worker();self.release.set()
        worker.on_event({'type':'turn.done','turn_id':'fixture-turn'})
        self.assertTrue(self.finished.wait(1))
        for _ in range(30):
            result=worker.status()
            if result['items']:break
            time.sleep(.01)
        self.assertFalse(result['automatic_save']);self.assertEqual(result['items'][0]['backend'],'local')
        self.assertFalse(result['items'][0]['saved']);self.assertEqual(result['items'][0]['person_id'],'fixture-a')
    def test_identity_change_discards_old_candidate(self):
        worker=self.make_worker();worker.on_event({'type':'turn.done','turn_id':'fixture-turn'})
        self.assertTrue(self.finished.wait(1));self.scope['person_id']='fixture-b';self.release.set()
        time.sleep(.05);self.assertEqual(worker.status()['items'],[])
    def test_new_foreground_turn_cancels_old_candidate(self):
        worker=self.make_worker();worker.on_event({'type':'turn.done','turn_id':'fixture-turn'})
        self.assertTrue(self.finished.wait(1));worker.on_event({'type':'turn.started','turn_id':'new-turn'})
        self.release.set();time.sleep(.05);self.assertEqual(worker.status()['items'],[])
    def test_quoted_or_hypothetical_statements_do_not_trigger_extraction(self):
        worker=self.make_worker('翻译：我喜欢豆浆。');self.release.set()
        worker.on_event({'type':'turn.done','turn_id':'fixture-turn'})
        self.assertTrue(worker.queue.empty());self.assertFalse(self.finished.is_set())

if __name__=='__main__':unittest.main()
