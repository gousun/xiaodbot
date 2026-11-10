"""独立模式云端接口：配置存储、脱敏、导入与下发。

三轮护栏：
1. 存储层不泄露密钥原文，留空代表保留、清空必须显式传 __clear__。
2. 指纹必须与固件逐字节一致——这里的固定向量来自 C 侧同一算法的实跑结果，
   任何人改动拼接格式都会立刻失败。
3. 切独立模式时才比对并下发，指纹相同就不重写设备 NVS。
"""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from cloud_endpoint import CloudEndpoint, DEFAULTS, fingerprint
from device_link import DeviceLink
from final_api import FinalApiRouter

# C 侧 device_config_fingerprint() 的实测输出，见验证脚本注释。
FP_EMPTY = '38a9e9e7'
FP_EMPTY_NO_VISION = '38ac287e'
FP_SAMPLE = '506b2172'

SAMPLE = {
    'asr_url': 'https://api.xiaomimimo.com/v1/chat/completions', 'asr_key': 'k1',
    'asr_model': 'mimo-v2.5-asr',
    'llm_url': 'https://api.deepseek.com', 'llm_key': 'k2', 'llm_model': 'deepseek-flash',
    'tts_url': 'https://api.xiaomimimo.com/v1/chat/completions', 'tts_key': 'k1',
    'tts_voice': 'mimo_default',
}


def sample_values():
    values = dict(DEFAULTS)
    values.update(SAMPLE)
    return values


class FingerprintContractTests(unittest.TestCase):
    def test_matches_firmware_vectors(self):
        self.assertEqual(fingerprint(DEFAULTS, True), FP_EMPTY)
        self.assertEqual(fingerprint(DEFAULTS, False), FP_EMPTY_NO_VISION)
        self.assertEqual(fingerprint(sample_values(), True), FP_SAMPLE)

    def test_any_field_change_changes_fingerprint(self):
        values = sample_values()
        base = fingerprint(values, True)
        for name in ('asr_key', 'llm_key', 'tts_url', 'tts_voice'):
            changed = dict(values)
            changed[name] = changed[name] + 'x'
            self.assertNotEqual(fingerprint(changed, True), base, name)

    def test_vision_toggle_changes_fingerprint(self):
        self.assertNotEqual(fingerprint(sample_values(), True),
                            fingerprint(sample_values(), False))


class CloudEndpointStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.store = CloudEndpoint(path=self.root / 'endpoint.json',
                                   config_path=self.root / 'config.json')

    def tearDown(self):
        self.temp.cleanup()

    def test_defaults_are_not_ready_and_have_no_keys(self):
        status = self.store.status()
        self.assertFalse(status['ready'])
        self.assertEqual(status['keys'], {'asr_key': 'unset', 'llm_key': 'unset', 'tts_key': 'unset'})
        self.assertIn('asr_url', status['missing'])

    def test_saved_keys_are_reported_as_set_never_as_text(self):
        result = self.store.save(SAMPLE)
        self.assertTrue(result['ok'])
        self.assertTrue(result['ready'])
        self.assertEqual(result['keys']['asr_key'], 'set')
        self.assertNotIn('k1', json.dumps(result))
        self.assertEqual(result['values']['asr_model'], 'mimo-v2.5-asr')

    def test_blank_key_keeps_previous_value(self):
        self.store.save(SAMPLE)
        result = self.store.save({'asr_key': ''})
        self.assertTrue(result['ok'])
        self.assertEqual(result['keys']['asr_key'], 'set')
        self.assertEqual(self.store.payload_for_device()['asr_key'], 'k1')

    def test_explicit_clear_token_removes_key(self):
        self.store.save(SAMPLE)
        result = self.store.save({'asr_key': '__clear__'})
        self.assertTrue(result['ok'])
        self.assertEqual(result['keys']['asr_key'], 'unset')
        self.assertFalse(result['ready'])

    def test_rejects_plain_http_endpoint(self):
        result = self.store.save({'llm_url': 'http://api.example.com'})
        self.assertEqual(result['error'], 'insecure_llm_url')

    def test_rejects_overlong_field(self):
        result = self.store.save({'asr_model': 'x' * 48})
        self.assertEqual(result['error'], 'too_long_asr_model')

    def test_rejects_unknown_field(self):
        self.assertEqual(self.store.save({'asr_token': 'x'})['error'], 'invalid_fields')
        self.assertEqual(self.store.save({})['error'], 'invalid_fields')

    def test_survives_reload_and_keeps_pending_flag(self):
        self.store.save(SAMPLE)
        reloaded = CloudEndpoint(path=self.root / 'endpoint.json')
        self.assertEqual(reloaded.payload_for_device()['llm_model'], 'deepseek-flash')
        self.assertTrue(reloaded.pending_sync)
        self.assertEqual(reloaded.fingerprint(), FP_SAMPLE)

    def test_corrupt_file_falls_back_instead_of_raising(self):
        (self.root / 'endpoint.json').write_text('{not json', encoding='utf-8')
        broken = CloudEndpoint(path=self.root / 'endpoint.json')
        self.assertEqual(broken.load_error, 'stored_endpoint_invalid')
        self.assertFalse(broken.status()['ready'])

    def test_import_takes_asr_from_mimo_but_leaves_tts_empty(self):
        # 上板实测结论：ASR 可以用 MiMo 的一次性 HTTP，TTS 不行——固件只实现了
        # Ark 的逐行 JSON 单向流。所以这里断言「ASR 有值、TTS 三项留空、有提示」，
        # 而不是把 MiMo 的 voice 名字预填进 Ark 的表单。
        (self.root / 'config.json').write_text(json.dumps({
            'llm': {'base_url': 'https://api.deepseek.com/', 'api_key': 'sk-llm',
                    'model': 'deepseek-flash'},
            'voice_provider_rollback_r30': {
                'asr': {'provider': 'mimo', 'base_url': 'https://api.xiaomimimo.com/v1',
                        'api_key': 'sk-voice', 'model': 'mimo-v2.5-asr'},
                'tts': {'provider': 'mimo', 'base_url': 'https://api.xiaomimimo.com/v1',
                        'api_key': 'sk-voice', 'voice': 'mimo_default'},
            },
        }), encoding='utf-8')
        result = self.store.import_from_config()
        self.assertTrue(result['ok'])
        self.assertEqual(result['suggested']['asr_url'],
                         'https://api.xiaomimimo.com/v1/chat/completions')
        self.assertEqual(result['suggested']['llm_url'], 'https://api.deepseek.com')
        self.assertEqual(result['suggested']['tts_url'], '')
        self.assertEqual(result['suggested']['tts_key'], '')
        self.assertEqual(result['suggested']['tts_voice'], '')
        self.assertTrue(any('TTS' in note for note in result['notes']))

    def test_import_explains_that_ark_asr_cannot_run_on_device(self):
        (self.root / 'config.json').write_text(json.dumps({
            'llm': {'base_url': 'https://api.deepseek.com', 'api_key': 'sk-llm',
                    'model': 'deepseek-flash'},
            'asr': {'provider': 'ark', 'api_key': 'ark-key'},
            'tts': {'provider': 'ark', 'api_key': 'ark-key', 'voice': 'zh_female_vv_uranus_bigtts',
                    'resource_id': 'seed-tts-2.0'},
        }), encoding='utf-8')
        result = self.store.import_from_config()
        self.assertTrue(result['ok'])
        self.assertEqual(result['suggested']['asr_url'], '')
        self.assertEqual(result['suggested']['tts_url'],
                         'https://openspeech.bytedance.com/api/v3/plan/tts/unidirectional')
        self.assertEqual(result['suggested']['tts_voice'], 'zh_female_vv_uranus_bigtts')
        self.assertEqual(result['suggested']['tts_resource'], 'seed-tts-2.0')
        self.assertTrue(any('WebSocket' in note for note in result['notes']))


