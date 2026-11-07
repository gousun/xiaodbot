import json
import threading
import unittest
from types import SimpleNamespace

from agent_decider import AgentDecider, TurnToken, build_questions
from device_link import DeviceLink
from eye_expressions import EYE_GROUPS, select_eye_group


class EyeExpressionTests(unittest.TestCase):
    def test_bad_choices_fall_back_without_breaking_turn(self):
        for choice in (None, [], {}, 'unknown', 1):
            self.assertEqual(select_eye_group({'type': 'choice', 'choice': choice, 'confidence': .9})[0], 'neutral')
        for confidence in (None, True, float('nan'), float('inf'), -1, 2, '.9'):
            self.assertEqual(select_eye_group({'type': 'choice', 'choice': 'happy', 'confidence': confidence})[0], 'neutral')
        self.assertEqual(select_eye_group({'type': 'choice', 'choice': 'happy', 'confidence': .3})[2], 'low_confidence')

    def test_cloud_choice_uses_bounded_context_and_never_gates_action(self):
        class Adapter:
            def decide(self, state, questions, **kwargs):
                self.state = state
                return SimpleNamespace(answers={
                    'use_camera': {'type': 'noul', 'noul': .1},
                    'end_session': {'type': 'noul', 'noul': .1},
                    'retrieve_memory': {'type': 'noul', 'noul': .1},
                    'eye_expression': {'type': 'choice', 'choice': 'comfort', 'confidence': .9}})
        adapter = Adapter()
        decision = AgentDecider(adapter=adapter).decide(TurnToken(1, 't'), '今天有点难过',
            dialogue_context=[{'role': 'user', 'content': 'x' * 1000}] * 10)
        self.assertTrue(decision.available)
        self.assertEqual(decision.eye_expression, 'comfort')
        self.assertFalse(decision.plan_action)
        self.assertNotIn('plan_action', build_questions())
        self.assertEqual(set(build_questions()['eye_expression']['criteria']), set(EYE_GROUPS))
        self.assertLessEqual(len(adapter.state['recent_dialogue']), 4)
        self.assertTrue(all(len(x['content']) <= 400 for x in adapter.state['recent_dialogue']))

    def link(self, status='running'):
        link = DeviceLink(runtime=SimpleNamespace(turn_status=lambda _: status))
        link._epoch = 4
        link._diag_connection_generation = 2
        link._device.update(connected=True, session_id='s', capabilities=['eyes_v1'])
        return link

    def test_selection_only_queues_display_command_and_matching_ack(self):
        link = self.link()
        link.on_runtime_event({'type': 'eyes.selected', 'turn_id': 't', 'data': {'name': 'happy'}})
        stop, sent = threading.Event(), []
        class Socket:
            def send(self, data):
                sent.append(json.loads(data)); stop.set()
        link._send_session_commands(Socket(), 's', 2, link._out, stop)
        command = sent[0]
        self.assertEqual(command['op'], 'eyes')
        self.assertEqual(command['payload'], {'name': 'happy', 'duration_ms': 60000, 'ttl_ms': 1000, 'turn_id':'t'})
        ack = {'proto': 1, 'type': 'device.ack', 'command_id': command['command_id'],
               'seq': command['seq'], 'epoch': 3, 'status': 'done'}
        link._handle_device_message(ack)
        self.assertEqual(link._device['eyes']['status'], 'queued')
        ack['epoch'] = 4
        link._handle_device_message(ack)
        self.assertEqual(link._device['eyes']['status'], 'done')
        published = link.status()['device']['eyes']
        self.assertEqual(published['name'], 'happy')
        link._advance_epoch_locked()
        self.assertNotIn('eyes', link._device)
        self.assertEqual(published['status'], 'done')

    def test_manual_ota_old_device_and_cancelled_turn_drop_expression(self):
        for condition in ('manual', 'ota', 'legacy', 'offline', 'cancelled', 'bad_name'):
            link = self.link('cancelled' if condition == 'cancelled' else 'running')
            if condition == 'manual': link._manual['enabled'] = True
            if condition == 'ota': link._ota_maintenance = True
            if condition == 'legacy': link._device['capabilities'] = []
            if condition == 'offline': link._device['connected'] = False
            link.on_runtime_event({'type': 'eyes.selected', 'turn_id': 't',
                'data': {'name': [] if condition == 'bad_name' else 'happy'}})
            self.assertTrue(link._out.empty(), condition)


if __name__ == '__main__':
    unittest.main()
