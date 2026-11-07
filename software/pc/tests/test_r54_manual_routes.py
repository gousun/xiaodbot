import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from final_api import FinalApiRouter
from trial_pipeline import TrialApiRouter

class ManualRouteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from tests.test_service_http import RealHttpServiceTests
        cls.fixture=type('_ManualFixture',(RealHttpServiceTests,),{})
        cls.fixture.setUpClass();cls.base=cls.fixture.base
    @classmethod
    def tearDownClass(cls):cls.fixture.tearDownClass()
    def request(self,path,**kwargs):
        from tests.test_service_http import request
        return request(self.base,path,method='POST',**kwargs)
    def test_production_dispatches_only_manual_and_control_to_original_handler(self):
        for path in ('/api/device/manual','/api/device/control'):
            with patch('ui_server.ApiRouter.handle',return_value=(200,{'ok':True})) as handler:
                self.assertEqual(FinalApiRouter().handle('POST',path,{},b'{}',{}),(200,{'ok':True}))
                handler.assert_called_once_with('POST',path,{},b'{}',{})
        self.assertEqual(TrialApiRouter().handle('POST','/api/device/manual',{},b'{}',{})[0],403)
    def test_duplicate_keys_rejected_before_mutation(self):
        with patch('ui_server.ApiRouter.handle') as handler:
            result=FinalApiRouter().handle('POST','/api/device/manual',{},b'{"enabled":true,"enabled":false}',{})
            self.assertEqual(result[0],400);handler.assert_not_called()
    def test_same_origin_json_reaches_original_handler(self):
        with patch('ui_server.ApiRouter._api_device_manual',return_value=(200,{'ok':True})) as handler:
            code,_=self.request('/api/device/manual',payload={'enabled':True},origin=self.base)
            self.assertEqual(code,200);handler.assert_called_once()
    def test_cross_origin_and_plain_text_cannot_dispatch(self):
        for path in ('/api/device/manual','/api/device/control'):
            with patch('ui_server.ApiRouter._api_device_manual') as manual,patch('ui_server.ApiRouter._api_device_control') as control:
                self.assertEqual(self.request(path,payload={},origin='https://untrusted.example')[0],403)
                self.assertEqual(self.request(path,payload={},content_type='text/plain')[0],415)
                manual.assert_not_called();control.assert_not_called()
    def test_oversized_body_rejected_before_dispatch(self):
        for path in ('/api/device/manual','/api/device/control'):
            self.assertEqual(self.request(path,payload={'padding':'x'*5000})[0],413)
    def test_nonlocal_peer_rejected(self):
        response=[]
        fake=SimpleNamespace(path='/api/device/manual',client_address=('192.168.1.4',1),
            _send_persona_json=lambda code,body,**kw:response.append((code,body)))
        self.fixture.server.RequestHandlerClass._handle(fake,'POST')
        self.assertEqual(response[0][0],403)
        self.assertEqual(response[0][1]['error'],'manual_local_only')
    def test_unowned_control_remains_rejected(self):
        code,body=self.request('/api/device/control',payload={'lease_id':'wrong','seq':1,'linear':0,'turn':0},origin=self.base)
        self.assertEqual(code,400)
        self.assertIn('lease',body['error'])
    def test_real_link_rejects_stale_sequence_and_unarmed_motion(self):
        from device_link import DeviceLink
        link=DeviceLink(host='127.0.0.1',port=0)
        try:
            lease,_=link.enable_manual()
            # No readiness ACK or arm confirmation is fabricated for this test.
            result=link.control({'lease_id':lease,'seq':1,'linear':1,'turn':0})
            self.assertFalse(result['manual']['armed'])
            with self.assertRaises(ValueError):link.control({'lease_id':lease,'seq':1,'linear':0,'turn':0})
        finally:link.close()

if __name__=='__main__':unittest.main()
