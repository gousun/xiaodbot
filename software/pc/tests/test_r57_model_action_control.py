import json,threading,unittest
from unittest.mock import patch,Mock
from types import SimpleNamespace
from trial_pipeline import TrialPipeline
from model_action_control import prepare,context,emergency_stop
from action_diagnostics import numeric_compact
from app_runtime import AppRuntime

class ModelActionTests(unittest.TestCase):
    def plan(self,mode='hold',target=75):
        return TrialPipeline._expand_compact_action({'posture':mode,'duration_ms':900,'joints':{'head_lift':[[0,90],[900,target]]},'tracks':{}})
    def pipeline(self,action):
        p=TrialPipeline({},action_base_url='http://127.0.0.1:1/v1')
        p._local_action=Mock(return_value=action);p._cloud_reply=lambda *a,**k:'好呀～';p._decide_turn=lambda *a,**k:None
        return p
    def test_model_hold_choice_is_used_even_without_hold_keyword(self):
        p=self.pipeline(self.plan())
        with patch('action_policy.authorize_action',side_effect=AssertionError('legacy gate called')):
            r=p.process('脑袋就这么朝地板待着，我想给你讲一段话。')
        self.assertEqual(r.metrics['action_status'],'ready');self.assertTrue(r.action['hold_head'])
        self.assertEqual(r.action['keyframes'][-1]['joints']['head_lift'],75)
    def test_model_auto_choice_keeps_its_terminal_angle_without_forcing_neutral(self):
        for target in (70,90,110):
            result=prepare(self.plan('auto',target));self.assertNotIn('hold_head',result)
            self.assertEqual(result['keyframes'][-1]['joints']['head_lift'],target)
    def test_model_can_restore_after_paraphrase_despite_existing_hold(self):
        p=self.pipeline(self.plan('auto',90));p._head_hold_active=lambda:True
        with patch('action_policy.prepare_head_posture',side_effect=AssertionError('legacy gate called')):
            r=p.process('够了够了，可以像刚才那样自然地看我啦。')
        self.assertEqual(r.metrics['action_status'],'ready');self.assertNotIn('hold_head',r.action)
    def test_keep_null_decision_is_not_overridden_and_never_uses_decision_model(self):
        p=self.pipeline(None);p._head_hold_active=lambda:True
        p._decider=Mock();r=p.process('我接着讲，你就这样听。')
        self.assertIsNone(r.action);self.assertEqual(r.metrics['action_status'],'no_candidate');p._decider.assert_not_called()
    def test_different_valid_action_is_accepted_without_word_direction_filter(self):
        p=self.pipeline(self.plan('auto',110));r=p.process('低头。')
        self.assertEqual(r.metrics['action_status'],'ready')
        self.assertEqual(r.action['keyframes'][-1]['joints']['head_lift'],110)
    def test_nonfinite_bad_mode_limits_and_moving_hold_remain_rejected(self):
        bad=self.plan();bad.posture_mode='bad'
        with self.assertRaises(ValueError):prepare(bad)
        bad=self.plan();bad['keyframes'][-1]['joints']['head_lift']=130
        with self.assertRaises(ValueError):prepare(bad)
        bad=self.plan();bad['keyframes'][0]['tracks']['linear']=.1
        with self.assertRaises(ValueError):prepare(bad)
        bad=self.plan('auto');bad['keyframes'][-1]['tracks']['linear']=.1
        with self.assertRaises(ValueError):prepare(bad)
    def test_numeric_diagnostics_keep_model_posture_without_prompt_or_credentials(self):
        compact=self.plan().compact_plan;self.assertEqual(numeric_compact(compact)['posture'],'hold')
        self.assertEqual(set(numeric_compact(compact)),{'posture','duration_ms','joints','tracks'})
    def test_robot_feedback_is_converted_to_logical_angles(self):
        link=SimpleNamespace(status=lambda:{'device':{'telemetry':{'head_hold_active':True,'joints':{'head_lift':110,'token':'secret'}}}})
        state=context(link);self.assertEqual(state['logical_joints'],{'head_lift':70});self.assertTrue(state['head_hold_active']);self.assertNotIn('secret',repr(state))
    def test_only_emergency_bypasses_model_in_current_runtime(self):
        self.assertTrue(emergency_stop('急停！'))
        for text in ('取消保持','不用保持了','停下来听我说','解释急停是什么意思'):
            self.assertFalse(emergency_stop(text))
        p=self.pipeline(None);runtime=AppRuntime(p)
        try:
            runtime.submit('取消保持')
            import time
            until=time.monotonic()+2
            while not p._local_action.called and time.monotonic()<until:time.sleep(.01)
            p._local_action.assert_called_once()
        finally:runtime.close()

if __name__=='__main__':unittest.main()
