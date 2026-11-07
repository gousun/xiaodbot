import threading,unittest
from unittest.mock import Mock
from device_voice import DeviceVoice,VoiceError

class DeviceDiagnosticsTests(unittest.TestCase):
    def voice(self):
        v=DeviceVoice.__new__(DeviceVoice);v._lock=threading.RLock();v._generation=1;v._state={'busy':False}
        v._connection=Mock(return_value={'connection_generation':2,'token':'synthetic-private'})
        v._device_json_on=Mock(return_value={'busy':True,'phase':'cancelling','received_bytes':4096,
            'stream_id':'private-stream','token':'private-token','text':'private-text','rx_err':263})
        return v

    def test_allowlisted_read_only_metadata_and_identity_recheck(self):
        v=self.voice();r=v.device_diagnostics()
        self.assertTrue(r['busy']);self.assertEqual(r['rx_err'],263)
        self.assertNotIn('private',repr(r));self.assertNotIn('stream_id',r)
        v._device_json_on.assert_called_once_with(v._connection.return_value,'/voice/status',timeout=2.0)
        v._connection.assert_called_with(2,expected_token='synthetic-private')

    def test_busy_pc_does_not_add_device_requests(self):
        v=self.voice();v._state['busy']=True
        with self.assertRaises(VoiceError):v.device_diagnostics()
        v._device_json_on.assert_not_called()

    def test_changed_generation_cannot_publish_old_state(self):
        v=self.voice()
        def get(*args,**kwargs):v._generation+=1;return {'busy':False}
        v._device_json_on.side_effect=get
        with self.assertRaises(VoiceError):v.device_diagnostics()

    def test_untrusted_values_are_not_retained(self):
        v=self.voice();v._device_json_on.return_value={'busy':'private','phase':'private','stream_error':['private'],'received_bytes':True,'rx_err':10**20}
        r=v.device_diagnostics();self.assertNotIn('private',repr(r));self.assertNotIn('received_bytes',r);self.assertNotIn('rx_err',r)

if __name__=='__main__':unittest.main()
