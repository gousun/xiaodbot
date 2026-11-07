import threading
import time
import unittest
from unittest.mock import Mock
from cloud_action_control import CloudActionController
from device_voice import DeviceVoice
from test_r65_cloud_continuous import Pipeline, Link


class CameraHandoffTests(unittest.TestCase):
    def test_awake_session_can_reserve_cloud_control_before_camera_frame(self):
        p=Pipeline();p.frame=False;link=Link();voice=Mock()
        voice.status.return_value={'voice':{'phase':'observing','session':{'active':True}}}
        c=CloudActionController(p,link,voice=voice,decide=lambda *a,**k:{'state':'completed','reason':'已观察','action':None},interval=.03)
        self.addCleanup(c.close)
        result=c.start('观察','t',lambda:None);self.assertTrue(result['started'])
        self.assertTrue(c.status()['active']);self.assertEqual(link.actions,[])
        p.frame=True
        deadline=time.monotonic()+2
        while c.status()['active'] and time.monotonic()<deadline:time.sleep(.02)
        self.assertEqual(c.status()['state'],'completed')
        voice.bind_continuous_actions.assert_called_once_with(c)
    def test_inactive_wake_session_cannot_reserve_without_camera(self):
        p=Pipeline();p.frame=False;voice=Mock();voice.status.return_value={'voice':{'session':{'active':False}}}
        c=CloudActionController(p,Link(),voice=voice);self.addCleanup(c.close)
        self.assertEqual(c.start('观察','t',lambda:None)['error'],'wake_session_required')
    def test_microphone_yields_without_ending_wake_session(self):
        voice=DeviceVoice.__new__(DeviceVoice);voice._session=Mock();voice._session.is_current.return_value=True
        voice._set=Mock();controller=Mock();controller.status.side_effect=[{'active':True},{'active':False}]
        voice.bind_continuous_actions(controller)
        voice._run_continuous_camera_window(threading.Event(),7,2)
        voice._set.assert_called_once_with(7,'observing');voice._session.invalidate.assert_not_called()
    def test_cancel_or_epoch_change_never_resumes_old_hold(self):
        voice=DeviceVoice.__new__(DeviceVoice);voice._session=Mock();voice._session.is_current.return_value=False;voice._set=Mock()
        voice.bind_continuous_actions(Mock());voice._run_continuous_camera_window(threading.Event(),7,2)
        voice._set.assert_not_called()
        cancelled=threading.Event();cancelled.set();voice._run_continuous_camera_window(cancelled,7,2);voice._set.assert_not_called()
    def test_real_firmware_id_contract_is_enforced_before_queueing(self):
        from device_link import DeviceLink
        from trial_pipeline import TrialPipeline
        from test_r65_cloud_continuous import motion
        link=DeviceLink()
        with link._lock:link._device.update(connected=True,session_id='test')
        scope=link.cloud_action_scope()
        with self.assertRaisesRegex(ValueError,'cloud_action_id_invalid'):
            link.cloud_action_submit(scope,'cloud-action:task:1',TrialPipeline._expand_compact_action(motion()))
        self.assertTrue(link._out.empty())
    def test_camera_is_not_used_until_serial_microphone_yields(self):
        p=Pipeline();link=Link();voice=Mock();voice.status.return_value={'voice':{'phase':'recording','session':{'active':True}}}
        decide=Mock(return_value={'state':'completed','reason':'完成','action':None})
        c=CloudActionController(p,link,voice=voice,decide=decide);self.addCleanup(c.close)
        self.assertTrue(c.start('观察','t',lambda:None)['started']);time.sleep(.1);decide.assert_not_called()
        voice.status.return_value={'voice':{'phase':'observing','session':{'active':True}}}
        deadline=time.monotonic()+2
        while c.status()['active'] and time.monotonic()<deadline:time.sleep(.02)
        self.assertEqual(c.status()['state'],'completed')

if __name__=='__main__':unittest.main()
