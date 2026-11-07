import json,threading,time,unittest
from unittest.mock import Mock
from conversation_agent import ConversationAgent
from trial_pipeline import TrialPipeline
from cloud_action_control import CloudActionController
from test_r65_cloud_continuous import Pipeline,Link,motion


def call(name,args,ident):
    return {'id':ident,'type':'function','function':{'name':name,'arguments':json.dumps(args)}}


class ObservationToolTests(unittest.TestCase):
    def agent_run(self,text,control):
        index=0
        def complete(messages,tools,**kwargs):
            nonlocal index
            self.tools={t['function']['name'] for t in tools};index+=1
            return {'tool_calls':[call('start_continuous_observation',{},'start')] if index==1 and control is not None else [call('finish',{'reply':'好呀。','end_session':False},'finish')]}
        p=TrialPipeline({},action_base_url='http://127.0.0.1:1/v1');agent=ConversationAgent(complete=complete)
        agent.reply(p,text,None,threading.Event(),lambda *a:None,action_control=control)
    def test_tool_dispatches_observation_operation(self):
        control=Mock(return_value={'ok':True,'started':True,'mode':'observation'})
        self.agent_run('连续看看周围，必要时抬头调整视角。',control)
        control.assert_called_once_with('observe');self.assertIn('start_continuous_observation',self.tools)
    def test_tool_is_omitted_without_control_backend(self):
        self.agent_run('你好。',None);self.assertNotIn('start_continuous_observation',self.tools)
    def test_quote_cannot_start_mode(self):
        control=Mock();self.agent_run('把“连续观察并抬头”翻译成英文，不要执行。',control);control.assert_not_called()
    def test_observation_can_send_an_action_and_complete(self):
        p=Pipeline();link=Link();decisions=iter([
            {'state':'continue','reason':'调整观察方向','action':motion()},
            {'state':'completed','reason':'观察结束','action':None}])
        messages=[]
        def decide(m,**kwargs):messages.append(m);return next(decisions)
        c=CloudActionController(p,link,decide=decide,interval=.03);self.addCleanup(c.close)
        self.assertEqual(c.start('观察并调整方向','t',lambda:None,mode='observation')['mode'],'observation')
        deadline=time.monotonic()+2
        while c.status()['active'] and time.monotonic()<deadline:time.sleep(.01)
        self.assertEqual(c.status()['state'],'completed');self.assertEqual(c.status()['mode'],'observation')
        self.assertEqual(len(link.actions),1);self.assertEqual(c.status()['actions_completed'],1)
        payload=json.loads(messages[0][-1]['content'][0]['text']);self.assertEqual(payload['mode'],'observation')
    def test_pipeline_observation_suppresses_local_plan(self):
        p=TrialPipeline({},action_base_url='http://127.0.0.1:1/v1');p._local_action=Mock(return_value=TrialPipeline._expand_compact_action(motion()))
        p._continuous_actions=Mock();p._continuous_actions.status.return_value={'active':False}
        p._continuous_actions.start.return_value={'ok':True,'started':True,'mode':'observation'}
        def reply(*a,action_control=None,**k):action_control('observe');return '我看一看。'
        p._cloud_reply=reply;r=p.process('进入连续观察',turn_id='observation')
        self.assertIsNone(r.action);self.assertEqual(p._continuous_actions.start.call_args.kwargs,{'mode':'observation'})
    def test_invalid_mode_is_rejected(self):
        c=CloudActionController(Pipeline(),Link());self.addCleanup(c.close);claim=Mock()
        self.assertFalse(c.start('观察','t',claim,mode='unknown')['ok']);claim.assert_not_called()

if __name__=='__main__':unittest.main()
