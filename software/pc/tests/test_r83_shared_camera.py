import threading,time,unittest
from types import SimpleNamespace
from collections import deque
from face_presence import FacePresence,FaceObservation,FrameObservation
from agent_runtime import AgentRuntime
from camera_audio_policy import voice_allows_camera
from cloud_action_control import CloudActionController,FRAME_INTERVAL_SEC
from trial_pipeline import TrialPipeline
from test_trial_pipeline import _Link,_SessionVoice,_Frame

class SharedCameraTests(unittest.TestCase):
 def setUp(self):
  self.now=100.;self.p=FacePresence(now_fn=lambda:self.now);self.p.start_session('one',1);self.seq=0
 def feed(self,*ids,age=0):
  self.seq+=1;return self.p.submit(FrameObservation(self.seq,self.now-age,1,tuple(FaceObservation(x,x) for x in ids)),'one')
 def ids(self):return self.p.snapshot_recent_context('one')['context']['confirmed_person_ids']
 def test_one_match_survives_empty_frames_but_expires_after_five_seconds(self):
  self.feed('A');self.now=101;self.feed();self.assertEqual(self.ids(),['A'])
  self.assertEqual(self.p.snapshot_context('one')['context']['confirmed_person_ids'],[])
  self.now=105;self.assertEqual(self.ids(),['A']);self.now=105.001;self.assertEqual(self.ids(),[])
 def test_latest_known_person_immediately_replaces_old(self):
  self.feed('A');self.now+=.5;self.feed('B');self.assertEqual(self.ids(),['B'])
 def test_unknown_replacement_clears_old_identity(self):
  self.feed('A');self.feed(None);self.assertEqual(self.ids(),[])
 def test_expiration_uses_capture_time_not_processing_time(self):
  self.feed('A',age=1.5);self.now=103.501;self.assertEqual(self.ids(),[])
 def test_duplicate_and_stale_frames_do_not_refresh_window(self):
  self.feed('A');self.now=104;self.p.submit(FrameObservation(1,104,1,(FaceObservation('B','B'),)),'one')
  self.feed('B',age=3);self.assertEqual(self.ids(),['A']);self.now=105.001;self.assertEqual(self.ids(),[])
 def test_wrong_connection_session_and_session_end_cannot_leak_identity(self):
  self.feed('A');self.assertEqual(self.p.snapshot_recent_context('wrong')['status'],'session_mismatch')
  self.p.submit(FrameObservation(2,100,2,(FaceObservation('B','B'),)),'one');self.assertEqual(self.ids(),['A'])
  self.p.end_session('one');self.p.start_session('two',2);self.assertEqual(self.p.snapshot_recent_context('two')['context']['confirmed_person_ids'],[])
 def test_prompt_region_uses_latest_five_second_match_without_speaker_grant(self):
  self.feed('A');self.now=101;self.feed()
  runtime=SimpleNamespace(_lock=threading.RLock(),_binding=SimpleNamespace(token='one'),_presence=self.p)
  region=AgentRuntime.presence_region(runtime);self.assertEqual(region['person_ids'],['A']);self.assertIn('最近5秒',region['text'])
  self.assertEqual(self.p.snapshot_recent_context('one')['context']['speaker'],'unknown')
 def test_playback_blocks_even_when_concurrent_but_capture_busy_does_not(self):
  self.assertTrue(voice_allows_camera({'phase':'recording','device_playback_busy':True},True))
  self.assertFalse(voice_allows_camera({'phase':'playing','device_playback_busy':False},True))
  self.assertFalse(voice_allows_camera({'phase':'idle','device_playback_busy':True},True))
 def test_normal_dialogue_and_cloud_sampler_share_same_latest_frame(self):
  pipeline=TrialPipeline({},action_base_url='http://127.0.0.1:8081/v1');voice=_SessionVoice();pipeline.bind_sources(device_link=_Link(),camera=None,voice=voice);pipeline.bind_session_epoch_provider(voice.current_session_epoch)
  frame=_Frame();frame.fetched_at=time.monotonic();pipeline.on_frame(frame)
  normal,meta=pipeline.vision_snapshot();self.assertIs(normal,frame)
  controller=CloudActionController(pipeline,None);self.assertEqual(FRAME_INTERVAL_SEC,.5)
  task={'cancel':threading.Event(),'last_frame':None,'frames':deque(maxlen=8),'frames_sampled':0};controller._guard=lambda t:None
  original=task['cancel'].wait
  def stop_after_sample(interval):self.assertEqual(interval,.5);task['cancel'].set();return True
  task['cancel'].wait=stop_after_sample;controller._sample(task)
  self.assertEqual(task['frames_sampled'],1);self.assertEqual(task['frames'][0][1],frame.jpeg)

class PlaybackPauseTests(unittest.TestCase):
 def camera(self, concurrent=True):
  from test_r80_camera_audio import ConcurrentTests
  helper=ConcurrentTests();link=helper.link(concurrent)
  from device_camera import DeviceCamera
  from test_device_camera import WakeSessionVoice
  from unittest.mock import Mock
  c=DeviceCamera(link,WakeSessionVoice(True,'playing',playback_busy=True),require_wake_session=True)
  self.addCleanup(c.close);_,_,conn,identity=c._gate();c._identity=identity;c._desired=True;c._remote_active=True;c._remote_may_be_active=True;c._stop_with_connection=Mock()
  return c,conn,identity
 def test_playback_pause_is_local_and_keeps_remote_for_automatic_resume(self):
  c,conn,identity=self.camera();c._pause('voice',conn,identity)
  c._stop_with_connection.assert_not_called();self.assertEqual(c._phase,'paused');self.assertTrue(c._remote_active);self.assertFalse(c._pause_stop_sent)
 def test_manual_or_maintenance_after_voice_pause_still_stops_device(self):
  c,conn,identity=self.camera();c._pause('voice',conn,identity);c._pause('maintenance',conn,identity);c._stop_with_connection.assert_called_once()
 def test_legacy_firmware_retains_remote_voice_pause(self):
  c,conn,identity=self.camera(False);c._pause('voice',conn,identity);c._stop_with_connection.assert_called_once()

 def test_standby_camera_polling_yields_to_audio_playback(self):
  from unittest.mock import Mock
  c,conn,identity=self.camera();c._desired=False;c._get_remote_status=Mock()
  c._refresh_standby_status();c._get_remote_status.assert_not_called()
