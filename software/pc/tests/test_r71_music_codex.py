import json
from pathlib import Path
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock
from music_tools import MusicTools
from codex_notifications import CodexNotifications, enqueue, connect
from conversation_agent import ConversationAgent, _finish_error
from trial_pipeline import TrialPipeline


def call(name, **args):
    return {'tool_calls': [{'id': name, 'type': 'function', 'function': {'name': name, 'arguments': json.dumps(args)}}]}


class MusicTests(unittest.TestCase):
    def test_pause_uses_dedicated_pause_not_toggle(self):
        runner=Mock(return_value=SimpleNamespace(stdout=b'{"ok":true,"media_applied":true}'))
        self.assertTrue(MusicTools(runner).control('pause')['media_applied'])
        argv=runner.call_args.args[0]
        self.assertEqual(argv[-1], 'pause')
        self.assertNotIn('shell', runner.call_args.kwargs)

    def test_invalid_action_never_runs_shell(self):
        runner=Mock()
        self.assertFalse(MusicTools(runner).control('pause; calc.exe')['ok'])
        runner.assert_not_called()

    def test_no_player_reports_failure(self):
        runner=Mock(return_value=SimpleNamespace(stdout=b'{"ok":false,"error":"no_media_session"}'))
        self.assertFalse(MusicTools(runner).control('next')['ok'])

    def test_invalid_output_reports_failure(self):
        runner=Mock(return_value=SimpleNamespace(stdout=b'not json'))
        self.assertFalse(MusicTools(runner).control('previous')['ok'])

    def run_agent(self, text, responses):
        self.music=Mock()
        self.music.control.return_value={'ok':True,'media_applied':True,'action':'next'}
        it=iter(responses)
        pipeline=TrialPipeline({}, action_base_url='http://127.0.0.1:1/v1')
        agent=ConversationAgent(music=self.music, complete=lambda *a,**k:next(it))
        answer=agent.reply(pipeline,text,None,threading.Event(),lambda *a:None)
        return answer

    def test_agent_controls_next_once_on_replayed_call(self):
        self.run_agent('音乐下一首。',[call('control_computer_music',action='next'),call('control_computer_music',action='next'),call('finish',reply='好，已切换下一首。',end_session=False)])
        self.music.control.assert_called_once_with('next')

    def test_quote_does_not_control_music(self):
        self.run_agent('翻译“音乐下一首”。',[call('control_computer_music',action='next'),call('finish',reply='Next song.',end_session=False)])
        self.music.control.assert_not_called()

    def test_failed_result_cannot_claim_success(self):
        self.assertEqual(_finish_error('音乐已暂停。',False,'暂停音乐',[],None),'music_success_receipt_required')

    def test_applied_result_can_claim_success(self):
        self.assertIsNone(_finish_error('音乐已暂停。',False,'暂停音乐',[{'media_applied':True}],None))


class NotificationTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path=Path(self.tmp.name)/'events.sqlite'
        self.stamp=1000
        self.state={'busy':False,'session':{'active':False}}
        self.voice=SimpleNamespace(status=lambda:{'voice':self.state},
            link=SimpleNamespace(status=lambda:{'device':{'connected':True}}),
            speak=Mock(return_value=(202,{'job_id':'job'})),
            request_proactive_speech=Mock(return_value=(True,'queued')),
            request_notification_turn=Mock(return_value=(True,'queued')),
            notification_result=Mock(return_value=None),
            current_session_epoch=lambda:1,
            runtime=SimpleNamespace(console_activities=lambda _:[]))
        self.worker=CodexNotifications(self.voice,self.path,now=lambda:self.stamp)

    def event(self, kind='Stop', **extra):
        return enqueue({'hook_event_name':kind,'session_id':'session','turn_id':'turn',**extra},self.path,now=self.stamp)

    def states(self):
        with connect(self.path) as db:
            return [r['state'] for r in db.execute('SELECT state FROM events ORDER BY created')]

    def test_two_hooks_same_turn_deduplicate(self):
        self.assertTrue(self.event()['queued'])
        self.assertFalse(enqueue({'type':'agent-turn-complete','thread-id':'session','turn-id':'turn'},self.path,now=1000)['queued'])

    def test_approval_is_distinct_per_request(self):
        self.assertTrue(self.event('PermissionRequest',tool_input={'command':'a'})['queued'])
        self.assertTrue(self.event('PermissionRequest',tool_input={'command':'b'})['queued'])

    def test_payload_is_not_persisted(self):
        self.event('PermissionRequest',tool_input={'command':'VERY_PRIVATE'},last_assistant_message='SECRET_TEXT')
        self.assertNotIn(b'VERY_PRIVATE',self.path.read_bytes())
        self.assertNotIn(b'SECRET_TEXT',self.path.read_bytes())

    def test_unknown_or_subagent_ignored(self):
        self.assertFalse(self.event('SubagentStop')['queued'])
        self.assertFalse(self.event(is_subagent=True)['queued'])

    def test_busy_voice_waits(self):
        self.event();self.state['busy']=True;self.worker.tick()
        self.voice.speak.assert_not_called()
        self.assertEqual(self.states(),['pending'])

    def test_inactive_session_speaks_and_confirms(self):
        self.event();self.worker.tick()
        self.assertEqual(self.states(),['delivering'])
        self.state.update(phase='done',job_id='job');self.voice.notification_result.return_value='played';self.worker.tick()
        self.assertEqual(self.states(),['played'])

    def test_played_reminder_wakes_session_with_current_identity(self):
        self.voice.link.ota_connection=lambda:{'token':'current','connection_generation':2}
        self.voice.on_device_request=Mock()
        self.event();self.worker.tick()
        self.state.update(phase='done',job_id='job');self.voice.notification_result.return_value='played';self.worker.tick()
        self.voice.on_device_request.assert_not_called();self.voice.request_notification_turn.assert_called_once()
        self.assertEqual(self.voice.request_notification_turn.call_args.args[0]['kind'],'completion');self.voice.speak.assert_not_called()

    def test_active_session_uses_serial_proactive_path(self):
        self.event();self.state.update(busy=True,session={'active':True});self.worker.tick()
        self.voice.request_notification_turn.assert_called_once()
        self.voice.speak.assert_not_called()

    def test_rejected_proactive_waits(self):
        self.event();self.state['session']['active']=True
        self.voice.request_notification_turn.return_value=(False,'user_turn_active');self.worker.tick()
        self.assertEqual(self.states(),['pending'])

    def test_restart_does_not_replay_unknown_delivery(self):
        self.event();self.worker.tick();CodexNotifications(self.voice,self.path)
        self.assertEqual(self.states(),['uncertain'])

    def test_ttl_expires_old_approval(self):
        self.event('PermissionRequest');self.stamp+=301;self.worker.tick()
        self.assertEqual(self.states(),['expired'])

    def test_late_approval_for_completed_turn_ignored(self):
        self.event()
        self.assertFalse(self.event('PermissionRequest')['queued'])

    def test_finished_turn_supersedes_pending_approval(self):
        self.event('PermissionRequest');self.event();self.worker.tick()
        self.assertIn('superseded',self.states())

    def test_continuous_action_defers_notifications(self):
        self.event();self.worker.controller=SimpleNamespace(status=lambda:{'active':True});self.worker.tick()
        self.voice.speak.assert_not_called()


class InstallerTests(unittest.TestCase):
    def test_merge_and_uninstall_preserves_other_hooks_and_config(self):
        from install_codex_notifications import install
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);config=root/'config.toml';config.write_text('notify = ["existing-pet.exe"]')
            original={'hooks':{'Stop':[{'hooks':[{'type':'command','command':'pet.exe'}]}],'PreToolUse':[{'hooks':[{'type':'command','command':'guard.exe'}]}]}}
            (root/'hooks.json').write_text(json.dumps(original))
            install(root);install(root)
            data=json.loads((root/'hooks.json').read_text())
            self.assertEqual(len(data['hooks']['Stop']),2)
            self.assertEqual(config.read_text(),'notify = ["existing-pet.exe"]')
            install(root,uninstall=True)
            self.assertEqual(json.loads((root/'hooks.json').read_text()),original)

if __name__=='__main__':unittest.main()
