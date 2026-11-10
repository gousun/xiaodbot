"""运行模式（PC 依赖 / 独立）路由与命令装配。

设备是模式的唯一权威：路由不缓存“上次设置成功的模式”，断连时如实返回
run_mode=None，而不是给出一个和设备不一致的答案。
"""
import json
import unittest
from unittest.mock import Mock

import time

from device_link import DeviceLink
from final_api import FinalApiRouter


class RunModeRouteTests(unittest.TestCase):
    def setUp(self):
        self.router = FinalApiRouter()

    def test_missing_link_reports_unavailable(self):
        code, result = self.router.handle('GET', '/api/device/run-mode', {}, None, {})
        self.assertEqual(code, 503)
        self.assertEqual(result['error'], 'device_link_unavailable')

    def test_get_returns_device_reported_mode(self):
        link = Mock()
        link.status.return_value = {'device': {'connected': True, 'run_mode': 'standalone'}}
        code, result = self.router.handle('GET', '/api/device/run-mode', {}, None, {'device_link': link})
        self.assertEqual(code, 200)
        self.assertEqual(result['run_mode'], 'standalone')
        self.assertTrue(result['connected'])

    def test_get_before_first_status_does_not_invent_a_mode(self):
        link = Mock()
        link.status.return_value = {'device': {'connected': True}}
        code, result = self.router.handle('GET', '/api/device/run-mode', {}, None, {'device_link': link})
        self.assertEqual(code, 200)
        self.assertIsNone(result['run_mode'])

    def test_get_exposes_cloud_credential_state_without_leaking_contents(self):
        link = Mock()
        link.status.return_value = {'device': {'connected': True, 'run_mode': 'standalone',
                                               'cloud_ready': False}}
        code, result = self.router.handle('GET', '/api/device/run-mode', {}, None, {'device_link': link})
        self.assertEqual(code, 200)
        self.assertIs(result['cloud_ready'], False)
        self.assertNotIn('asr_key', json.dumps(result))

    def test_post_rejects_unknown_mode_and_extra_fields(self):
        link = Mock()
        ctx = {'device_link': link}
        self.assertEqual(self.router.handle('POST', '/api/device/run-mode', {},
                                            json.dumps({'mode': 'offline'}).encode(), ctx)[1]['error'], 'invalid_mode')
        self.assertEqual(self.router.handle('POST', '/api/device/run-mode', {},
                                            json.dumps({'mode': 'pc', 'force': True}).encode(), ctx)[1]['error'], 'invalid_fields')
        link.set_run_mode.assert_not_called()

    def test_post_propagates_link_refusal(self):
        link = Mock()
        link.set_run_mode.side_effect = RuntimeError('device is not connected')
        code, result = self.router.handle('POST', '/api/device/run-mode', {},
                                          json.dumps({'mode': 'standalone'}).encode(), {'device_link': link})
        self.assertEqual(code, 409)
        self.assertEqual(result['error'], 'device is not connected')

    def test_post_reports_confirmed_mode(self):
        link = Mock()
        link.set_run_mode.return_value = {'device': {'connected': True, 'run_mode': 'standalone'}}
        code, result = self.router.handle('POST', '/api/device/run-mode', {},
                                          json.dumps({'mode': 'standalone'}).encode(), {'device_link': link})
        self.assertEqual(code, 200)
        self.assertEqual(result['requested'], 'standalone')
        self.assertEqual(result['run_mode'], 'standalone')
        link.set_run_mode.assert_called_once_with('standalone', cloud_config=None,
                                                  cloud_fingerprint=None)


class RunModeCommandTests(unittest.TestCase):
    def setUp(self):
        self.link = DeviceLink()

    def _connect(self):
        with self.link._lock:
            self.link._epoch = 4
            self.link._diag_connection_generation = 2
            self.link._device.update(connected=True, session_id='s')

    def test_refuses_without_a_device_session(self):
        with self.assertRaises(RuntimeError):
            self.link.set_run_mode('standalone')
        self.assertEqual(self.link._out.qsize(), 0)

    def test_refuses_while_manual_lease_is_active(self):
        self._connect()
        with self.link._lock:
            self.link._manual.update(enabled=True)
        with self.assertRaises(RuntimeError):
            self.link.set_run_mode('standalone')
        self.assertEqual(self.link._out.qsize(), 0)

    def test_queues_run_mode_command_with_payload(self):
        self._connect()
        status = self.link.set_run_mode('standalone')
        queued = self.link._out.get_nowait()
        self.assertEqual(queued['op'], 'run_mode')
        self.assertEqual(queued['payload'], {'mode': 'standalone'})
        self.assertEqual(queued['session_id'], 's')
        self.assertEqual(queued['epoch'], 4)
        self.assertEqual(status['device']['connected'], True)

    def test_rejects_unknown_mode(self):
        with self.assertRaises(ValueError):
            self.link.set_run_mode('ai')


if __name__ == '__main__':
    unittest.main()
