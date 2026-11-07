import unittest
from test_service_http import RealHttpServiceTests, request
class FakeBridge:
    def __init__(self):self.calls=0
    def status(self):return {'ok':True,'phase':'pairing_required','automatic':True}
    def rescan(self):return self.status()
    def submit(self,payload):self.calls+=1;return {'ok':True,'job_id':'a'*32}
class BleHttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fixture=type('_BleFixture',(RealHttpServiceTests,),{})
        cls.fixture.setUpClass();cls.base=cls.fixture.base;cls.bridge=FakeBridge()
        cls.fixture.server.ctx['ble_bridge']=cls.bridge
    @classmethod
    def tearDownClass(cls):cls.fixture.tearDownClass()
    def test_status_through_actual_production_router_chain(self):
        code,data=request(self.base,'/api/device/ble/status');self.assertEqual(code,200);self.assertTrue(data['automatic'])
    def test_scan_uses_same_origin_json(self):
        code,_=request(self.base,'/api/device/ble/scan',method='POST',payload={});self.assertEqual(code,200)
    def test_credential_post_rejects_cross_origin(self):
        before=self.bridge.calls
        code,_=request(self.base,'/api/device/ble/provision',method='POST',payload={},origin='https://untrusted.example')
        self.assertEqual(code,403);self.assertEqual(self.bridge.calls,before)
    def test_plain_text_rejected_before_dispatch(self):
        code,_=request(self.base,'/api/device/ble/provision',method='POST',payload={},content_type='text/plain');self.assertEqual(code,415)
    def test_oversized_post_rejected_before_dispatch(self):
        code,_=request(self.base,'/api/device/ble/provision',method='POST',payload={'padding':'x'*5000});self.assertEqual(code,413)
    def test_non_loopback_peer_is_rejected_before_dispatch(self):
        from types import SimpleNamespace
        responses=[]
        handler=self.fixture.server.RequestHandlerClass
        fake=SimpleNamespace(path='/api/device/ble/status',client_address=('192.168.50.9',123),
            _send_persona_json=lambda code,payload,**kwargs:responses.append((code,payload)))
        handler._handle(fake,'GET')
        self.assertEqual(responses[0][0],403)
        self.assertEqual(responses[0][1]['error'],'ble_local_only')
    def test_valid_local_post_reaches_bridge(self):
        code,data=request(self.base,'/api/device/ble/provision',method='POST',payload={});self.assertEqual(code,202);self.assertEqual(data['job_id'],'a'*32)
