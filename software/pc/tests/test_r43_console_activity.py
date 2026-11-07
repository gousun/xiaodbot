import tempfile,threading,unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from llm_request_journal import LLMRequestJournal
from device_voice import DeviceVoice

class ConsoleActivityTests(unittest.TestCase):
    def test_observation_result_is_persisted_on_the_original_request(self):
        with tempfile.TemporaryDirectory() as folder:
            j=LLMRequestJournal(Path(folder)/'requests.json');ident=j.record({'messages':[]},route='idle_observation')
            self.assertTrue(j.finish(ident,{'status':'silent','speak':False,'text':''}))
            rows=LLMRequestJournal(j.path).records();self.assertEqual(len(rows),1);self.assertEqual(rows[0]['result']['status'],'silent')

    def test_speech_lifecycle_does_not_claim_played_before_completion(self):
        with tempfile.TemporaryDirectory() as folder:
            j=LLMRequestJournal(Path(folder)/'activities.json')
            ident=j.activity(status='queued',text='合成提问',session_epoch=1)
            j.activity(status='playing',text='合成提问',activity_id=ident)
            self.assertEqual(j.records()[0]['status'],'playing')
            j.activity(status='played',text='合成提问',activity_id=ident,metrics={'sent_audio_bytes':4,'played_audio_bytes':4,'token':'omit'})
            j.activity(status='queued',text='合成提问',activity_id=ident)
            self.assertEqual(j.records()[0]['status'],'played');self.assertNotIn('token',j.path.read_text())

    def test_real_voice_callback_emits_played_only_after_stream_returns(self):
        for failure in (False,True):
            voice=DeviceVoice.__new__(DeviceVoice);voice._lock=threading.RLock();voice._session_epoch=1;voice._active_turn=None
            voice._session=SimpleNamespace(is_current=lambda epoch:epoch==1);voice._generation=1;voice._state={'metrics':{}}
            states=[]
            def record(**fields):states.append(fields['status']);return fields.get('activity_id') or 'synthetic'
            voice.runtime=SimpleNamespace(record_console_activity=record)
            def stream(*args):
                self.assertEqual(states[-1],'playing');self.assertNotIn('played',states)
                if failure:raise RuntimeError('synthetic failure')
            voice._stream_play=stream
            self.assertTrue(voice.request_proactive_speech('合成提问',session_epoch=1)[0])
            voice._maybe_play_proactive(threading.Event(),1,1,1)
            self.assertEqual(states,['queued','playing','failed' if failure else 'played'])

    def test_summary_endpoint_excludes_prompt_text_and_activity_route_is_allowed(self):
        from trial_pipeline import TrialApiRouter
        runtime=SimpleNamespace(llm_requests=lambda *a:[{'request_id':'one','route':'idle_observation','request':{'messages':['private prompt']},'result':{'status':'silent'}}],console_activities=lambda n:[])
        router=TrialApiRouter()
        status,body=router.handle('GET','/api/llm/requests',{'summary':'1'},None,{'runtime':runtime})
        self.assertEqual(status,200);self.assertNotIn('request',body['requests'][0])
        status,body=router.handle('GET','/api/console/activity',{},None,{'runtime':runtime})
        self.assertEqual(status,200);self.assertEqual(body['activities'],[])

    def test_face_console_rechecks_binding_after_read(self):
        from agent_runtime import AgentRuntime
        runtime=AgentRuntime.__new__(AgentRuntime);runtime._lock=threading.RLock();runtime._binding=SimpleNamespace(token='test')
        def snapshot(token):runtime._binding=None;return {'state':{'stage':'confirmed','counts':{'last_faces':1}}}
        runtime._presence=SimpleNamespace(snapshot_state=snapshot)
        self.assertFalse(runtime.face_console_state()['session_active'])
        self.assertEqual(runtime.face_console_state()['stage'],'idle')

if __name__=='__main__':unittest.main()
