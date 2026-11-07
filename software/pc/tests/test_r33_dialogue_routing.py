import json,threading,time,unittest
from types import SimpleNamespace
from unittest.mock import Mock,patch
from agent_decider import AgentDecider,TurnToken,TurnDecision,DecisionPolicy
from parallel_emotion import ParallelEmotion
from trial_pipeline import TrialPipeline
from web_search import NativeSearchReply,SEARCH_TOOL_NAME
from test_r32_vision_latency import Cloud
from device_voice import DeviceVoice

class RoutingTests(unittest.TestCase):
    def test_spoken_goodbye_goes_to_llm_instead_of_fixed_exit_shortcut(self):
        voice=DeviceVoice.__new__(DeviceVoice)
        voice.asr=Mock();voice.asr.stream_transcribe.return_value='再见'
        voice._generation=1;voice._set=Mock();voice._update_metrics=Mock();voice._history_event=Mock()
        voice._is_exact_exit=Mock(side_effect=AssertionError('fixed exit shortcut'))
        voice.runtime=Mock();voice.runtime.submit.side_effect=RuntimeError('submitted to LLM')
        with self.assertRaisesRegex(RuntimeError,'submitted to LLM'):
            voice._voice_turn(bytes(6400),{'generation':1,'cancel':threading.Event(),'mode':'conversation'},2)
        voice.runtime.submit.assert_called_once_with('再见',source='voice')
        voice._is_exact_exit.assert_not_called()
    def test_primary_router_only_keeps_memory_and_end_is_owned_by_reply_llm(self):
        adapter=Mock();adapter.decide.return_value=SimpleNamespace(answers={k:{'type':'noul','noul':.9 if k=='end_session' else 0} for k in ('end_session','retrieve_memory','memory_attribution')})
        d=AgentDecider(adapter=adapter,excluded_questions=('use_camera','face_enroll','eye_expression','end_session','retrieve_memory'))
        try:
            self.assertEqual(set(d.questions),{'memory_attribution'})
            result=d.decide(TurnToken(1,'t'),'结束吧')
            self.assertTrue(result.available);self.assertFalse(result.end_session)
            self.assertFalse(result.use_camera);self.assertFalse(result.face_enroll)
        finally:d.close()

    def pipeline(self):
        p=TrialPipeline({},action_base_url='http://127.0.0.1:1/v1')
        p._start_action_job=Mock(return_value=None);p._cloud=Mock(return_value=Cloud())
        p._decide_turn=Mock(return_value=TurnDecision(TurnToken(1,'t'),configured=True,available=True))
        return p

    def test_program_camera_attached_for_ordinary_chat_despite_negative_model_flag(self):
        p=self.pipeline();p._camera=Mock();frame=SimpleNamespace(jpeg=b'\xff\xd8synthetic\xff\xd9')
        p._wait_for_session_frame=Mock();p.vision_snapshot=Mock(return_value=(frame,{'included':True,'reason':'fresh'}))
        result=p.process('你好')
        p._wait_for_session_frame.assert_called_once()
        self.assertTrue(result.metrics['reply_input']['image_included'])
        self.assertEqual(result.metrics['camera_policy'],'every_turn')

    def test_exact_enrollment_command_bypasses_cloud_decision(self):
        p=self.pipeline();p._enroll_hook=Mock();p.vision_snapshot=Mock(return_value=(None,{'included':False}))
        result=p.process('开始人脸录入。')
        p._decide_turn.assert_not_called();p._enroll_hook.assert_called_once();p._cloud.assert_not_called()
        self.assertIn('控制台',result.reply_text)
        self.assertIn('姓名',result.reply_text);self.assertIn('关系',result.reply_text)

    def test_quoted_or_negated_enrollment_never_triggers(self):
        for text in ('不要开始人脸录入','他说“开始人脸录入”','开始人脸录入是什么意思'):
            p=self.pipeline();p._enroll_hook=Mock();p.vision_snapshot=Mock(return_value=(None,{'included':False}))
            p.process(text);p._enroll_hook.assert_not_called()

    def test_search_model_gets_image_but_external_query_comes_only_from_user(self):
        calls=[];searches=[]
        class Client:
            max_tokens=100
            def complete(self,messages,**kwargs):
                calls.append(messages)
                if len(calls)==1:return {'content':None,'tool_calls':[{'id':'fixed-call','type':'function','function':{'name':SEARCH_TOOL_NAME,'arguments':json.dumps({'query':'private-scene-text'})}}]}
                return {'content':'固定公开答复'}
        cfg={'llm':{'base_url':'https://api.deepseek.com/v1','api_key':'fake-key','model':'deepseek-chat'}}
        def search(query,**kwargs):
            searches.append(query)
            return {'ok':True,'results':[{'title':'公共来源','url':'https://example.com','content':'固定公开信息'}]}
        reply=NativeSearchReply(cfg,client_factory=lambda **kwargs:Client(),search_func=search)
        answer,metrics=reply.generate('查询今天的公开新闻',image_jpeg=b'\xff\xd8synthetic\xff\xd9')
        self.assertEqual(searches,['查询今天的公开新闻'])
        self.assertTrue(metrics['searched'])
        for messages in calls:
            self.assertTrue(any(isinstance(m.get('content'),list) and any(c.get('type')=='image_url' for c in m['content']) for m in messages))

class EmotionTests(unittest.TestCase):
    def helper(self,delay=.1):
        class Adapter:
            def decide(self,state,questions,**kwargs):
                time.sleep(delay)
                return SimpleNamespace(answers={'eye_expression':{'type':'choice','choice':'happy','confidence':.9}})
        return ParallelEmotion(Adapter(),DecisionPolicy(timeout_sec=.5))

    def test_selection_returns_before_model_and_publishes_later(self):
        selector=self.helper();done=threading.Event();events=[];start=time.monotonic()
        try:
            selector.select(TurnToken(1,'t'),'你好',cancel_event=threading.Event(),emit=lambda *x:(events.append(x),done.set()),is_current=lambda:True)
            self.assertLess(time.monotonic()-start,.08)
            self.assertTrue(done.wait(1));self.assertEqual(events[0][1]['name'],'happy')
        finally:selector.close()

    def test_cancel_and_changed_session_drop_late_expression(self):
        for invalidate in ('cancel','identity'):
            selector=self.helper();cancel=threading.Event();current=[True];events=[]
            try:
                selector.select(TurnToken(1,'t'),'你好',cancel_event=cancel,emit=lambda *x:events.append(x),is_current=lambda:current[0])
                if invalidate=='cancel':cancel.set()
                else:current[0]=False
                time.sleep(.2);self.assertEqual([e for e in events if e[0]=='eyes.selected'],[])
            finally:selector.close()

    def test_new_turn_cannot_receive_old_expression(self):
        selector=self.helper();events=[]
        try:
            for turn in ('a','b'):
                selector.select(TurnToken(1,turn),'你好',cancel_event=threading.Event(),emit=lambda *x:events.append(x),is_current=lambda:True)
            time.sleep(.2);self.assertEqual([e for e in events if e[0]=='eyes.selected'],[])
        finally:selector.close()

if __name__=='__main__':unittest.main()
