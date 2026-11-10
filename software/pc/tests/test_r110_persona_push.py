"""人设下发（`op="persona"`）。

独立模式没有 PC 供 prompt，人设必须落在设备 NVS 里。这条链路上有两个
容易出错的点，测试就盯这两处：

1. 旧固件不认识 persona：必须明确拒绝，而不是“命令排进去了就当成功”。
2. 人设超过设备 prompt 预算：必须在 UTF-8 边界截断并把 truncated 报给控制台，
   静默丢弃会让机器人用半段人格说话，现场几乎无法察觉。
"""
import json
import unittest
from unittest.mock import Mock

from device_link import DEVICE_PERSONA_MAX_BYTES, DeviceLink
from final_api import FinalApiRouter


class PersonaCommandTests(unittest.TestCase):
    def setUp(self):
        self.link = DeviceLink()

    def _connect(self, capabilities=('persona_v1',)):
        with self.link._lock:
            self.link._epoch = 4
            self.link._diag_connection_generation = 2
            self.link._device.update(connected=True, session_id='s',
                                     capabilities=list(capabilities))

    def test_queues_persona_command(self):
        self._connect()
        status = self.link.push_persona('你是小D。')
        queued = self.link._out.get_nowait()
        self.assertEqual(queued['op'], 'persona')
        self.assertEqual(queued['payload'], {'text': '你是小D。'})
        self.assertEqual(queued['session_id'], 's')
        self.assertEqual(status['persona_bytes'], len('你是小D。'.encode('utf-8')))
        self.assertFalse(status['persona_truncated'])

    def test_refuses_when_firmware_lacks_capability(self):
        self._connect(capabilities=('run_mode_v1',))
        with self.assertRaises(RuntimeError):
            self.link.push_persona('你是小D。')
        self.assertEqual(self.link._out.qsize(), 0)

    def test_refuses_empty_text(self):
        self._connect()
        with self.assertRaises(ValueError):
            self.link.push_persona('   ')
        self.assertEqual(self.link._out.qsize(), 0)

    def test_refuses_without_device_session(self):
        with self.assertRaises(RuntimeError):
            self.link.push_persona('你是小D。')
        self.assertEqual(self.link._out.qsize(), 0)

    def test_truncates_on_utf8_boundary(self):
        self._connect()
        # 1 个 ASCII + 1000 个汉字 = 3001 字节，正好比上限多 1 字节，
        # 截断点会落在最后一个汉字的中间。
        text = 'a' + '小' * 1000
        status = self.link.push_persona(text)
        queued = self.link._out.get_nowait()
        sent = queued['payload']['text']
        self.assertTrue(status['persona_truncated'])
        self.assertLessEqual(len(sent.encode('utf-8')), DEVICE_PERSONA_MAX_BYTES)
        # 截断后必须是合法 UTF-8，且不能留下半个汉字。
        self.assertEqual(sent.encode('utf-8').decode('utf-8'), sent)
        self.assertTrue(sent.startswith('a小'))
        self.assertNotIn('\ufffd', sent)


class PersonaRouteTests(unittest.TestCase):
    def setUp(self):
        self.router = FinalApiRouter()

    def _post(self, ctx):
        return self.router.handle('POST', '/api/device/run-mode', {},
                                  json.dumps({'mode': 'standalone'}).encode(), ctx)

    def test_switch_pushes_console_persona(self):
        link = Mock()
        link.set_run_mode.return_value = {'device': {'connected': True, 'run_mode': 'standalone'}}
        link.push_persona.return_value = {'persona_bytes': 12, 'persona_truncated': False}
        persona = Mock()
        persona.snapshot.return_value = Mock(text='你是小D，活泼。')
        code, result = self._post({'device_link': link, 'persona': persona})
        self.assertEqual(code, 200)
        link.push_persona.assert_called_once_with('你是小D，活泼。')
        self.assertEqual(result['persona'], {'pushed': True, 'bytes': 12,
                                             'truncated': False, 'error': None})

    def test_switch_reports_truncation(self):
        link = Mock()
        link.set_run_mode.return_value = {'device': {'connected': True, 'run_mode': 'standalone'}}
        link.push_persona.return_value = {'persona_bytes': 3000, 'persona_truncated': True}
        persona = Mock()
        persona.snapshot.return_value = Mock(text='很长的人设')
        _, result = self._post({'device_link': link, 'persona': persona})
        self.assertTrue(result['persona']['truncated'])

    def test_persona_failure_does_not_undo_the_switch(self):
        # 能对话但语气不对，比切不回去要好：模式必须保持已切换。
        link = Mock()
        link.set_run_mode.return_value = {'device': {'connected': True, 'run_mode': 'standalone'}}
        link.push_persona.side_effect = RuntimeError('firmware does not accept persona')
        persona = Mock()
        persona.snapshot.return_value = Mock(text='你是小D。')
        code, result = self._post({'device_link': link, 'persona': persona})
        self.assertEqual(code, 200)
        self.assertEqual(result['run_mode'], 'standalone')
        self.assertFalse(result['persona']['pushed'])
        self.assertIn('persona', result['persona']['error'])

    def test_no_persona_provider_is_not_an_error(self):
        link = Mock()
        link.set_run_mode.return_value = {'device': {'connected': True, 'run_mode': 'standalone'}}
        code, result = self._post({'device_link': link})
        self.assertEqual(code, 200)
        link.push_persona.assert_not_called()
        self.assertFalse(result['persona']['pushed'])

    def test_returning_to_pc_does_not_touch_persona(self):
        link = Mock()
        link.set_run_mode.return_value = {'device': {'connected': True, 'run_mode': 'pc'}}
        persona = Mock()
        persona.snapshot.return_value = Mock(text='你是小D。')
        code, result = self.router.handle('POST', '/api/device/run-mode', {},
                                          json.dumps({'mode': 'pc'}).encode(),
                                          {'device_link': link, 'persona': persona})
        self.assertEqual(code, 200)
        link.push_persona.assert_not_called()
        self.assertFalse(result['persona']['pushed'])


if __name__ == '__main__':
    unittest.main()
