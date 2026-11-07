import threading,time,unittest
from types import SimpleNamespace
from unittest.mock import Mock,patch
from trial_pipeline import TrialPipeline
from agent_decider import AgentDecider,TurnToken

class Cloud:
    def __init__(self):
        self.calls=[]
        def create(**kwargs):
            self.calls.append(kwargs)
            return iter([SimpleNamespace(usage=None,choices=[SimpleNamespace(delta=SimpleNamespace(content='固定测试回复'))])])
        self.chat=SimpleNamespace(completions=SimpleNamespace(create=create))

class VisionRoutingTests(unittest.TestCase):
    def setUp(self):
        self.p=TrialPipeline({'web_search':{'enabled':True}},action_base_url='http://127.0.0.1:1/v1')
        self.cloud=Cloud();self.p._cloud=Mock(return_value=self.cloud)
        self.frame=SimpleNamespace(jpeg=b'\xff\xd8synthetic\xff\xd9')

    def reply(self,text,frame=True,**kwargs):
        return self.p._cloud_reply(text,self.frame if frame else None,threading.Event(),lambda *a:None,**kwargs)

    def test_natural_visual_questions_use_image_not_public_search(self):
        for text in ('你瞧瞧这是啥','看看这个是什么东西','你能看见我吗','我手里拿的是什么','你面前有什么','这个像什么你看看'):
            with self.subTest(text=text),patch('web_search.NativeSearchReply') as search:
                self.reply(text)
                search.assert_not_called()
                content=self.cloud.calls[-1]['messages'][-1]['content']
                self.assertTrue(any(x['type']=='image_url' for x in content))
                self.assertTrue(self.p._last_cloud_metrics['reply_input']['image_included'])

    def test_typed_visual_intent_also_prevents_search_reroute(self):
        with patch('web_search.NativeSearchReply') as search:
            self.reply('这个呢',visual_request=True)
            search.assert_not_called()
            self.assertTrue(self.p._last_cloud_metrics['reply_input']['image_included'])

    def test_visual_question_without_valid_frame_stays_truthful_text(self):
        with patch('web_search.NativeSearchReply') as search:
            self.reply('你能看见我吗',frame=False)
            search.assert_not_called()
            self.assertFalse(self.p._last_cloud_metrics['reply_input']['image_included'])
            self.assertIsInstance(self.cloud.calls[-1]['messages'][-1]['content'],str)

    def test_explicit_public_search_remains_available_with_camera_frame(self):
        with patch('web_search.NativeSearchReply') as search:
            search.return_value.generate.return_value=('固定检索回复',{'used':True,'searched':True})
            self.reply('联网搜索今天的新闻')
            search.return_value.generate.assert_called_once()
            self.assertNotIn('frame',search.return_value.generate.call_args.kwargs)
            self.assertEqual(self.p._last_cloud_metrics['reply_input'],{'route':'public_search','image_included':True})
            self.assertEqual(search.return_value.generate.call_args.kwargs['image_jpeg'],self.frame.jpeg)

    def test_visual_followup_does_not_enter_text_search(self):
        self.p._visual_followup_available=True
        with patch('web_search.NativeSearchReply') as search:
            self.reply('那这个呢')
            search.assert_not_called()

    def test_program_clock_skips_decider_and_cloud(self):
        self.p._decide_turn=Mock(side_effect=AssertionError('unnecessary cloud decision'))
        self.p.vision_snapshot=Mock(return_value=(None,{'included':False,'reason':'no_frame'}))
        self.p._start_action_job=Mock(return_value=None)
        result=self.p.process('现在几点',source='text')
        self.p._decide_turn.assert_not_called();self.p._cloud.assert_not_called()
        self.assertEqual(result.metrics['decision_wait_policy'],'program_clock_bypass')
        self.assertEqual(result.metrics['reply_input']['route'],'program_clock')

    def test_visual_wait_excludes_decision_wait(self):
        def decision(*args,**kwargs):time.sleep(.03);return None
        self.p._decide_turn=decision
        self.p.vision_snapshot=Mock(return_value=(None,{'included':False,'reason':'no_frame'}))
        self.p._start_action_job=Mock(return_value=None)
        result=self.p.process('讲个笑话',source='text')
        self.assertGreaterEqual(result.metrics['decision_wait_ms'],25)
        self.assertLess(result.metrics['vision_wait_ms'],20)

    def test_compact_decision_context_retains_current_question_and_emotion(self):
        adapter=Mock()
        adapter.decide.return_value=SimpleNamespace(answers={'use_camera':{'type':'noul','noul':0},'end_session':{'type':'noul','noul':0},'retrieve_memory':{'type':'noul','noul':0},'eye_expression':{'type':'choice','choice':'happy','confidence':.9}})
        decider=AgentDecider(adapter=adapter)
        try:
            result=decider.decide(TurnToken(1,'fixed'),'测试问题',dialogue_context=[{'role':'user','content':'x'*1000}]*8)
            state=adapter.decide.call_args.args[0]
            self.assertEqual(state['text'],'测试问题')
            self.assertLessEqual(sum(len(x['content']) for x in state['recent_dialogue']),320)
            self.assertTrue(result.available)
            self.assertEqual(result.eye_expression,'happy')
        finally:decider.close()

if __name__=='__main__':unittest.main()
