import json,tempfile,threading,unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock,patch

from integration_features import IntegrationFeatures,DEFAULTS
from music_tools import MusicTools
from notification_delivery import NotificationDelivery
from codex_notifications import CodexNotifications,enqueue,connect
from iot_devices import IoTDevices,signature
from final_api import FinalApiRouter


class FeatureTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.path=Path(self.temp.name);self.flags=IntegrationFeatures(self.path/'features.json')

    def disable(self,name):self.assertTrue(self.flags.update({'features':{name:False}})['ok'])

    def test_defaults_and_partial_update_persist_without_losing_other_flags(self):
        self.assertEqual(self.flags.status()['features'],DEFAULTS)
        self.disable('computer_music');other=IntegrationFeatures(self.flags.path)
        self.assertFalse(other.enabled('computer_music'));self.assertTrue(other.enabled('codex_wake'));self.assertTrue(other.enabled('iot_devices'))

    def test_invalid_updates_do_not_change_state(self):
        for body in ({'features':{'computer_music':1}},{'features':{'unknown':False}},{'features':{}},{'other':False}):
            self.assertFalse(self.flags.update(body)['ok'])
        self.assertEqual(self.flags.status()['features'],DEFAULTS);self.assertFalse(self.flags.path.exists())

    def test_failed_atomic_save_leaves_live_state_unchanged(self):
        with patch('integration_features.os.replace',side_effect=OSError()):
            self.assertEqual(self.flags.update({'features':{'computer_music':False}})['error'],'feature_save_failed')
        self.assertTrue(self.flags.enabled('computer_music'));self.assertEqual(list(self.path.iterdir()),[])

    def test_corrupt_existing_file_fails_closed_and_can_be_repaired(self):
        self.flags.path.write_text('{bad',encoding='utf8');flags=IntegrationFeatures(self.flags.path)
        self.assertTrue(flags.status()['load_error']);self.assertFalse(any(flags.status()['features'].values()))
        self.assertTrue(flags.update({'features':{'computer_music':True}})['ok']);self.assertIsNone(flags.status()['load_error'])

    def test_music_disabled_never_invokes_windows_runner(self):
        runner=Mock();music=MusicTools(runner,features=self.flags);self.disable('computer_music')
        for action in ('pause','next','previous','status'):
            self.assertEqual(music.control(action)['error'],'feature_disabled')
        runner.assert_not_called();self.flags.update({'features':{'computer_music':True}});self.assertTrue(music.is_enabled())

    def test_model_does_not_receive_disabled_music_tool(self):
        from conversation_agent import ConversationAgent
        from trial_pipeline import TrialPipeline
        self.disable('computer_music');runner=Mock();p=TrialPipeline({},action_base_url='http://127.0.0.1:1/v1');p._integration_features=self.flags
        def complete(messages,tools,**kwargs):
            self.assertNotIn('control_computer_music',{t['function']['name'] for t in tools})
            self.assertIn('电脑音乐控制已关闭',messages[0]['content'])
            return {'tool_calls':[{'id':'f','type':'function','function':{'name':'finish','arguments':json.dumps({'reply':'可在功能页开启音乐控制。','end_session':False})}}]}
        agent=ConversationAgent(complete=complete,music=MusicTools(runner,features=self.flags))
        agent.reply(p,'暂停电脑音乐。',None,threading.Event(),lambda *a:None);runner.assert_not_called()

    def test_toggle_during_model_generation_is_checked_again_at_execution(self):
        from conversation_agent import ConversationAgent
        from trial_pipeline import TrialPipeline
        runner=Mock();p=TrialPipeline({},action_base_url='http://127.0.0.1:1/v1');calls=[]
        def complete(messages,tools,**kwargs):
            calls.append(1)
            if len(calls)==1:
                self.disable('computer_music');name,args='control_computer_music',{'action':'pause'}
            else:name,args='finish',{'reply':'音乐功能已关闭，可在功能页开启。','end_session':False}
            return {'tool_calls':[{'id':str(len(calls)),'type':'function','function':{'name':name,'arguments':json.dumps(args)}}]}
        agent=ConversationAgent(complete=complete,music=MusicTools(runner,features=self.flags))
        agent.reply(p,'暂停电脑音乐。',None,threading.Event(),lambda *a:None);runner.assert_not_called()
        self.assertEqual(p._last_cloud_metrics['agent_tools']['events'][0]['status'],'error')

    def test_event_delivery_blocks_both_disabled_sources(self):
        voice=Mock();delivery=NotificationDelivery(voice,features=self.flags)
        for key,source in (('codex_wake','codex'),('iot_devices','iot')):
            self.disable(key);self.assertIsNone(delivery.submit_event({'source':source},activity_id='test'))
        voice.request_notification_turn.assert_not_called()

    def test_codex_pending_is_discarded_and_not_replayed_when_reenabled(self):
        path=self.path/'codex.sqlite';delivery=Mock();worker=CodexNotifications(None,path,features=self.flags,delivery=delivery,now=lambda:100)
        enqueue({'type':'agent-turn-complete','thread_id':'synthetic','turn_id':'one'},path,now=100)
        self.disable('codex_wake');worker.tick();self.flags.update({'features':{'codex_wake':True}});worker.tick()
        delivery.submit_event.assert_not_called()
        with connect(path) as db:self.assertEqual(db.execute('SELECT state FROM events').fetchone()['state'],'disabled')

    def test_real_hook_enqueue_obeys_persisted_disabled_switch(self):
        self.disable('codex_wake')
        with patch('integration_features.default_path',return_value=self.flags.path):
            self.assertEqual(enqueue({'type':'agent-turn-complete','thread_id':'synthetic','turn_id':'one'})['reason'],'feature_disabled')

    def iot(self):
        self.replies=[];delivery=Mock();link=SimpleNamespace(send_iot_result=lambda r,i:self.replies.append(r),status=lambda:{})
        obj=IoTDevices(self.path/'iot.sqlite',link,delivery,clock=lambda:100,features=self.flags);self.addCleanup(obj.close)
        self.key='12'*32
        def process(body):
            raw=json.dumps(body,separators=(',',':'));obj._process({'body':raw,'nonce':'34'*16,'mac':signature(self.key,'34'*16,raw)},('session',1))
        self.hello={'id':'synthetic','kind':'hello','model':'fixture','fields':{'temperature':'float'}}
        self.event={'id':'synthetic','kind':'event','mid':'one','key':'temperature','type':'float','value':25}
        return obj,delivery,process

    def test_iot_disabled_blocks_discovery_registration_and_event_wake(self):
        obj,delivery,process=self.iot();self.disable('iot_devices');process(self.hello);process(self.event);obj._deliver()
        self.assertFalse(obj.status()['enabled']);self.assertFalse(obj.status()['pending']);self.assertFalse(obj.status()['events'])
        self.assertEqual(obj.register({})['error'],'feature_disabled');delivery.submit_event.assert_not_called()

    def test_iot_disabling_preserves_peer_but_discards_queued_notification(self):
        obj,delivery,process=self.iot();process(self.hello)
        self.assertTrue(obj.register({'id':'synthetic','name':'test','location':'desk','category':'custom','key':self.key})['ok'])
        process(self.event);self.disable('iot_devices');obj.discard_pending();obj._deliver()
        self.assertEqual(len(obj.status()['devices']),1);self.assertEqual(obj.status()['events'][0]['state'],'disabled')
        delivery.submit_event.assert_not_called()

    def test_api_update_flushes_pending_integrations(self):
        codex=Mock();iot=Mock();router=FinalApiRouter();ctx={'integration_features':self.flags,'codex_notifications':codex,'iot_devices':iot}
        code,result=router.handle('POST','/api/integrations',{},json.dumps({'features':{'codex_wake':False,'iot_devices':False}}).encode(),ctx)
        self.assertEqual(code,200);self.assertFalse(result['features']['codex_wake']);codex.discard_pending.assert_called_once();iot.discard_pending.assert_called_once()
        self.assertEqual(router.handle('GET','/api/integrations',{},None,ctx)[0],200)
        self.assertEqual(router.handle('POST','/api/integrations',{},b'{"features":{"computer_music":0}}',ctx)[0],400)

    def test_console_features_and_device_registration_are_outside_settings(self):
        from html.parser import HTMLParser
        class Parser(HTMLParser):
            def __init__(self):super().__init__();self.sections=[];self.parents={};self.title='';self.in_title=False
            def handle_starttag(self,tag,attrs):
                attrs=dict(attrs)
                if tag=='section':self.sections.append(attrs.get('id'))
                if attrs.get('id'):self.parents[attrs['id']]=tuple(self.sections)
                if tag=='title':self.in_title=True
            def handle_endtag(self,tag):
                if tag=='section':self.sections.pop()
                if tag=='title':self.in_title=False
            def handle_data(self,text):
                if self.in_title:self.title+=text
        parser=Parser();parser.feed((Path(__file__).parents[1]/'web/index.html').read_text(encoding='utf8'))
        self.assertEqual(parser.title,'小D控制台')
        for name in ('feature-codex_wake','feature-computer_music','feature-iot_devices','iot-register-form'):
            self.assertIn('integrations-page',parser.parents[name]);self.assertNotIn('settings-page',parser.parents[name])
