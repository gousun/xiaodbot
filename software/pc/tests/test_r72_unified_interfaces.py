from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock
from conversation_tools import TOOLS, _MUTATIONS, available_tools
from notification_delivery import NotificationDelivery
from reminders import Reminders
from codex_notifications import CodexNotifications


class ToolCatalogTests(unittest.TestCase):
    def names(self, **caps):
        return {t['function']['name'] for t in available_tools(**caps)}

    def test_unavailable_capabilities_are_not_advertised(self):
        names=self.names()
        self.assertIn('finish',names)
        for name in ('remember','create_reminder','set_volume','control_computer_music','start_continuous_action'):
            self.assertNotIn(name,names)

    def test_music_capability_exposes_only_music_extra(self):
        self.assertEqual(self.names(music=object())-self.names(),{'control_computer_music'})

    def test_all_capabilities_restore_full_catalog(self):
        self.assertEqual(self.names(memory=1,reminders=1,volume=1,music=1,action_control=1),{t['function']['name'] for t in TOOLS})

    def test_only_side_effect_tools_are_mutations(self):
        self.assertIn('control_computer_music',_MUTATIONS)
        self.assertIn('set_volume',_MUTATIONS)
        for name in ('get_volume','get_current_context','search_memory','get_robot_status','finish'):
            self.assertNotIn(name,_MUTATIONS)


class NotificationDeliveryTests(unittest.TestCase):
    def setUp(self):
        self.state={'busy':False,'session':{'active':False}}
        self.voice=SimpleNamespace(status=lambda:{'voice':self.state},
            speak=Mock(return_value=(202,{'job_id':'job'})),
            request_proactive_speech=Mock(return_value=(True,'queued')),
            current_session_epoch=lambda:3,
            runtime=SimpleNamespace(console_activities=lambda n:[]),
            on_device_request=Mock(),
            link=SimpleNamespace(status=lambda:{'device':{'connected':True}},
                ota_connection=lambda:{'token':'current','connection_generation':4}))
        self.delivery=NotificationDelivery(self.voice)

    def test_asleep_uses_speak_job_and_waits_for_exact_confirmation(self):
        self.assertEqual(self.delivery.submit('x',activity_id='a'),'job')
        self.state.update(busy=True)
        self.assertIsNone(self.delivery.poll('job'))
        self.state.update(busy=False,phase='done',job_id='different')
        self.assertEqual(self.delivery.poll('job'),'uncertain')
        self.state['job_id']='job'
        self.assertEqual(self.delivery.poll('job'),'played')

    def test_second_source_waits_until_first_job_receipt_is_observed(self):
        self.assertEqual(self.delivery.submit('first',activity_id='a'),'job')
        self.state.update(busy=False,phase='done',job_id='job')
        self.assertIsNone(self.delivery.submit('second',activity_id='b'))
        self.assertEqual(self.delivery.poll('job'),'played')
        self.assertEqual(self.delivery.submit('second',activity_id='b'),'job')

    def test_lost_receipt_expires_without_claiming_playback(self):
        stamp=[0.0];self.delivery.clock=lambda:stamp[0]
        self.delivery.submit('x',activity_id='a');self.state['busy']=True
        stamp[0]=121
        self.assertEqual(self.delivery.poll('job'),'uncertain')

    def test_active_listening_uses_serial_session_even_when_busy(self):
        self.state.update(busy=True,session={'active':True})
        self.assertEqual(self.delivery.submit('x',activity_id='a'),'activity:a')
        self.voice.speak.assert_not_called()
        self.voice.request_proactive_speech.assert_called_once_with('x',session_epoch=3,activity_id='a')

    def test_user_speech_rejection_defers(self):
        self.state['session']['active']=True
        self.voice.request_proactive_speech.return_value=(False,'user_turn_active')
        self.assertIsNone(self.delivery.submit('x',activity_id='a'))

    def test_continuous_action_defers_both_sources(self):
        self.delivery.controller=SimpleNamespace(status=lambda:{'active':True})
        self.assertIsNone(self.delivery.submit('x',activity_id='a'))
        self.voice.speak.assert_not_called()

    def test_offline_defers(self):
        self.voice.link.status=lambda:{'device':{'connected':False}}
        self.assertIsNone(self.delivery.submit('x',activity_id='a'))

    def test_failed_or_unrelated_proactive_not_played(self):
        self.voice.runtime.console_activities=lambda n:[{'activity_id':'other','status':'played'},{'activity_id':'a','status':'dropped'}]
        self.assertEqual(self.delivery.poll('activity:a'),'failed')
        self.assertIsNone(self.delivery.poll('activity:missing'))

    def test_wake_uses_current_identity_and_does_not_reopen_active_session(self):
        self.delivery.wake_after_playback('activity:a',request_id='a')
        self.voice.on_device_request.assert_not_called()
        self.delivery.wake_after_playback('job',request_id='a')
        self.voice.on_device_request.assert_called_once_with('a','wake',session_id='current',connection_generation=4)

    def test_reminder_and_codex_can_share_delivery(self):
        with tempfile.TemporaryDirectory() as d:
            reminder=Reminders(Path(d)/'reminder.db',self.voice,now=lambda:1000,delivery=self.delivery)
            self.addCleanup(reminder.close)
            notifications=CodexNotifications(self.voice,Path(d)/'notifications.db',delivery=self.delivery)
            self.assertIs(reminder.delivery,notifications.delivery)
            self.state.update(busy=True,session={'active':True})
            reminder.db.execute("INSERT INTO reminder VALUES('r','喝水',900,'later','pending',NULL,NULL)")
            reminder.db.commit();reminder.tick()
            self.assertEqual(reminder.rows()[0]['status'],'delivering')
            self.assertEqual(reminder.rows()[0]['job'],'activity:r')
            reminder.close()  # Release SQLite before TemporaryDirectory cleanup on Windows.