class CloudEndpointRouteTests(unittest.TestCase):
    def setUp(self):
        self.router = FinalApiRouter()
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.store = CloudEndpoint(path=self.root / 'endpoint.json',
                                   config_path=self.root / 'config.json')

    def tearDown(self):
        self.temp.cleanup()

    def _ctx(self, link=None):
        return {'cloud_endpoint': self.store, 'device_link': link if link is not None else Mock()}

    def test_missing_store_reports_unavailable(self):
        code, result = self.router.handle('GET', '/api/device/cloud-endpoint', {}, None, {})
        self.assertEqual(code, 503)
        self.assertEqual(result['error'], 'cloud_endpoint_unavailable')

    def test_get_never_returns_key_text(self):
        self.store.save(SAMPLE)
        link = Mock()
        link.status.return_value = {'device': {'connected': True}}
        code, result = self.router.handle('GET', '/api/device/cloud-endpoint', {}, None,
                                          self._ctx(link))
        self.assertEqual(code, 200)
        self.assertEqual(result['keys']['llm_key'], 'set')
        self.assertNotIn('k2', json.dumps(result))

    def test_get_clears_pending_once_device_reports_same_fingerprint(self):
        self.store.save(SAMPLE)
        link = Mock()
        link.status.return_value = {'device': {'connected': True, 'cloud_fingerprint': FP_SAMPLE,
                                               'cloud_ready': True}}
        code, result = self.router.handle('GET', '/api/device/cloud-endpoint', {}, None,
                                          self._ctx(link))
        self.assertEqual(code, 200)
        self.assertFalse(result['pending_sync'])
        self.assertEqual(result['device_fingerprint'], FP_SAMPLE)

    def test_post_requires_values_object(self):
        code, result = self.router.handle('POST', '/api/device/cloud-endpoint', {},
                                          json.dumps({'config': {}}).encode(), self._ctx())
        self.assertEqual(code, 400)
        self.assertEqual(result['error'], 'invalid_fields')

    def test_post_saves_without_pushing_by_default(self):
        link = Mock()
        code, result = self.router.handle('POST', '/api/device/cloud-endpoint', {},
                                          json.dumps({'values': SAMPLE}).encode(), self._ctx(link))
        self.assertEqual(code, 200)
        self.assertFalse(result['applied'])
        link.push_cloud_config.assert_not_called()

    def test_post_apply_pushes_full_payload(self):
        link = Mock()
        link.status.return_value = {'device': {'connected': True}}
        code, result = self.router.handle('POST', '/api/device/cloud-endpoint', {},
                                          json.dumps({'values': SAMPLE, 'apply': True}).encode(),
                                          self._ctx(link))
        self.assertEqual(code, 200)
        self.assertTrue(result['applied'])
        pushed = link.push_cloud_config.call_args[0][0]
        self.assertEqual(pushed['asr_model'], 'mimo-v2.5-asr')
        self.assertNotIn('pending_sync', pushed)


class SwitchCredentialSyncTests(unittest.TestCase):
    """切独立模式时的比对：只在指纹不一致时把凭据一起带下去。"""

    def setUp(self):
        self.link = DeviceLink()
        with self.link._lock:
            self.link._epoch = 4
            # 只有声明了 cloud_config_v1 的固件才接受凭据下发。
            self.link._device.update(connected=True, session_id='s',
                                     capabilities=['run_mode_v1', 'cloud_config_v1'])

    def _queued(self):
        return self.link._out.get_nowait()

    def test_matching_fingerprint_skips_credentials(self):
        with self.link._lock:
            self.link._device['telemetry'] = {'cloud_fp': FP_SAMPLE}
        self.link.set_run_mode('standalone', cloud_config=SAMPLE, cloud_fingerprint=FP_SAMPLE)
        queued = self._queued()
        self.assertEqual(queued['payload'], {'mode': 'standalone'})

    def test_different_fingerprint_carries_credentials(self):
        with self.link._lock:
            self.link._device['telemetry'] = {'cloud_fp': 'deadbeef'}
        status = self.link.set_run_mode('standalone', cloud_config=SAMPLE,
                                        cloud_fingerprint=FP_SAMPLE)
        queued = self._queued()
        self.assertEqual(queued['payload']['mode'], 'standalone')
        self.assertEqual(queued['payload']['config'], SAMPLE)
        self.assertTrue(status['cloud_synced'])

    def test_unknown_device_fingerprint_is_treated_as_mismatch(self):
        status = self.link.set_run_mode('standalone', cloud_config=SAMPLE,
                                        cloud_fingerprint=FP_SAMPLE)
        self.assertIn('config', self._queued()['payload'])
        self.assertTrue(status['cloud_synced'])

    def test_pc_mode_never_carries_credentials(self):
        self.link.set_run_mode('pc', cloud_config=SAMPLE, cloud_fingerprint=FP_SAMPLE)
        self.assertEqual(self._queued()['payload'], {'mode': 'pc'})

    def test_push_cloud_config_uses_its_own_op(self):
        self.link.push_cloud_config(SAMPLE)
        queued = self._queued()
        self.assertEqual(queued['op'], 'cloud_config')
        self.assertEqual(queued['payload'], {'config': SAMPLE})

    def test_push_requires_a_connected_device(self):
        bare = DeviceLink()
        with self.assertRaises(RuntimeError):
            bare.push_cloud_config(SAMPLE)

    def test_old_firmware_gets_no_credentials_and_is_flagged(self):
        """旧固件没有 cloud_config_v1：不塞无用字段，而是明确告知需要升级。"""
        with self.link._lock:
            self.link._device['capabilities'] = ['run_mode_v1']
        status = self.link.set_run_mode('standalone', cloud_config=SAMPLE,
                                        cloud_fingerprint=FP_SAMPLE)
        self.assertNotIn('config', self._queued()['payload'])
        self.assertTrue(status['cloud_unsupported'])
        self.assertFalse(status['cloud_synced'])


if __name__ == '__main__':
    unittest.main()
