import copy
import json
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock
from cloud_action_control import CloudActionController, FRAME_INTERVAL_SEC
from trial_pipeline import TrialPipeline
from conversation_agent import ConversationAgent


def motion(kind='turn', duration=100):
    return {'duration_ms':duration,'posture':'auto','joints':{},'tracks':{
        'linear':[[0,0],[20,.2],[duration,0]] if kind=='linear' else [],
        'turn':[[0,0],[20,.3],[duration,0]] if kind=='turn' else []}}


class Link:
    def __init__(self):
        self.scope=('device',1,1); self.actions=[]; self.stops=[]; self.telemetry={};self.ack=True
    def cloud_action_scope(self):return self.scope
    def cloud_action_submit(self,scope,ident,action):
        if scope!=self.scope:raise InterruptedError('scope changed')
        self.actions.append((ident,action))
        if self.ack:self.telemetry={'action_turn_id':ident,'action_status':'done'}
        return {'ok':True}
    def cloud_action_stop(self,scope,reason):
        if scope!=self.scope:return False
        self.stops.append(reason);self.scope=('device',1,self.scope[2]+1);return True
    def status(self):return {'device':{'connected':self.scope is not None,'telemetry':self.telemetry}}


class Pipeline:
    def __init__(self):
        self._history_lock=threading.Lock();self._history=[];self.config={};self._epoch_provider=lambda:1
        self.identity=('robot',1);self.frame=True;self.index=0
    def _current_identity(self):return self.identity
    def vision_snapshot(self):
        self.index+=1
        return ((SimpleNamespace(jpeg=b'fixture',sequence=self.index,fetched_at=time.monotonic()),{'age_ms':0})
                if self.frame else (None,{}))
    _expand_compact_action=staticmethod(TrialPipeline._expand_compact_action)


