import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock
from device_voice import DeviceVoice, VoiceError


class Link:
    generation = 7
    token = 'test-session'

    def status(self):
        return {'device': {'connected': True, 'capabilities': ['voice', 'auto_capture', 'wake_word'],
                           'session_id': self.token}, 'manual': {'enabled': False},
                'maintenance': {'active': False}}

    def ota_connection(self):
        return {'ip': '192.168.1.99', 'token': self.token, 'connection_generation': self.generation}


class EmptyAsrTests(unittest.TestCase):
    def setUp(self):
        self.link = Link()
        self.voice = DeviceVoice(self.link, Mock(), {'speech': {'conversation': {'session_mode': 'continuous'}}})
        self.addCleanup(self.voice.close)
        self.voice._available = lambda mode: (True, '')
        self.tasks = []
        self.voice._enqueue = lambda task: (self.tasks.append(task), (200, {'ok': True}))[1]
        self.voice._endpoint_detector = SimpleNamespace(status=lambda: {'enabled': True, 'ready': True})
        self.voice.on_device_request('wake', 'wake', local_cancel_requested=False)
        self.task = self.tasks[0]
        epoch = self.voice._session.activate()
        self.voice._session_epoch = epoch
        self.voice._session_link = (self.link.token, self.link.generation)
        self.task.update(generation=self.voice._generation, cancel=threading.Event(), job_id='synthetic', session_epoch=epoch)
        self.voice._cancel = self.task['cancel']
        self.voice._run_enrollment_capture_hold = Mock()
        self.voice._maybe_play_enrollment_prompt = Mock()
        self.voice._run_idle_gap = Mock()
        self.voice._maybe_play_proactive = Mock()
        self.voice._wait_for_action_handoff = Mock(return_value='no_pending')
        self.voice._wait_reply_result = Mock(return_value=('收到', 'buffered'))
        self.voice._stream_play = Mock()
        self.voice._stop_device_confirmed = Mock(return_value=True)

    def capture(self, task, number):
        task['capture_meta'] = {'capture_id': 'capture-' + str(number), 'capture_bytes': 2}
        self.voice._session.begin_turn()
        return b'\0\0'

    def test_empty_result_returns_to_capture_without_a_runtime_turn(self):
        self.voice.asr = Mock(spec=[], return_value='  ')
        observed = []
        def capture(cancel, link_generation, generation, epoch, task):
            if not observed:
                observed.append(None)
                return self.capture(task, 1)
            observed.append(self.voice._session.status())
            self.voice._session.invalidate('test_finished')
            return None
        self.voice._capture_auto_transcribing = capture
        self.voice._do_task(self.task)
        self.assertTrue(observed[1]['active'])
        self.assertFalse(observed[1]['turn_active'])
        self.voice.runtime.submit.assert_not_called()
        history = self.voice.status()['voice']['history']
        self.assertTrue(any(h.get('capture_reason') == 'asr_empty' and h.get('recoverable') for h in history))
        self.assertIsNone(self.voice.status()['voice']['error'])

    def test_repeated_empty_results_then_valid_speech_still_reach_runtime(self):
        self.voice.asr = Mock(spec=[], side_effect=['', ' ', '你好'])
        self.voice.runtime.submit.return_value = 'turn-valid'
        captured = []
        def capture(cancel, link_generation, generation, epoch, task):
            captured.append(self.voice._session.status()['active'])
            if len(captured) == 4:
                self.voice._session.invalidate('test_finished')
                return None
            return self.capture(task, len(captured))
        self.voice._capture_auto_transcribing = capture
        self.voice._do_task(self.task)
        self.assertEqual(captured, [True] * 4)
        self.voice.runtime.submit.assert_called_once_with('你好', source='voice')
        self.assertEqual(sum(h.get('capture_reason') == 'asr_empty'
                             for h in self.voice.status()['voice']['history']), 2)

    def test_asr_service_failure_still_ends_failed_session(self):
        self.voice.asr = Mock(spec=[], side_effect=VoiceError('provider failed'))
        self.voice._capture_auto_transcribing = lambda *args: self.capture(args[-1], 1)
        self.voice._do_task(self.task)
        self.assertFalse(self.voice._session.status()['active'])
        self.assertEqual(self.voice._session.status()['reason'], 'turn_failed')
        self.assertEqual(self.voice.status()['voice']['phase'], 'error')

    def test_user_stop_during_empty_result_does_not_restart_capture(self):
        def asr(*args, **kwargs):
            self.task['cancel'].set()
            return ''
        self.voice.asr = asr
        self.voice._capture_auto_transcribing = Mock(side_effect=lambda *args: self.capture(args[-1], 1))
        self.voice._do_task(self.task)
        self.voice._capture_auto_transcribing.assert_called_once()
        self.assertEqual(self.voice.status()['voice']['phase'], 'cancelled')

    def test_new_epoch_is_not_replaced_or_resumed_by_old_empty_result(self):
        def asr(*args, **kwargs):
            self.new_epoch = self.voice._session.activate()
            return ''
        self.voice.asr = asr
        self.voice._capture_auto_transcribing = Mock(side_effect=lambda *args: self.capture(args[-1], 1))
        self.voice._do_task(self.task)
        self.voice._capture_auto_transcribing.assert_called_once()
        self.assertTrue(self.voice._session.is_current(self.new_epoch))

    def test_single_asr_job_keeps_its_explicit_empty_result_error(self):
        self.voice.asr = Mock(spec=[], return_value='')
        self.voice._capture = Mock(return_value=b'\0\0')
        self.task.update(kind='listen', mode='asr', duration_ms=3000)
        self.voice._do_task(self.task)
        self.assertEqual(self.voice.status()['voice']['phase'], 'error')
        self.assertEqual(self.voice.status()['voice']['error'], 'no speech was recognized')

    def test_empty_stream_is_closed_and_next_capture_still_runs(self):
        stream = SimpleNamespace(finish=Mock(return_value=''), close=Mock(), metrics={})
        calls = []
        def capture(cancel, link_generation, generation, epoch, task):
            calls.append(self.voice._session.status()['active'])
            if len(calls) == 2:
                self.voice._session.invalidate('test_finished')
                return None
            task['realtime_asr'] = stream
            return self.capture(task, 1)
        self.voice._capture_auto_transcribing = capture
        self.voice._do_task(self.task)
        self.assertEqual(calls, [True, True])
        stream.finish.assert_called_once()
        stream.close.assert_called_once()
        self.voice.runtime.submit.assert_not_called()

    def test_link_change_after_empty_asr_does_not_capture_new_device(self):
        def asr(*args, **kwargs):
            self.link.generation += 1
            return ''
        self.voice.asr = asr
        self.voice._capture_auto_transcribing = Mock(side_effect=lambda *args: self.capture(args[-1], 1))
        self.voice._do_task(self.task)
        self.voice._capture_auto_transcribing.assert_called_once()
        self.assertFalse(self.voice._session.status()['active'])
        self.assertEqual(self.voice.status()['voice']['error'], 'device session changed')


if __name__ == '__main__':
    unittest.main()
