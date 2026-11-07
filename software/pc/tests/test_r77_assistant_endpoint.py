import io,json,tempfile,unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock,patch
from assistant_endpoint import AssistantEndpoint,AssistantClient,NoRedirect
from final_api import FinalApiRouter
from service import Service,ServiceConfig
import one_click

class EndpointTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.path=Path(self.tmp.name)/'assistant_model.local.json'
        self.pipeline=SimpleNamespace(action_base_url='http://127.0.0.1:8081/v1',action_model_name='xiaod-action',
            config={'llm':{'api_key':'fixture-secret','base_url':'https://example.com/v1','model':'fixture-model'}})
        self.runtime=SimpleNamespace(stop=Mock())
        self.endpoint=AssistantEndpoint(self.pipeline,self.path,runtime=self.runtime)
        self.pipeline._assistant_endpoint=self.endpoint
    def test_primary_cloud_config_never_returns_secret(self):
        with patch.object(self.endpoint,'test',return_value={'ok':True}):
            result=self.endpoint.apply({'use_primary_cloud':True})
        self.assertTrue(result['ok']);self.assertNotIn('fixture-secret',json.dumps(result))
        self.assertNotIn('api_key',result);self.assertTrue(result['api_key_set'])
        self.assertEqual(self.endpoint.client().profile['api_key'],'fixture-secret')
        self.assertEqual(self.endpoint.client().model,'fixture-model')
        self.runtime.stop.assert_called_once()
        restored=AssistantEndpoint(self.pipeline,self.path)
        self.assertEqual(restored.status()['provider'],'cloud')
    def test_failed_probe_does_not_apply_or_interrupt(self):
        with patch.object(self.endpoint,'test',return_value={'ok':False,'error':'assistant_connection_failed'}):
            self.assertFalse(self.endpoint.apply({'use_primary_cloud':True})['ok'])
        self.assertEqual(self.endpoint.status()['provider'],'local');self.assertFalse(self.path.exists())
        self.runtime.stop.assert_not_called()
    def test_blank_key_preserves_only_the_same_endpoint(self):
        self.endpoint.profile={'provider':'cloud','base_url':'https://example.com/v1','model':'a','api_key':'fixture-secret'}
        self.assertEqual(self.endpoint._validate({'provider':'cloud','base_url':'https://example.com/v1','model':'b','api_key':''})['api_key'],'fixture-secret')
        with self.assertRaises(ValueError):self.endpoint._validate({'provider':'cloud','base_url':'https://other.example/v1','model':'b','api_key':''})
    def test_local_and_cloud_address_contracts(self):
        for provider,url in [('local','http://public.example/v1'),('cloud','http://public.example/v1'),
                             ('cloud','https://user:pass@example.com/v1'),('cloud','https://example.com/v1?api_key=secret')]:
            with self.subTest(url=url),self.assertRaises(ValueError):
                self.endpoint._validate({'provider':provider,'base_url':url,'model':'a','api_key':'fixture-secret'})
        self.assertEqual(self.endpoint._validate({'provider':'local','base_url':'http://192.168.1.2:8000/v1','model':'a'})['provider'],'local')
    def test_transport_attaches_key_only_to_configured_destination_and_handles_json_mode(self):
        sent=[]
        def transport(request,**kw):sent.append(json.loads(request.data));self.assertEqual(request.get_header('Authorization'),'Bearer fixture-secret');return io.BytesIO(b'{}')
        profile={'provider':'cloud','base_url':'https://example.com/v1','model':'a','api_key':'fixture-secret'}
        client=AssistantClient(profile,opener=transport)
        from urllib.request import Request
        body={'messages':[{'role':'system','content':'prompt'}],'response_format':{'type':'json_schema','json_schema':{'schema':{'type':'object'}}}}
        client._open(Request('http://127.0.0.1/ignored',data=json.dumps(body).encode())).close()
        self.assertEqual(sent[0]['response_format'],{'type':'json_object'})
        self.assertIn('JSON Schema',sent[0]['messages'][0]['content'])
        self.assertNotIn('thinking',sent[0])
        with self.assertRaises(ValueError):NoRedirect().redirect_request(None,None,None,None,None,None)
    def test_strict_route_payload_and_shutdown_confirmation(self):
        router=FinalApiRouter();ctx={'pipeline':self.pipeline,'request_shutdown':Mock(return_value={'ok':True,'state':'stopping'})}
        for raw in (b'{}',b'{"confirm":1}',b'{"confirm":false}',b'{"confirm":true,"extra":1}',b'{"confirm":true,"confirm":true}'):
            self.assertEqual(router.handle('POST','/api/service/shutdown',{},raw,ctx)[0],400)
        self.assertEqual(router.handle('POST','/api/service/shutdown',{},b'{"confirm":true}',ctx)[0],202)
        ctx['request_shutdown'].assert_called_once()
        self.assertNotIn('fixture-secret',json.dumps(router.handle('GET','/api/assistant-model',{},None,ctx)[1]))
    def test_context_uses_coordinated_prompt_and_cloud_transport(self):
        sent=[]
        raw=json.dumps({'choices':[{'finish_reason':'stop','message':{'content':'{"expression":"neutral","action":null}'}}]}).encode()
        def transport(request,**kwargs):sent.append(json.loads(request.data));return io.BytesIO(raw)
        client=AssistantClient({'provider':'cloud','base_url':'https://example.com/v1','model':'fixture','api_key':'fixture-secret'},opener=transport)
        self.assertEqual(client.infer('context',{'current_user':'不要动','history':[],'robot':{}}),{'action':None})
        self.assertEqual(sent[0]['response_format'],{'type':'json_object'})
        self.assertIn('expression',sent[0]['messages'][0]['content'])
    def test_shutdown_is_delayed_idempotent_and_uses_service_lifecycle(self):
        host=Service(ServiceConfig());callback=Mock();host.objects['request_stop']=callback
        with patch('service.threading.Timer') as timer:
            self.assertTrue(host.request_shutdown()['ok']);self.assertTrue(host.request_shutdown()['ok'])
            timer.assert_called_once_with(.5,callback);timer.return_value.start.assert_called_once()
        callback.assert_not_called()
    def test_cloud_or_external_local_endpoint_does_not_launch_bundled_model(self):
        for provider,url in [('cloud','https://example.com/v1'),('local','http://192.168.1.2:8000/v1')]:
            self.path.write_text(json.dumps({'provider':provider,'base_url':url,'model':'a','api_key':'fixture-secret'}))
            self.assertEqual([s.name for s in one_click.default_specs(self.tmp.name)],['pc_service'])
    def test_default_local_keeps_existing_launcher_behavior(self):
        self.assertEqual([s.name for s in one_click.default_specs(self.tmp.name)],['local_model','pc_service'])

if __name__=='__main__':unittest.main()
