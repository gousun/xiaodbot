import json,threading,unittest
from types import SimpleNamespace
from unittest.mock import Mock,patch
from trial_pipeline import TrialPipeline
from agent_memory import AgentMemoryBackend
from web_search import should_route_to_search_reply,is_volatile_public_query

def chunk(content=None, name=None, args=None, finish=None):
    calls=[] if name is None and args is None else [SimpleNamespace(index=0,function=SimpleNamespace(name=name,arguments=args))]
    return SimpleNamespace(usage=None,choices=[SimpleNamespace(delta=SimpleNamespace(content=content,tool_calls=calls),finish_reason=finish)])

class Cloud:
    def __init__(self, events=None):
        self.events=events or [chunk('固定合成回复')];self.calls=[]
        def create(**kwargs):self.calls.append(kwargs);return iter(self.events)
        self.chat=SimpleNamespace(completions=SimpleNamespace(create=create))

def pipeline(cloud=None):
    p=TrialPipeline({'web_search':{'enabled':True}},action_base_url='http://127.0.0.1:1/v1')
    p._cloud=Mock(return_value=cloud or Cloud())
    p._start_action_job=Mock(return_value=None);p._decide_turn=Mock(return_value=None)
    p.vision_snapshot=Mock(return_value=(None,{'included':False,'reason':'no_frame'}))
    return p

class ContextRoutingTests(unittest.TestCase):
    def test_ordinary_chat_retrieves_without_waiting_for_unused_decision(self):
        p=pipeline();del p._decide_turn
        decider=Mock();p.bind_decider(decider);p.bind_program_routing('memory_attribution_only')
        retrieve=Mock();p.bind_turn_query_hook(retrieve)
        result=p.process('什么脆片好吃')
        decider.decide.assert_not_called();retrieve.assert_called_once()
        self.assertEqual(result.metrics['decision_wait_policy'],'not_needed')

    def test_attribution_candidate_still_requires_llm_decision(self):
        p=pipeline();del p._decide_turn
        decider=Mock();decider.decide.return_value=None
        p.bind_decider(decider);p.bind_program_routing('memory_attribution_only')
        p._decide_turn('把这段记忆归属给某人','synthetic',1)
        decider.decide.assert_called_once()
    def test_emotional_smalltalk_and_preference_questions_never_require_web(self):
        for text in ('今天你开心吗？','你今天心情怎么样','我今天有点难过','什么脆片好吃','今天什么脆片好吃','为什么天空是蓝色','今天先聊到这里吧'):
            with self.subTest(text=text):
                self.assertFalse(should_route_to_search_reply(text,enabled=True))
                self.assertFalse(is_volatile_public_query(text))

    def test_actual_current_public_queries_and_explicit_search_remain_enabled(self):
        for text in ('今天上海天气怎么样','最新公开新闻','美元人民币汇率','联网搜索脆片推荐'):
            self.assertTrue(should_route_to_search_reply(text,enabled=True))

    def test_sixteen_turn_old_context_and_memory_enter_same_reply(self):
        cloud=Cloud();p=pipeline(cloud)
        p._remember_turn('测试牌的脆片很好吃','记下这个合成例子了')
        for i in range(15):p._remember_turn(f'合成闲聊{i}',f'合成回复{i}')
        p.bind_context_hooks(retrieval=lambda:'合成偏好：测试牌的脆片很好吃')
        with patch('web_search.NativeSearchReply') as search:
            p._cloud_reply('什么脆片好吃',None,threading.Event(),lambda *args:None)
            search.assert_not_called()
        messages=cloud.calls[-1]['messages']
        self.assertTrue(any(m.get('content')=='测试牌的脆片很好吃' for m in messages))
        self.assertIn('合成偏好',messages[0]['content'])
        self.assertEqual(p._last_cloud_metrics['reply_context']['history_messages'],32)
        self.assertGreater(p._last_cloud_metrics['reply_context']['memory_chars'],0)

    def test_raw_retrieval_keeps_content_noun_despite_adjective(self):
        rows=[{'id':1,'text':'测试牌的脆片很好吃','ts':'synthetic'}]
        fake=SimpleNamespace(_store=SimpleNamespace(recent_user_turns=lambda limit:rows),_max_item_chars=1200)
        hits=AgentMemoryBackend._raw_conversation_search(fake,'什么脆片好吃',revision=0)
        self.assertEqual(len(hits),1)

    def test_only_people_actually_included_are_in_receipt(self):
        p=pipeline()
        p.bind_presence_metadata(lambda:{'text':'在场：Synthetic A（与主人关系：朋友）','people':[{'person_id':'synthetic-a','name':'Synthetic A','relationship':'朋友','source':'confirmed_face_presence','speaker_confirmed':False}]})
        p._cloud_reply('你好',None,threading.Event(),lambda *args:None)
        people=p._last_cloud_metrics['reply_context']['people']
        self.assertEqual(people[0]['name'],'Synthetic A');self.assertFalse(people[0]['speaker_confirmed'])
        p.bind_presence_metadata(lambda:{'text':'','people':people})
        p._cloud_reply('你好',None,threading.Event(),lambda *args:None)
        self.assertEqual(p._last_cloud_metrics['reply_context']['people'],[])

class EndControlTests(unittest.TestCase):
    def events(self):return [chunk(name='end_conversation',args='{"end_'),chunk(args='session":true}',finish='tool_calls')]

    def test_split_control_is_validated_and_ack_is_nonempty(self):
        p=pipeline(Cloud(self.events()))
        answer=p._cloud_reply('今天先聊到这里吧',None,threading.Event(),lambda *args:None)
        self.assertTrue(answer)
        self.assertEqual(p._last_cloud_metrics['conversation_end'],{'requested':True,'source':'reply_llm_tool'})

    def test_invalid_or_incomplete_controls_never_request_exit(self):
        for events in ([chunk(name='end_conversation',args='{"end_session":true}')],
                       [chunk(name='end_conversation',args='{"end_session":"true"}',finish='tool_calls')],
                       [chunk(name='other_tool',args='{"end_session":true}',finish='tool_calls')],
                       [chunk(name='end_conversation',args='x'*257,finish='tool_calls')]):
            p=pipeline(Cloud(events))
            with self.assertRaises(RuntimeError):p._cloud_reply('合成输入',None,threading.Event(),lambda *args:None)
            self.assertFalse(p._last_cloud_metrics['conversation_end']['requested'])

    def test_voice_exit_waits_for_playback_receipt_and_uses_exact_token(self):
        for complete in (False,True):
            p=pipeline(Cloud(self.events()));closed=[];order=[]
            def stage(turn,cancel,name,**kwargs):order.append(name);return True if name=='owner' else complete
            p._wait_voice_stage=stage
            p._end_suggested=lambda result:(order.append('end'),closed.append(result.token))
            p.process('今天先聊到这里吧',source='voice',turn_id='synthetic-turn',session_epoch=7)
            self.assertEqual(len(closed),int(complete))
            if complete:
                self.assertEqual(closed[0].session_epoch,7);self.assertEqual(closed[0].turn_id,'synthetic-turn')
                self.assertLess(order.index('complete'),order.index('end'))

if __name__=='__main__':unittest.main()
