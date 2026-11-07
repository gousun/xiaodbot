import queue
import threading
import time
import unittest

from device_link import DeviceLink
from trial_pipeline import TrialPipeline


def nod():
    return TrialPipeline._expand_compact_action({
        'duration_ms': 1000,
        'joints': {'head_lift': [[0, 90], [300, 70], [700, 105], [1000, 90]]},
        'tracks': {}})


class ConcurrentActionTests(unittest.TestCase):
    def pipeline(self):
        p = TrialPipeline({}, action_base_url='http://127.0.0.1:8081/v1')
        p._local_action = lambda *_: nod()
        return p

    def test_action_publishes_while_cloud_is_still_blocked(self):
        p = self.pipeline()
        cloud_started, cloud_release, ready = (threading.Event() for _ in range(3))
        events, result = [], []

        def cloud(*_args, **_kwargs):
            cloud_started.set()
            self.assertTrue(cloud_release.wait(2))
            return '好呀。'

        def emit(kind, data):
            events.append((kind, data))
            if kind == 'action.ready':
                ready.set()

        p._cloud_reply = cloud
        worker = threading.Thread(target=lambda: result.append(p.process('请点头。', emit=emit)))
        worker.start()
        try:
            self.assertTrue(cloud_started.wait(1))
            self.assertTrue(ready.wait(1), 'action must not depend on cloud completion')
            self.assertTrue(worker.is_alive())
            self.assertTrue(next(data for kind, data in events if kind == 'action.ready')['voice_concurrent'])
        finally:
            cloud_release.set()
            worker.join(2)
        self.assertEqual(result[0].metrics['action_status'], 'ready')
        self.assertEqual(sum(kind == 'action.ready' for kind, _ in events), 1)

    def test_passive_memory_retrieval_overlaps_action_and_precedes_cloud(self):
        p = self.pipeline()
        planning, retrieving, retrieved = (threading.Event() for _ in range(3))
        def local(*args):
            planning.set()
            self.assertTrue(retrieving.wait(1))
            return nod()
        def query(text, memory_intent=False, *, defer=False):
            def perform():
                self.assertTrue(planning.wait(1), 'retrieval must not delay planning start')
                retrieving.set()
                retrieved.set()
            return perform if defer else perform()
        def cloud(*args, **kwargs):
            self.assertTrue(retrieved.is_set(), 'cloud prompt requires completed retrieval')
            return '好呀。'
        p._local_action = local
        p.bind_turn_query_hook(query)
        p._cloud_reply = cloud
        result = p.process('点头，并告诉我喜欢喝什么。')
        self.assertTrue(retrieving.is_set())
        self.assertEqual(result.metrics['action_status'], 'ready')

    def test_action_publishes_before_voice_playback_receipt(self):
        p = self.pipeline()
        playback_waiting, playback_release, ready = (threading.Event() for _ in range(3))

        class Voice:
            def wait_for_trial_speech(self, _turn, stage, _cancel, _timeout):
                if stage == 'complete':
                    playback_waiting.set()
                    return playback_release.wait(2)
                return True

        p.bind_sources(voice=Voice())
        p._cloud_reply = lambda *_args, **_kwargs: '好呀。'
        result = []
        worker = threading.Thread(target=lambda: result.append(p.process(
            '请点头。', source='voice', turn_id='turn-concurrent',
            emit=lambda kind, data: ready.set() if kind == 'action.ready' else None)))
        worker.start()
        try:
            self.assertTrue(playback_waiting.wait(1))
            self.assertTrue(ready.is_set())
            self.assertTrue(worker.is_alive())
        finally:
            playback_release.set()
            worker.join(2)
        self.assertTrue(result[0].metrics['speech_completed'])

    def test_cancelled_or_reconnected_planner_never_publishes(self):
        for change in ('cancel', 'reconnect', 'cloud_error'):
            with self.subTest(change=change):
                p = self.pipeline()
                release, planning, finished = (threading.Event() for _ in range(3))
                cancel = threading.Event()
                identity = ['old']
                p._current_identity = lambda: identity[0]

                def local(*_args):
                    planning.set()
                    release.wait(2)
                    finished.set()
                    return nod()

                p._local_action = local
                def cloud(*_args, **_kwargs):
                    self.assertTrue(planning.wait(1))
                    if change == 'cancel':
                        cancel.set()
                    elif change == 'reconnect':
                        identity[0] = 'new'
                    else:
                        raise RuntimeError('cloud_failed')
                    release.set()
                    return '好呀。'
                p._cloud_reply = cloud
                events = []
                try:
                    p.process('请点头。', cancel_event=cancel,
                              emit=lambda kind, _data: events.append(kind))
                except InterruptedError:
                    pass
                release.set()
                self.assertTrue(finished.wait(1))
                time.sleep(0.06)
                self.assertNotIn('action.ready', events)

    def test_visual_prompt_keeps_user_topic_and_visual_safety(self):
        system = self.pipeline()._compose_system('保持自然好奇。')
        self.assertIn('有图不等于用户在问画面', system)
        self.assertIn('不顺带描述环境', system)
        self.assertIn('仅当用户明确询问视觉内容', system)
        self.assertIn('绝不作为机器人动作授权', system)


class ConcurrentLinkTests(unittest.TestCase):
    def setUp(self):
        self.link = DeviceLink()
        with self.link._lock:
            self.link._epoch = 4
            self.link._diag_connection_generation = 2
            self.link._device.update(connected=True, session_id='s', telemetry={
                'epoch': 4, 'control_busy': False, 'action_active': False})
            self.link._diag_last_status_at = time.monotonic()
        self.link.on_runtime_event({'type': 'action.ready', 'turn_id': 'turn', 'data': {
            'action': {'duration_ms': 100, 'keyframes': [{'t': 0, 'joints': {}}]},
            'voice_handoff_required': True, 'voice_concurrent': True}})

    def test_starting_audio_keeps_queued_action_and_original_deadline(self):
        pending = self.link._pending_voice_action
        deadline = pending['deadline']
        self.assertTrue(self.link.begin_action_voice_playback('turn', 'audio', 2))
        self.assertEqual(self.link._out.get_nowait()['op'], 'action')
        self.assertNotEqual(pending['phase'], 'waiting_voice')
        self.assertTrue(self.link.end_action_voice_playback('turn', 'audio', 2, True))
        self.assertEqual(pending['deadline'], deadline)

    def test_audio_failure_abandons_matching_concurrent_action(self):
        self.assertTrue(self.link.begin_action_voice_playback('turn', 'audio', 2))
        self.assertTrue(self.link.end_action_voice_playback('turn', 'audio', 2, False))
        self.assertIsNone(self.link._pending_voice_action)
        self.assertNotIn('action', [item['op'] for item in list(self.link._out.queue)])

    def test_lost_ack_is_not_retried_during_audio(self):
        first = self.link._out.get_nowait()
        self.assertTrue(self.link.begin_action_voice_playback('turn', 'audio', 2))
        with self.link._lock:
            self.link._try_queue_pending_voice_action_locked()
        with self.assertRaises(queue.Empty):
            self.link._out.get_nowait()
        self.assertTrue(self.link._pending_voice_action['awaiting_ack'])


if __name__ == '__main__':
    unittest.main()
