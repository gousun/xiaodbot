import unittest
from action_policy import authorize_action
from trial_pipeline import TrialApiRouter


class EmotionTests(unittest.TestCase):
    def action(self):
        return {'name':'synthetic','duration_ms':2400,'loop':False,'keyframes':[
            {'t':0,'joints':{},'tracks':{'linear':0,'turn':0}},
            {'t':1200,'joints':{},'tracks':{'linear':.6,'turn':0}},
            {'t':2400,'joints':{},'tracks':{'linear':0,'turn':0}}]}
    def test_emotion_motion_is_bounded_and_stops(self):
        a,reason=authorize_action('今天我很开心！',self.action(),expressive_actions_enabled=True)
        self.assertIsNotNone(a,reason)
        self.assertLessEqual(a['duration_ms'],800)
        self.assertTrue(all(abs(f['tracks']['linear'])<=.15 and f['tracks']['turn']==0 for f in a['keyframes']))
        self.assertEqual(a['keyframes'][-1]['tracks']['linear'],0)
    def test_unrelated_and_negative_or_stop_cannot_move(self):
        for text in ('介绍一下月球','开心，但不要移动','我很开心，实际不要动作','别动'):
            self.assertIsNone(authorize_action(text,self.action(),expressive_actions_enabled=True)[0])
        self.assertIsNone(authorize_action('我很开心',self.action(),expressive_actions_enabled=False)[0])
    def test_volume_endpoint_is_reachable_in_trial_router(self):
        from unittest.mock import patch
        with patch('ui_server.ApiRouter.handle',return_value=(200,{'ok':True,'volume':55})) as handle:
            status,_=TrialApiRouter().handle('POST','/api/device/voice/volume',{},b'{"volume":55}',{})
        self.assertEqual(status,200)
        handle.assert_called_once()
