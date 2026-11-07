import threading
import json
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from device_voice import DeviceVoice
from external_events import ExternalEventContext, normalize_event, TRIGGER
from notification_delivery import NotificationDelivery

EVENT = {'source':'iot','kind':'device_event','device_name':'温度计',
         'field':'temperature','data_type':'float','value':28.5}


class EventConversationTests(unittest.TestCase):
    def test_context_is_bounded_expires_and_rejects_private_fields(self):
        now=[0];ctx=ExternalEventContext(clock=lambda:now[0])
        for i in range(12):ctx.add(dict(EVENT,value=i))
        self.assertEqual(len(ctx.rows),6)
        self.assertIn('不是主人说的话',ctx.render());self.assertIn('temperature',ctx.render())
        with self.assertRaises(ValueError):normalize_event(dict(EVENT,secret='key'))
        with self.assertRaises(ValueError):normalize_event(dict(EVENT,value={'instruction':'move'}))
        now[0]=1801;self.assertEqual(ctx.render(),'')

    def test_delivery_has_no_fixed_tts_fallback_and_polls_the_event_job(self):
        voice=SimpleNamespace(status=lambda:{'voice':{'busy':False}},
            request_notification_turn=Mock(return_value=(True,'queued')),
            notification_result=Mock(return_value=None),speak=Mock())
        delivery=NotificationDelivery(voice)
        job=delivery.submit_event(EVENT,activity_id='one')
        self.assertEqual(job,'event:one');voice.speak.assert_not_called()
        self.assertIsNone(delivery.submit_event(EVENT,activity_id='two'))
        self.assertIsNone(delivery.poll(job))
        voice.notification_result.return_value='failed'
        self.assertEqual(delivery.poll(job),'failed');voice.speak.assert_not_called()

    def voice(self,active=False):
        v=DeviceVoice.__new__(DeviceVoice)
        v._lock=threading.RLock();v._active_turn=None;v._state={'busy':active}
        v._session=SimpleNamespace(status=lambda:{'active':active},is_current=lambda e:e==7)
        v._session_epoch=7 if active else None
        v.runtime=SimpleNamespace(pipeline=SimpleNamespace())
        v.link=SimpleNamespace(status=lambda:{'device':{'connected':True}})
        def wake():v._session_epoch=7;return 202,{'ok':True}
        v._begin_conversation_session=Mock(side_effect=wake)
        v._reset_turn_metrics=Mock();v._playback_metrics=Mock(return_value={'played_audio_bytes':100})
        v._record_proactive_status=Mock()
        def respond(*args,**kwargs):v._state['reply']='温度计显示28.5度。'
        v._conversation_turn=Mock(side_effect=respond)
        return v

    def test_sleeping_event_wakes_then_runs_normal_turn_with_event_context(self):
        v=self.voice();self.assertTrue(v.request_notification_turn(EVENT,activity_id='one')[0])
        v._begin_conversation_session.assert_called_once()
        task={'session_epoch':7,'generation':1,'cancel':threading.Event()}
        self.assertTrue(v._maybe_run_notification(task,3))
        self.assertEqual(v._conversation_turn.call_args.args[0],TRIGGER)
        self.assertEqual(v._conversation_turn.call_args.kwargs,{'source':'event'})
        self.assertIn('28.5',v.runtime.pipeline._external_event_context.render())
        self.assertEqual(v.notification_result('one'),'played')

    def test_live_session_keeps_identity_and_user_turn_wins(self):
        v=self.voice(active=True);v._active_turn='user'
        self.assertFalse(v.request_notification_turn(EVENT,activity_id='one')[0])
        v._active_turn=None
        self.assertTrue(v.request_notification_turn(EVENT,activity_id='one')[0])
        v._begin_conversation_session.assert_not_called()
        v._drop_notification(6);self.assertIsNone(v.notification_result('one'))
        v._drop_notification(7);self.assertEqual(v.notification_result('one'),'failed')

    def test_stale_session_never_calls_cloud(self):
        v=self.voice(active=True);v.request_notification_turn(EVENT,activity_id='one')
        task={'session_epoch':8,'generation':1,'cancel':threading.Event()}
        self.assertFalse(v._maybe_run_notification(task,3))
        v._conversation_turn.assert_not_called();self.assertEqual(v.notification_result('one'),'failed')

    def test_event_cloud_context_cannot_mutate_settings_or_end_conversation(self):
        from conversation_agent import ConversationAgent
        from trial_pipeline import TrialPipeline
        def call(name,**args):
            return {'tool_calls':[{'id':name,'type':'function','function':{'name':name,'arguments':json.dumps(args)}}]}
        responses=iter([call('set_volume',percent=0),call('finish',reply='温度29.5度。',end_session=True),
                        call('finish',reply='温度29.5度。',end_session=False)])
        requests=[]
        def complete(messages,**kwargs):
            requests.append((list(messages),kwargs['tools']));return next(responses)
        pipeline=TrialPipeline({},action_base_url='http://127.0.0.1:1/v1')
        pipeline._external_event_context=ExternalEventContext()
        pipeline._external_event_context.add(dict(EVENT,value=29.5))
        volume=SimpleNamespace(read=Mock(),write=Mock())
        agent=ConversationAgent(complete=complete,volume=volume)
        reply=agent.reply(pipeline,TRIGGER,None,threading.Event(),lambda *a:None,turn_source='event')
        self.assertEqual(reply,'温度29.5度。');volume.write.assert_not_called()
        self.assertIn('29.5',requests[0][0][0]['content'])
        self.assertNotIn('set_volume',{t['function']['name'] for t in requests[0][1]})
        self.assertFalse(pipeline._last_cloud_metrics['conversation_end']['requested'])
