import json,tempfile,threading,time,unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from idle_observer import IdleObserver,FrameSample,ObservationPolicy
from llm_request_journal import LLMRequestJournal
from test_r34_chat_context_exit import pipeline,Cloud,chunk

class DirectObservationTests(unittest.TestCase):
    def observer(self,result):
        state={'now':100.,'epoch':1,'busy':False};decide=Mock(side_effect=AssertionError('decision called'));speak=Mock(return_value=True)
        direct=Mock(return_value=result)
        observer=IdleObserver(request_frame=lambda budget:FrameSample(int(state['now']),state['now'],b'jpeg'),
            decide=decide,describe=Mock(side_effect=AssertionError('description called')),speak=speak,
            direct_reply=direct,clock=lambda:state['now'],is_current=lambda epoch:epoch==state['epoch'],busy=lambda:state['busy'])
        return observer,state,decide,direct,speak

    def test_direct_call_can_choose_silence_without_decision(self):
        o,s,d,r,speak=self.observer({'speak':False,'text':''})
        try:o.tick_async(session_epoch=1);self.assertTrue(o.drain());d.assert_not_called();speak.assert_not_called();self.assertEqual(o.status()['last_reason'],'llm_silent')
        finally:o.close()

    def test_free_reply_over_600_chars_is_not_truncated_and_cooldown_holds(self):
        text='自由回复。'*150;o,s,d,r,speak=self.observer({'speak':True,'text':text})
        try:
            o.tick_async(session_epoch=1);self.assertTrue(o.drain());speak.assert_called_once_with(text,1);d.assert_not_called()
            s['now']=110.;o.tick_async(session_epoch=1);self.assertTrue(o.drain());self.assertEqual(speak.call_count,1)
            self.assertEqual(r.call_args.kwargs['previous_utterance'],text)
        finally:o.close()

    def test_late_reply_cannot_cross_user_onset_or_session(self):
        for key,value in [('busy',True),('epoch',2),('now',106.)]:
            o,s,d,r,speak=self.observer(None)
            def reply(*args,**kwargs):s[key]=value;return {'speak':True,'text':'合成回复'}
            r.side_effect=reply
            try:o.tick_async(session_epoch=1);self.assertTrue(o.drain());speak.assert_not_called()
            finally:o.close()

class ObservationLLMTests(unittest.TestCase):
    def test_actual_payload_contains_image_history_and_background_without_mutating_reply_metrics(self):
        cloud=Cloud([chunk('{"speak":true,"text":"自由表达的合成内容"}',finish='stop')]);p=pipeline(cloud)
        p.config['llm']={'model':'synthetic'};p._remember_turn('合成前文','合成回复');p.bind_context_hooks(retrieval=lambda:'合成记忆')
        p._last_cloud_metrics={'untouched':True}
        result=p.observe_frame(b'jpeg',deadline=time.monotonic()+5)
        self.assertEqual(result,{'speak':True,'text':'自由表达的合成内容'})
        req=cloud.calls[0];self.assertNotIn('tools',req);self.assertEqual(next(m for m in reversed(req['messages']) if m['role']=='user')['content'][1]['type'],'image_url')
        self.assertIn('合成记忆',req['messages'][0]['content']);self.assertEqual(req['messages'][1]['content'],'合成前文')
        self.assertNotIn('一句',req['messages'][0]['content']);self.assertEqual(p._last_cloud_metrics,{'untouched':True})

    def test_invalid_silent_output_and_cancel_fail_closed(self):
        for body in ('{"speak":"false","text":""}','{"speak":false,"text":"不应播出"}','{"speak":true,"text":""}'):
            p=pipeline(Cloud([chunk(body,finish='stop')]));p.config['llm']={'model':'synthetic'}
            self.assertIsNone(p.observe_frame(b'jpeg',deadline=time.monotonic()+5))
        p=pipeline();cancel=threading.Event();cancel.set();self.assertIsNone(p.observe_frame(b'jpeg',cancel_event=cancel));p._cloud.assert_not_called()

class RequestAuditTests(unittest.TestCase):
    def test_payload_preserves_context_and_omits_images_credentials_and_headers(self):
        with tempfile.TemporaryDirectory() as folder:
            j=LLMRequestJournal(Path(folder)/'requests.json')
            req={'api_key':'secret-cfg','headers':{'Authorization':'secret-cfg'},'model':'synthetic',
                'messages':[{'role':'system','content':'完整提示词'},{'role':'user','content':[{'type':'text','text':'完整用户内容'},{'type':'image_url','image_url':{'url':'data:image/jpeg;base64,PRIVATE_IMAGE'}}]}]}
            j.record(req,route='dialogue',turn_id='one');row=j.records(turn_id='one')[0]
            self.assertEqual(row['request']['messages'][0]['content'],'完整提示词');self.assertEqual(row['image_count'],1)
            stored=j.path.read_text();self.assertNotIn('secret-cfg',stored);self.assertNotIn('PRIVATE_IMAGE',stored)
            for n in range(101):j.record({'messages':[]},route='idle_observation')
            self.assertEqual(len(LLMRequestJournal(j.path).records()),100)

    def test_read_only_request_route_is_allowed(self):
        from trial_pipeline import TrialApiRouter
        status,result=TrialApiRouter().handle('GET','/api/llm/requests',{},None,
            {'runtime':SimpleNamespace(llm_requests=lambda limit,turn_id:[])})
        self.assertEqual(status,200);self.assertEqual(result['requests'],[])

if __name__=='__main__':unittest.main()
