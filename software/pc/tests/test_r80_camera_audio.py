import json,unittest
from types import SimpleNamespace
from unittest.mock import Mock
from camera_audio_policy import supports_concurrent
from device_camera import DeviceCamera
from test_device_camera import FakeLink,WakeSessionVoice
from test_wake_rtc_session import _Link,_Voice,_Camera,_Receiver,_Pipeline
from wake_rtc_session import WakeRtcSessionCoordinator
from device_ota import DeviceOta

class ConcurrentTests(unittest.TestCase):
 def link(self,concurrent=True):
  link=FakeLink();link.status=lambda:{'device':{'capabilities':['camera','camera_audio_concurrent'] if concurrent else ['camera']}}
  return link
 def camera(self,link,phase='recording',active=True):
  camera=DeviceCamera(link,WakeSessionVoice(active,phase,playback_busy=phase=='playing'),require_wake_session=True)
  self.addCleanup(camera.close);return camera
 def test_new_firmware_samples_during_record_but_never_playback(self):
  for phase in ('recording','synthesizing'):
   camera=self.camera(self.link(),phase)
   self.assertTrue(camera._gate()[0]);self.assertEqual(camera.status()['fps'],2)
 def test_playback_is_exclusive_even_with_concurrent_firmware(self):
  camera=self.camera(self.link(),'playing');self.assertEqual(camera._gate()[1],'voice')
 def test_legacy_firmware_keeps_audio_priority(self):
  camera=self.camera(self.link(False));self.assertFalse(camera._gate()[0]);self.assertEqual(camera.status()['fps'],2)
 def test_no_wake_and_maintenance_cannot_be_bypassed_by_capability(self):
  link=self.link();camera=self.camera(link,active=False);self.assertEqual(camera._gate()[1],'wake_required')
  link.allowed=False;link.reason='maintenance';self.assertEqual(camera._gate()[1],'maintenance')
 def test_wake_coordinator_starts_camera_while_recording_with_new_firmware(self):
  events=[];link=_Link();link.status=lambda:{'device':{'capabilities':['camera_rtc','wake_word','camera_audio_concurrent']}}
  coordinator=WakeRtcSessionCoordinator(_Voice(active=True,phase='recording'),link,_Camera(events),_Receiver(events),_Pipeline(events))
  coordinator._tick();self.assertIn('camera_start',events)
 def test_unknown_link_fails_closed(self):
  self.assertFalse(supports_concurrent(SimpleNamespace(status=lambda:None)))
 def test_ota_check_does_not_start_maintenance(self):
  link=Mock();link.ota_connection.return_value={'token':'fixture'};link.status.return_value={'device':{'capabilities':['ota']}}
  ota=DeviceOta(link);ota._get_info=Mock(return_value={'ok':True,'project_name':'fixture','ota_supported':True})
  self.assertEqual(ota.check()[0],200);link.ota_maintenance_guard.assert_not_called()

if __name__=='__main__':unittest.main()

class OtaStatusRoutingTests(unittest.TestCase):
    def test_production_status_overrides_legacy_disabled_route(self):
        from final_api import FinalApiRouter
        class Ota:
            def status(self): return {'ok':True,'phase':'done','supported':True}
        code,data=FinalApiRouter().handle('GET','/api/device/ota/status',{},None,{'device_ota':Ota()})
        self.assertEqual(code,200)
        self.assertEqual(data['phase'],'done')
