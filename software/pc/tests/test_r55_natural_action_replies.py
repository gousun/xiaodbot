import threading
import unittest
from conversation_agent import ConversationAgent,_internal_action_state
from trial_pipeline import TrialPipeline
from tests import test_r53_conversation_agent as fixtures

class NaturalActionReplyTests(unittest.TestCase):
    def test_user_examples_are_repaired_without_reading_diagnostics(self):
        for text,bad in [('低头。','这次低头没被授权执行，所以还没低下去哦。'),
            ('低头。','低头这个动作我这边没排上计划，所以还没低下去哦。'),
            ('往前走一点。','往前走的动作已经准备好啦，就等执行层动起来。')]:
            harness=fixtures.ConversationTests();harness.setUp()
            try:
                result=harness.run_agent(text,[fixtures.finish(bad),fixtures.finish('好呀～')])
                self.assertEqual(result,'好呀～')
                self.assertEqual(harness.outcomes()[0]['error'],'internal_action_state_not_for_speech')
                self.assertEqual([e[1]['text'] for e in harness.events if e[0]=='reply.delta'],['好呀～'])
            finally:harness.tearDown()
    def test_tool_failure_still_stays_in_tool_results(self):
        harness=fixtures.ConversationTests();harness.setUp()
        try:
            result=harness.run_agent('低头。',[fixtures.call('request_action'),fixtures.finish('好呀，我试试～')],
                action_feedback=lambda wait:{'ok':True,'status':'rejected_authorization','completed':False})
            self.assertEqual(result,'好呀，我试试～')
            self.assertEqual(harness.outcomes()[0]['status'],'rejected_authorization')
        finally:harness.tearDown()
    def test_completed_action_is_not_narrated_either(self):
        harness=fixtures.ConversationTests();harness.setUp()
        try:
            result=harness.run_agent('低头。',[fixtures.finish('已完成低头动作。'),fixtures.finish('好呀～')],
                action_feedback=lambda wait:{'completed':True})
            self.assertEqual(result,'好呀～')
            self.assertEqual(harness.outcomes()[0]['error'],'internal_action_state_not_for_speech')
        finally:harness.tearDown()
    def test_repeated_internal_status_exhaustion_uses_natural_fallback(self):
        harness=fixtures.ConversationTests();harness.setUp()
        try:
            result=harness.run_agent('低头。',[fixtures.finish('动作正在准备。')]*6)
            self.assertFalse(_internal_action_state(result,'低头。'))
            self.assertTrue(harness.pipeline._last_cloud_metrics['agent_tools']['partial'])
        finally:harness.tearDown()
    def test_non_action_information_and_success_receipts_are_unchanged(self):
        self.assertFalse(_internal_action_state('明天的计划是去公园。','明天有什么安排？'))
        self.assertIsNotNone(ConversationAgent._arguments('finish','{"reply":"已取消提醒。","end_session":false}'))
    def test_program_does_not_append_failed_action_state_to_reply_or_speech(self):
        def timeout(*args):raise TimeoutError()
        def failed(*args):raise RuntimeError('synthetic failure')
        wrong_channel=TrialPipeline._expand_compact_action({'duration_ms':800,
            'joints':{'head_yaw':[[0,90],[400,100],[800,90]]},'tracks':{}})
        for source in ('text','voice'):
            for planner,expected in [(lambda *a:None,'no_candidate'),(timeout,'timeout'),(failed,'failed'),
                    (lambda *a:{'loop':False},'rejected_schema'),
                    (lambda *a:wrong_channel,'ready')]:
                with self.subTest(source=source,status=expected):
                    p=TrialPipeline({},action_base_url='http://127.0.0.1:1/v1')
                    p._local_action=planner;p._cloud_reply=lambda *a,**k:'好呀～'
                    p._wait_voice_stage=lambda *a,**k:True
                    events=[]
                    result=p.process('低头。',source=source,turn_id='synthetic-natural',emit=lambda *e:events.append(e))
                    self.assertEqual(result.reply_text,'好呀～')
                    self.assertEqual(result.metrics['action_status'],expected)
                    self.assertEqual(p._history[-1]['content'],'好呀～')
                    if source=='voice':self.assertEqual(next(d['reply_text'] for n,d in events if n=='reply.speech_ready'),'好呀～')
                    self.assertTrue(any(n=='action.complete' for n,d in events))
    def test_prompt_keeps_diagnostics_out_of_speech(self):
        p=TrialPipeline({},action_base_url='http://127.0.0.1:1/v1')
        self.assertIn('不播报具体执行状态',p._compose_system())

if __name__=='__main__':unittest.main()