class ContinuousTests(unittest.TestCase):
    def setup_controller(self,decide):
        self.p=Pipeline();self.link=Link();self.runtime=Mock()
        self.c=CloudActionController(self.p,self.link,self.runtime,decide=decide,interval=.03)
        self.addCleanup(self.c.close);return self.c
    def wait_end(self):
        until=time.monotonic()+3
        while self.c.status()['active'] and time.monotonic()<until:time.sleep(.01)
        self.assertFalse(self.c.status()['active'])
    def test_two_actions_then_model_completion_with_new_photos(self):
        outcomes=iter([{'state':'continue','reason':'转圈阶段','action':motion()},
                       {'state':'continue','reason':'前进阶段','action':motion('linear')},
                       {'state':'completed','reason':'完成目标','action':None}])
        calls=[]
        def decide(messages,**kwargs):calls.append(messages);return next(outcomes)
        self.setup_controller(decide);claim=Mock();r=self.c.start('先转后走','turn',claim);self.assertTrue(r['started']);self.wait_end()
        self.assertEqual(self.c.status()['state'],'completed');self.assertEqual(len(self.link.actions),2)
        self.assertEqual(self.c.status()['actions_completed'],2);claim.assert_called_once()
        self.assertEqual(len(calls),3);self.assertNotIn('fixture',json.dumps(self.c.status()))
        self.assertEqual(FRAME_INTERVAL_SEC,.5)
    def test_explicit_blocked_is_not_completed(self):
        self.setup_controller(lambda *a,**k:{'state':'blocked','reason':'需要帮助','action':None})
        self.c.start('找目标','t',lambda:None);self.wait_end();self.assertEqual(self.c.status()['state'],'blocked')
    def test_cancel_during_cloud_call_prevents_late_action(self):
        entered=threading.Event();release=threading.Event()
        def decide(*a,**k):entered.set();release.wait(1);return {'state':'continue','reason':'继续','action':motion()}
        self.setup_controller(decide);self.c.start('持续走','t',lambda:None);self.assertTrue(entered.wait(1))
        self.c.cancel();release.set();time.sleep(.1)
        self.assertEqual(self.link.actions,[]);self.assertEqual(self.c.status()['state'],'cancelled')
    def test_scope_change_prevents_inflight_action(self):
        def decide(*a,**k):self.link.scope=('other',2,1);return {'state':'continue','reason':'继续','action':motion()}
        self.setup_controller(decide);self.c.start('走','t',lambda:None);self.wait_end();self.assertEqual(self.link.actions,[])
    def test_missing_frame_denies_start_before_claim(self):
        self.setup_controller(Mock());self.p.frame=False;claim=Mock()
        self.assertEqual(self.c.start('走','t',claim)['error'],'fresh_camera_frame_required');claim.assert_not_called()
    def test_offline_denies_start(self):
        self.setup_controller(Mock());self.link.scope=None
        self.assertFalse(self.c.start('走','t',lambda:None)['ok'])
    def test_oversized_step_stops_without_sending(self):
        self.setup_controller(lambda *a,**k:{'state':'continue','reason':'走','action':motion(duration=3000)})
        self.c.start('走','t',lambda:None);self.wait_end();self.assertEqual(self.c.status()['state'],'failed');self.assertEqual(self.link.actions,[])
    def test_cloud_error_does_not_fall_back_or_report_complete(self):
        def fail(*a,**k):raise TimeoutError('provider_timeout')
        self.setup_controller(fail);self.c.start('走','t',lambda:None);self.wait_end()
        self.assertEqual(self.c.status()['state'],'failed');self.assertEqual(self.link.actions,[])
    def test_same_turn_start_is_idempotent(self):
        entered=threading.Event();release=threading.Event()
        def decide(*a,**k):entered.set();release.wait(1);return {'state':'completed','reason':'完成','action':None}
        self.setup_controller(decide);claim=Mock();first=self.c.start('走','t',claim);entered.wait(1)
        second=self.c.start('走','t',claim);self.assertEqual(first['task_id'],second['task_id']);claim.assert_called_once();release.set();self.wait_end()
    def test_pipeline_handoff_suppresses_local_action(self):
        p=TrialPipeline({},action_base_url='http://127.0.0.1:1/v1');p._local_action=Mock(return_value=TrialPipeline._expand_compact_action(motion()))
        controller=Mock();controller.cancel.return_value={'ok':True}
        def start(goal,turn,claim):claim();return {'ok':True,'started':True}
        controller.start.side_effect=start;p._continuous_actions=controller
        def reply(*a,action_control=None,**k):self.assertTrue(action_control('start')['ok']);return '好呀。'
        p._cloud_reply=reply;events=[];result=p.process('先转圈再走',turn_id='test',emit=lambda kind,data:events.append(kind))
        self.assertIsNone(result.action);self.assertNotIn('action.ready',events)
    def test_simple_local_action_remains_available(self):
        p=TrialPipeline({},action_base_url='http://127.0.0.1:1/v1');p._local_action=Mock(return_value=TrialPipeline._expand_compact_action(motion()))
        p._continuous_actions=Mock();p._cloud_reply=lambda *a,**k:'好呀。'
        result=p.process('转一下',turn_id='simple');self.assertIsNotNone(result.action)
    def test_failed_cloud_start_does_not_release_local_fallback(self):
        p=TrialPipeline({},action_base_url='http://127.0.0.1:1/v1');p._local_action=Mock(return_value=TrialPipeline._expand_compact_action(motion()))
        p._continuous_actions=Mock();p._continuous_actions.start.return_value={'ok':False,'error':'fresh_camera_frame_required'}
        def reply(*a,action_control=None,**k):
            self.assertFalse(action_control('start')['ok']);return '暂时看不到画面。'
        p._cloud_reply=reply;result=p.process('一直跟随我',turn_id='missing-camera')
        self.assertIsNone(result.action)
    def test_ordinary_chat_does_not_cancel_active_cloud_task_or_publish_local(self):
        p=TrialPipeline({},action_base_url='http://127.0.0.1:1/v1');p._local_action=Mock(return_value=TrialPipeline._expand_compact_action(motion()))
        p._continuous_actions=Mock();p._continuous_actions.status.return_value={'active':True}
        p._cloud_reply=lambda *a,**k:'你好呀。'
        result=p.process('你好',turn_id='chat');self.assertIsNone(result.action)
        p._continuous_actions.cancel.assert_not_called()
    def test_new_local_request_explicitly_yields_cloud_control(self):
        p=TrialPipeline({},action_base_url='http://127.0.0.1:1/v1');p._local_action=Mock(return_value=TrialPipeline._expand_compact_action(motion()))
        p._continuous_actions=Mock();p._continuous_actions.status.return_value={'active':True}
        def reply(*a,action_feedback=None,**k):action_feedback(True);return '好呀。'
        p._cloud_reply=reply;result=p.process('转一下',turn_id='simple');self.assertIsNotNone(result.action)
        p._continuous_actions.cancel.assert_called_once_with('new_local_action_request')
    def test_real_link_rejects_stale_scope_and_maps_ai_angles(self):
        from device_link import DeviceLink
        link=DeviceLink()
        with link._lock:
            link._device.update(connected=True,session_id='test');link._epoch=4;link._diag_connection_generation=2
        scope=link.cloud_action_scope();action=TrialPipeline._expand_compact_action(motion())
        link.cloud_action_submit(scope,'step-1',action)
        wire=link._out.get_nowait();self.assertEqual(wire['op'],'action');self.assertEqual(wire['epoch'],4)
        with link._lock:link._epoch=5
        with self.assertRaises(InterruptedError):link.cloud_action_submit(scope,'step-2',action)
        self.assertFalse(link.cloud_action_stop(scope));self.assertTrue(link._out.empty())
    def test_real_link_keeps_manual_and_maintenance_exclusion(self):
        from device_link import DeviceLink
        link=DeviceLink()
        with link._lock:link._device.update(connected=True,session_id='test');link._manual['enabled']=True
        self.assertIsNone(link.cloud_action_scope())
        with link._lock:link._manual['enabled']=False;link._ota_maintenance=True
        self.assertIsNone(link.cloud_action_scope())
    def test_parent_turn_cancel_stops_continuous_task(self):
        entered=threading.Event();release=threading.Event()
        def decide(*a,**k):entered.set();release.wait(1);return {'state':'continue','reason':'走','action':motion()}
        self.setup_controller(decide);self.c.start('走','parent',lambda:None);entered.wait(1)
        self.c.on_event({'type':'turn.cancelled','turn_id':'parent'});release.set();time.sleep(.05)
        self.assertFalse(self.c.status()['active']);self.assertEqual(self.link.actions,[])
    def test_wrong_device_receipt_does_not_advance(self):
        decide=Mock(return_value={'state':'continue','reason':'走','action':motion()})
        self.setup_controller(decide);self.link.ack=False;self.link.telemetry={'action_turn_id':'another-task','action_status':'done'}
        self.c.start('走','t',lambda:None);time.sleep(.15)
        self.assertEqual(decide.call_count,1);self.assertEqual(self.c.status()['actions_completed'],0)
        self.c.cancel()
    def test_camera_loss_during_llm_prevents_action(self):
        entered=threading.Event();release=threading.Event()
        def decide(*a,**k):entered.set();release.wait(1);return {'state':'continue','reason':'走','action':motion()}
        self.setup_controller(decide);self.c.start('走','t',lambda:None);entered.wait(1);self.p.frame=False
        time.sleep(.08);release.set();self.wait_end();self.assertEqual(self.link.actions,[])
    def test_observing_uses_sample_cadence_without_busy_llm_loop(self):
        stamps=[]
        def decide(*a,**k):
            stamps.append(time.monotonic());return {'state':'completed' if len(stamps)==3 else 'continue','reason':'观察','action':None}
        self.setup_controller(decide);self.c.start('观察','t',lambda:None);self.wait_end()
        self.assertEqual(len(stamps),3)
        self.assertTrue(all(b-a>=.02 for a,b in zip(stamps,stamps[1:])))
    def test_quoted_request_cannot_start(self):
        n=0;control=Mock()
        def complete(*a,**k):
            nonlocal n;n+=1
            return {'tool_calls':[{'id':str(n),'type':'function','function':{
                'name':'start_continuous_action' if n==1 else 'finish',
                'arguments':'{}' if n==1 else json.dumps({'reply':'先转圈再走的英文是turn then move。','end_session':False})}}]}
        agent=ConversationAgent(complete=complete);p=TrialPipeline({},action_base_url='http://127.0.0.1:1/v1')
        agent.reply(p,'把“先转圈再走”翻译成英文，不执行。',None,threading.Event(),lambda *a:None,action_control=control)
        control.assert_not_called()

if __name__=='__main__':unittest.main()
