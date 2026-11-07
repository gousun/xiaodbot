import unittest
from unittest.mock import patch
from voice_session import VoiceSession

class IdleTimeoutTests(unittest.TestCase):
    def setUp(self):
        self.now=1000.0
        self.clock=patch('voice_session.time.monotonic',side_effect=lambda:self.now);self.clock.start();self.addCleanup(self.clock.stop)
        self.session=VoiceSession(mode='continuous',capture_window_seconds=15)
        self.epoch=self.session.activate()
    def test_exact_two_minutes_exits_and_new_wake_works(self):
        self.now+=119.999;self.assertTrue(self.session.is_current(self.epoch))
        self.now+=.001;self.assertFalse(self.session.is_current(self.epoch))
        self.assertEqual(self.session.status()['reason'],'idle_timeout')
        fresh=self.session.activate();self.assertGreater(fresh,self.epoch);self.assertTrue(self.session.is_current(fresh))
    def test_repeated_silent_captures_do_not_renew_idle(self):
        for _ in range(8):
            self.assertEqual(self.session.begin_capture(),15)
            self.now+=15;self.session.release_capture(self.epoch)
        self.assertFalse(self.session.status()['active'])
    def test_last_capture_is_clipped_to_idle_budget(self):
        self.now+=118
        self.assertEqual(self.session.begin_capture(),2)
        self.now+=2;self.session.release_capture(self.epoch)
        self.assertFalse(self.session.status()['active'])
    def test_reply_can_finish_after_deadline_then_rearms_idle(self):
        self.now+=110;self.assertTrue(self.session.begin_turn())
        self.now+=200;self.assertTrue(self.session.is_current(self.epoch))
        self.assertTrue(self.session.played(self.epoch))
        self.now+=119;self.assertTrue(self.session.is_current(self.epoch))
        self.now+=1;self.assertFalse(self.session.is_current(self.epoch))
    def test_empty_asr_does_not_count_as_conversation(self):
        self.now+=115;self.session.begin_turn()
        self.now+=10;self.session.release_turn(self.epoch)
        self.assertFalse(self.session.status()['active'])
    def test_continuous_task_holds_idle_then_starts_fresh_countdown(self):
        self.session.hold_idle(self.epoch,True);self.now+=600
        self.assertTrue(self.session.is_current(self.epoch))
        self.session.hold_idle(self.epoch,False);self.now+=119
        self.assertTrue(self.session.is_current(self.epoch));self.now+=1
        self.assertFalse(self.session.is_current(self.epoch))
    def test_stale_callbacks_cannot_renew_new_session(self):
        fresh=self.session.activate();self.now+=119
        self.assertFalse(self.session.played(self.epoch));self.assertFalse(self.session.hold_idle(self.epoch,False))
        self.now+=1;self.assertFalse(self.session.is_current(fresh))
    def test_status_polling_and_remaining_do_not_extend_idle(self):
        for _ in range(120):
            self.session.status();self.session.remaining();self.now+=1
        self.assertFalse(self.session.status()['active'])
    def test_bounded_mode_remains_unchanged(self):
        bounded=VoiceSession(30,mode='bounded');epoch=bounded.activate();self.now+=30
        self.assertFalse(bounded.is_current(epoch));self.assertEqual(bounded.status()['reason'],'timeout')
    def test_voice_worker_exits_silence_normally_without_asr_or_error(self):
        from test_r62_empty_asr_resume import EmptyAsrTests
        fixture=EmptyAsrTests();fixture.setUp()
        calls=[]
        def silent_capture(cancel,link,generation,epoch,task):
            budget=fixture.voice._session.begin_capture();calls.append(budget)
            self.now+=budget;fixture.voice._session.release_capture(epoch)
            return None
        fixture.voice._capture_auto_transcribing=silent_capture
        fixture.voice._do_task(fixture.task)
        self.assertEqual(sum(calls),120)
        self.assertEqual(fixture.voice._session.status()['reason'],'idle_timeout')
        self.assertEqual(fixture.voice.status()['voice']['phase'],'done')
        self.assertIsNone(fixture.voice.status()['voice']['error'])
        fixture.voice.runtime.submit.assert_not_called()

if __name__=='__main__':unittest.main()
