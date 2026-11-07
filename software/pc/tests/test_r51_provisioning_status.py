import unittest
from device_link import DeviceLink
class ProvisioningStatusTests(unittest.TestCase):
    def test_only_correlated_fixed_status_is_exposed(self):
        link=DeviceLink()
        for identity,state,expected in [('a'*32,'connected',True),('a'*33,'connected',False),('g'*32,'connected',False),('a'*32,'raw private message',False),('a'*32,{'secret':'value'},False)]:
            link._handle_device_message({'type':'device.status','proto':1,'provisioning_id':identity,'provisioning_state':state,'ssid':'private','password':'private'})
            t=link.status()['device']['telemetry']
            self.assertEqual('provisioning_id' in t,expected)
            self.assertNotIn('ssid',t);self.assertNotIn('password',t)
    def test_result_does_not_survive_unrelated_status(self):
        link=DeviceLink()
        link._handle_device_message({'type':'device.status','proto':1,'provisioning_id':'b'*32,'provisioning_state':'connected'})
        link._handle_device_message({'type':'device.status','proto':1})
        self.assertNotIn('provisioning_id',link.status()['device']['telemetry'])
