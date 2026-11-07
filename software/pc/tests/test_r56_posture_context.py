import copy,json,threading,unittest
from types import SimpleNamespace
from unittest.mock import Mock
import action_policy
from trial_pipeline import TrialPipeline
from device_voice import DeviceVoice

class PostureContextTests(unittest.TestCase):
    def candidate(self):
        return TrialPipeline._expand_compact_action({'duration_ms':1000,'joints':{'head_lift':[[0,90],[500,70],[1000,90]]},'tracks':{}})
    def test_explicit_hold_retains_generated_lowered_target_without_mutating_candidate(self):
        original=self.candidate();before=copy.deepcopy(original)
        allowed,_=action_policy.authorize_action('保持低头。',original,expressive_actions_enabled=True)
        self.assertIsNotNone(allowed)
        result=action_policy.prepare_head_posture('保持低头。',allowed)
        self.assertTrue(result['hold_head']);self.assertEqual(result['keyframes'][-1]['joints']['head_lift'],70)
        self.assertEqual(original,before)
        self.assertTrue(all(set(f['joints'])=={'head_lift'} and not any(f['tracks'].values()) for f in result['keyframes']))
    def test_two_point_explicit_head_target_is_not_erased_by_expressive_neutral_tail(self):
        candidate=TrialPipeline._expand_compact_action({'duration_ms':900,'joints':{'head_lift':[[0,90],[900,70]]},'tracks':{}})
        allowed,_=action_policy.authorize_action('保持低头',candidate,expressive_actions_enabled=True)
        self.assertEqual(allowed['keyframes'][-1]['joints']['head_lift'],70)
    def test_quotes_negation_questions_and_timed_holds_do_not_grant_indefinite_hold(self):
        for text in ('不要保持低头','他说保持低头','翻译“保持低头”','保持低头是什么意思？','保持低头5秒'):
            self.assertFalse(action_policy.head_hold_requested(text),text)
        self.assertTrue(action_policy.head_hold_requested('请一直低头。'))
    def test_existing_hold_blocks_autonomous_pitch_but_allows_explicit_replacement(self):
        with self.assertRaisesRegex(ValueError,'held_head_overridden'):
            action_policy.prepare_head_posture('谢谢你。',self.candidate(),holding=True)
        self.assertIs(action_policy.prepare_head_posture('抬头。',self.candidate(),holding=True).__class__,self.candidate().__class__)
    def test_hold_rejects_tracks_extra_channels_and_extreme_angles(self):
        for field in ('tracks','arms','angle'):
            candidate=self.candidate()
            if field=='tracks':candidate['keyframes'][1]['tracks']['linear']=.1
            if field=='arms':candidate['keyframes'][0]['joints']['left_arm_lift']=90
            if field=='angle':candidate['keyframes'][1]['joints']['head_lift']=20
            with self.assertRaises(ValueError):action_policy.prepare_head_posture('保持低头',candidate)
    def test_release_is_explicit_stop_and_quoted_release_is_not(self):
        for text in ('取消保持','解除低头保持','不用保持了'):
            self.assertTrue(action_policy.is_stop_request(text),text)
        self.assertFalse(action_policy.is_stop_request('他说取消保持'))
    def test_local_model_cannot_inject_transport_hold_flag(self):
        with self.assertRaises(ValueError):
            TrialPipeline._expand_compact_action({'duration_ms':1000,'joints':{},'tracks':{},'hold_head':True})
    def voice(self):
        v=DeviceVoice.__new__(DeviceVoice);v._lock=threading.RLock();v._session_epoch=1;v.runtime=None
        return v
    def test_proactive_history_keeps_multiple_questions_and_playback_states(self):
        v=self.voice();one={'text':'你今天开心吗？','session_epoch':1};two={'text':'你明天有什么安排？','session_epoch':1}
        v._record_proactive_status(one,'queued');v._record_proactive_status(one,'played')
        v._record_proactive_status(two,'failed')
        context=v.proactive_context()
        self.assertIn('已完整播放：你今天开心吗？',context)
        self.assertIn('未确认用户听到（failed）：你明天有什么安排？',context)
        self.assertEqual(context.count('你今天开心吗？'),1)
    def test_proactive_context_is_bounded_and_never_crosses_session(self):
        v=self.voice()
        for n in range(25):v._record_proactive_status({'text':str(n)+'测试'*400,'session_epoch':1},'played')
        self.assertLessEqual(len(v.proactive_context()),6000);self.assertEqual(len(v._proactive_history),20)
        v._session_epoch=2;self.assertEqual(v.proactive_context(),'')
        v._session_epoch=None;self.assertEqual(v.proactive_context(),'')
    def test_main_and_observation_prompts_include_questions_and_anti_repeat_rules(self):
        v=self.voice();v._record_proactive_status({'text':'你住在宿舍吗？','session_epoch':1},'played')
        p=TrialPipeline({'llm':{'model':'synthetic'}},action_base_url='http://127.0.0.1:1/v1');p.bind_sources(voice=v)
        p._remember_turn('我在宿舍。','你明天有课吗？')
        self.assertIn('你住在宿舍吗？',p._compose_system());self.assertIn('已经问过的问题不要再问',p._compose_system())
        calls=[]
        def create(**kw):
            calls.append(kw)
            return iter([SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content='{"speak":false,"text":""}'),finish_reason='stop')])])
        p._cloud_client=SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        self.assertEqual(p.observe_frame(b'synthetic jpeg'),{'speak':False,'text':''})
        request=calls[0]['messages'];system=request[0]['content']
        self.assertIn('你住在宿舍吗？',system);self.assertIn('问过的问题不要再问',system)
        self.assertTrue(any(m.get('content')=='你明天有课吗？' for m in request))

if __name__=='__main__':unittest.main()
