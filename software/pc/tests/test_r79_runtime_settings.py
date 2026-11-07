import json,tempfile,threading,time,unittest
from pathlib import Path
from unittest.mock import Mock,patch
from runtime_settings import RuntimeSettings
from voice_session import VoiceSession

class SettingsTests(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup);self.path=Path(self.tmp.name)/'config.json'
  self.original={'llm':{'base_url':'https://primary.example/v1','api_key':'fixture-secret-llm','model':'model-a','provider':'deepseek'},
                 'asr':{'provider':'ark','api_key':'fixture-secret-asr','model':'existing-fixed-model'},
                 'tts':{'provider':'ark','api_key':'fixture-secret-tts','voice':'fixture-voice'},
                 'speech':{'conversation':{'enabled':True,'followup_window_ms':15000}},
                 'custom':{'keep':[1,2,3]},'memory':{'db_path':'private-do-not-expose'}}
  self.path.write_text(json.dumps(self.original,ensure_ascii=False,indent=4),encoding='utf-8');self.manager=RuntimeSettings(self.path)
 def test_get_is_curated_and_never_contains_credentials_or_private_paths(self):
  result=self.manager.status();text=json.dumps(result)
  self.assertNotIn('fixture-secret',text);self.assertNotIn('private-do-not-expose',text)
  self.assertTrue(result['settings']['llm']['api_key_set']);self.assertFalse(result['restart_required'])
 def test_noop_keeps_exact_file_bytes_and_blank_key(self):
  before=self.path.read_bytes();result=self.manager.save({'llm':{'model':'model-a','api_key':'   '}})
  self.assertTrue(result['ok']);self.assertEqual(result['changed'],[]);self.assertEqual(self.path.read_bytes(),before)
 def test_valid_windows_timezone_can_be_saved(self):
  result=self.manager.save({'local_context':{'timezone':'Asia/Shanghai'}})
  self.assertTrue(result['ok']);self.assertEqual(result['settings']['local_context']['timezone'],'Asia/Shanghai')
 def test_partial_save_preserves_unknown_config_and_requires_restart(self):
  result=self.manager.save({'interaction':{'idle_timeout_seconds':90},'llm':{'temperature':.4}})
  self.assertTrue(result['ok']);self.assertTrue(result['restart_required'])
  cfg=json.loads(self.path.read_text());self.assertEqual(cfg['custom'],self.original['custom'])
  self.assertEqual(cfg['llm']['api_key'],'fixture-secret-llm');self.assertEqual(cfg['speech']['conversation']['idle_timeout_ms'],90000)
  self.assertFalse(RuntimeSettings(self.path).status()['restart_required'])
 def test_any_bad_field_rejects_entire_transaction(self):
  before=self.path.read_bytes()
  for payload in ({'llm':{'model':'new'},'interaction':{'idle_timeout_seconds':0}},
                  {'interaction':{'idle_timeout_seconds':True}}, {'interaction':{'idle_timeout_seconds':30.5}},
                  {'llm':{'temperature':float('nan')}},{'llm':{'api_key_set':False}},{'local_context':{'timezone':'invalid-zone'}}):
   with self.subTest(payload=payload):self.assertFalse(self.manager.save(payload)['ok']);self.assertEqual(self.path.read_bytes(),before)
 def test_new_destination_cannot_implicitly_take_old_credentials(self):
  for key in ('','  '):
   result=self.manager.save({'llm':{'base_url':'https://other.example/v1','api_key':key}})
   self.assertEqual(result['error'],'new_destination_key_required')
  self.assertTrue(self.manager.save({'llm':{'base_url':'https://other.example/v1','api_key':'new-fixture-secret'}})['ok'])
  self.assertEqual(json.loads(self.path.read_text())['llm']['api_key'],'new-fixture-secret')
 def test_fixed_speech_protocol_does_not_advertise_inert_fields(self):
  self.assertEqual(self.manager.save({'asr':{'model':'pretend-model'}})['error'],'ark_uses_builtin_endpoint')
  self.assertTrue(self.manager.save({'tts':{'voice':'new-voice'}})['ok'])
 def test_configurable_timeout_keeps_epoch_and_replies_protected(self):
  with patch('voice_session.time.monotonic',return_value=100):
   session=VoiceSession(mode='continuous',idle_timeout_seconds=45);epoch=session.activate()
  with patch('voice_session.time.monotonic',return_value=144):self.assertTrue(session.is_current(epoch))
  with patch('voice_session.time.monotonic',return_value=145):self.assertFalse(session.is_current(epoch))
 def test_device_voice_reads_the_saved_timeout(self):
  from device_voice import DeviceVoice
  from types import SimpleNamespace
  voice=DeviceVoice(SimpleNamespace(status=lambda:{}),None,{'speech':{'conversation':{'idle_timeout_ms':45000},'endpointing':{'enabled':False}}})
  self.assertEqual(voice._session.idle_timeout_seconds,45)
 def test_primary_settings_reach_the_real_completion_request(self):
  from conversation_agent import ConversationAgent
  from trial_pipeline import TrialPipeline
  pipeline=TrialPipeline({'llm':{'model':'fixture','temperature':.4,'thinking':'enabled'}},action_base_url='http://127.0.0.1:8081/v1')
  pipeline._record_llm_request=Mock(return_value=None);pipeline._finish_llm_request=Mock()
  agent=ConversationAgent(complete=lambda *a,**kw:{'tool_calls':[]})
  agent._complete(pipeline,[],[],threading.Event(),time.monotonic()+5,'fixture')
  request=pipeline._record_llm_request.call_args.args[0]
  self.assertEqual(request['temperature'],.4);self.assertEqual(request['extra_body']['thinking']['type'],'enabled')

if __name__=='__main__':unittest.main()
