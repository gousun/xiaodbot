import threading
import time
import unittest
from types import SimpleNamespace

from device_voice import DeviceVoice
from agent_runtime import AgentRuntime
from host_wiring import HostWiring
from face_enrollment import FaceEnrollment


class CaptureHoldTests(unittest.TestCase):
    def voice(self):
        voice=DeviceVoice.__new__(DeviceVoice)
        voice._lock=threading.RLock();voice._session_epoch=1
        voice._session_link=('esp',2);voice._agent_sessions={'agent':(1,2,('esp',2))}
        voice._session=SimpleNamespace(is_current=lambda epoch:epoch==voice._session_epoch)
        voice._enrollment_capture_hold=None;voice._active_turn=None
        voice._onset_event=threading.Event();voice._device_maybe_busy=False
        voice.phases=[];voice.prompts=[]
        voice._set=lambda generation,phase:voice.phases.append(phase)
        voice._maybe_play_enrollment_prompt=lambda *args:voice.prompts.append('serial_prompt')
        return voice

    def wait_entry(self,voice):
        deadline=time.monotonic()+1
        while voice._enrollment_capture_hold is None and time.monotonic()<deadline:time.sleep(.001)
        self.assertIsNotNone(voice._enrollment_capture_hold)

    def test_capture_owner_must_yield_before_worker_ack_and_prompt_playback(self):
        voice=self.voice();voice._device_maybe_busy=True;answer=[]
        request=threading.Thread(target=lambda:answer.append(voice.acquire_enrollment_capture_hold('agent',2,timeout=1)))
        request.start();self.wait_entry(voice)
        cancel=threading.Event()
        worker=threading.Thread(target=voice._run_enrollment_capture_hold,args=(cancel,3,2,1));worker.start()
        time.sleep(.01)
        self.assertFalse(voice._enrollment_capture_hold['ready'])
        self.assertEqual(voice.prompts,[])
        voice._device_maybe_busy=False
        try:
            request.join(1);self.assertFalse(request.is_alive())
            ok,handle=answer[0];self.assertTrue(ok)
            self.assertFalse(voice.release_enrollment_capture_hold('stale_handle'))
            self.assertIsNotNone(voice._enrollment_capture_hold)
            self.assertTrue(voice.release_enrollment_capture_hold(handle))
        finally:
            cancel.set();worker.join(1);request.join(1)
        self.assertFalse(worker.is_alive());self.assertIsNone(voice._enrollment_capture_hold)

    def test_unacknowledged_pause_fails_closed_and_releases_request(self):
        voice=self.voice()
        result=voice.acquire_enrollment_capture_hold('agent',2,timeout=.01)
        self.assertEqual(result,(False,'capture_pause_failed'))
        self.assertIsNone(voice._enrollment_capture_hold)

    def test_speech_and_old_session_cannot_take_hold(self):
        voice=self.voice();voice._onset_event.set()
        self.assertEqual(voice.acquire_enrollment_capture_hold('agent',2),(False,'user_turn_active'))
        voice._onset_event.clear();voice._session_epoch=2
        self.assertEqual(voice.acquire_enrollment_capture_hold('agent',2),(False,'stale_session'))

    def test_expired_and_rebound_hold_never_acks(self):
        for change in ('expired','rebound'):
            voice=self.voice();answer=[]
            request=threading.Thread(target=lambda:answer.append(voice.acquire_enrollment_capture_hold('agent',2,timeout=1)))
            request.start();self.wait_entry(voice)
            entry=voice._enrollment_capture_hold
            if change=='expired':entry['deadline']=time.monotonic()-1
            else:voice._agent_sessions.clear()
            self.assertIsNone(voice._capture_hold_for(1,2))
            request.join(1);self.assertFalse(request.is_alive())
            self.assertFalse(answer[0][0]);self.assertFalse(entry['ready'])

    def test_host_pause_failure_never_constructs_or_registers_enrollment(self):
        factories=[]
        runtime=AgentRuntime(enrollment_factory=lambda *a,**k:factories.append(1))
        runtime.start_session(epoch=1,connection_generation=2,token='agent')
        voice=SimpleNamespace(user_turn_active=lambda:False,speech_onset_active=lambda:False,
            acquire_enrollment_capture_hold=lambda *a:(False,'capture_pause_failed'))
        wiring=HostWiring(runtime=runtime,voice=voice)
        wiring.set_face_registry(SimpleNamespace(management_persons=lambda:[]))
        result=wiring.request_enrollment('ui',name='Owner',role='owner')
        self.assertEqual(result['reason'],'capture_pause_failed');self.assertEqual(factories,[])
        self.assertIsNone(runtime.status()['enrollment'])
        self.assertFalse(wiring._enrollment_hold_preparing)

    def test_host_wake_required_never_blindly_opens_capture(self):
        runtime=AgentRuntime()
        voice=SimpleNamespace(user_turn_active=lambda:False,speech_onset_active=lambda:False)
        wiring=HostWiring(runtime=runtime,voice=voice)
        wiring.set_face_registry(SimpleNamespace(management_persons=lambda:[]))
        self.assertEqual(wiring.request_enrollment('ui',name='Owner',role='owner')['reason'],'wake_required')

    def test_host_holds_before_head_acquire_and_releases_on_cancel(self):
        trace=[]
        head=SimpleNamespace(acquire=lambda **kw:trace.append('head_acquire'),
            release=lambda **kw:trace.append('head_release'))
        def factory(binding,head_port,voice,frames,**kw):
            trace.append('factory')
            return FaceEnrollment(None,head,None,None,registration_details=kw['registration_details'])
        runtime=AgentRuntime(enrollment_factory=factory)
        runtime.start_session(epoch=1,connection_generation=2,token='agent')
        def acquire(*args):trace.append('pause_ready');return True,'hold-1'
        voice=SimpleNamespace(user_turn_active=lambda:False,speech_onset_active=lambda:False,
            acquire_enrollment_capture_hold=acquire,
            release_enrollment_capture_hold=lambda handle:trace.append(('resume',handle)))
        wiring=HostWiring(runtime=runtime,voice=voice)
        wiring.set_face_registry(SimpleNamespace(management_persons=lambda:[]))
        self.assertTrue(wiring.request_enrollment('ui',name='Owner',role='owner')['started'])
        runtime.tick();runtime.tick()
        self.assertEqual(trace[:3],['pause_ready','factory','head_acquire'])
        runtime.cancel_enrollment()
        wiring._session_state=lambda:{};wiring._sync_session=lambda state:{}
        wiring._maybe_refresh_person_profile=lambda:{}
        wiring.poll()
        self.assertEqual(trace[-1],('resume','hold-1'))
        self.assertIsNone(wiring._enrollment_audio_hold)


if __name__=='__main__':unittest.main()
