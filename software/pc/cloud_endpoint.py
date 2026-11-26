"""云端直连模式下，设备直连云端所需的接口与凭据。

为什么单独一份文件，而不是复用 ``config.json``：``config.json`` 是 PC 侧
服务进程的配置（Ark 流式 ASR、本地模型等），字段含义与设备端能力并不一一
对应。设备只能接受一次性 HTTP、``https://`` 且长度受限的端点，混在一起改
一处伤另一处。这里保存的是“准备下发给设备的那一份”。

密钥处理与 ``settings`` 一致：写接口留空表示保留原值，读接口只回 ``set`` /
``unset``，任何日志与错误信息都不带原文。设备同样不回传密钥，只回一个指纹，
两端用同一个算法算出即可判断“要不要重新下发”。
"""
import json
import os
from pathlib import Path
import tempfile
import threading

# 顺序必须与固件 device_config_fingerprint() 的遍历顺序完全一致：
# 指纹参与两端的“配置是否相同”判断，顺序一变就会永远判定为不一致。
FIELD_ORDER = ('asr_url', 'asr_key', 'asr_model',
               'llm_url', 'llm_key', 'llm_model',
               'tts_url', 'tts_key', 'tts_resource', 'tts_voice')

# 与固件 device_config_t 的缓冲区长度一一对应，超长在 PC 侧就拦住。
FIELD_LIMITS = {'asr_url': 127, 'asr_key': 95, 'asr_model': 47,
                'llm_url': 127, 'llm_key': 95, 'llm_model': 47,
                'tts_url': 127, 'tts_key': 95, 'tts_resource': 47, 'tts_voice': 47}
KEY_FIELDS = ('asr_key', 'llm_key', 'tts_key')
URL_FIELDS = ('asr_url', 'llm_url', 'tts_url')
DEFAULTS = {name: '' for name in FIELD_ORDER}
DEFAULTS['vision'] = True

MIMO_CHAT_PATH = '/chat/completions'
ARK_TTS_URL = 'https://openspeech.bytedance.com/api/v3/plan/tts/unidirectional'
ARK_TTS_RESOURCE = 'seed-tts-2.0'


def default_path():
    return Path(os.environ['LOCALAPPDATA']) / 'spheribot/cloud/endpoint.json'


def _valid_url(value):
    # 固件只接受 https://；在 PC 侧先拦住，避免“保存成功但设备拒收”。
    return value == '' or value.startswith('https://')


def fingerprint(values, vision):
    """FNV-1a 32 位。两端各十几行，不依赖 ROM 的 CRC 实现细节。

    拼接格式：``name=value\\x1f`` 逐字段，末尾再加 ``vision=0|1\\x1f``。
    """
    digest = 2166136261
    for name in FIELD_ORDER:
        text = f'{name}={values.get(name, "")}\x1f'
        for byte in text.encode('utf-8'):
            digest = ((digest ^ byte) * 16777619) & 0xFFFFFFFF
    for byte in f'vision={1 if vision else 0}\x1f'.encode('utf-8'):
        digest = ((digest ^ byte) * 16777619) & 0xFFFFFFFF
    return f'{digest:08x}'


class CloudEndpoint:
    """本地保存 + 下发状态。真正推给设备由路由层调用 ``payload_for_device``。"""

    def __init__(self, path=None, config_path=None):
        self.path = Path(path) if path is not None else default_path()
        self.config_path = (Path(config_path) if config_path is not None
                            else Path(__file__).with_name('config.json'))
        self.lock = threading.RLock()
        self.values = dict(DEFAULTS)
        self.pending_sync = False
        self.synced_at = None
        self.load_error = None
        self._load()

    def _load(self):
        if not self.path.exists():
            return
        try:
            saved = json.loads(self.path.read_text(encoding='utf-8'))
            if not isinstance(saved, dict) or not isinstance(saved.get('values'), dict):
                raise ValueError('invalid_shape')
            merged = dict(DEFAULTS)
            for name in FIELD_ORDER:
                raw = saved['values'].get(name, '')
                if not isinstance(raw, str):
                    raise ValueError('invalid_value')
                merged[name] = raw
            merged['vision'] = bool(saved['values'].get('vision', DEFAULTS['vision']))
            self.values = merged
            self.pending_sync = saved.get('pending_sync') is True
            synced = saved.get('synced_at')
            self.synced_at = synced if isinstance(synced, str) else None
        except (OSError, ValueError, UnicodeError):
            # 坏文件不该让控制台整体不可用：回落到空配置，并把原因报出去。
            self.values = dict(DEFAULTS)
            self.load_error = 'stored_endpoint_invalid'

    def _persist_locked(self):
        temporary = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            payload = {'values': dict(self.values), 'pending_sync': self.pending_sync,
                       'synced_at': self.synced_at}
            with tempfile.NamedTemporaryFile('w', encoding='utf-8', dir=self.path.parent,
                                             delete=False) as stream:
                temporary = stream.name
                json.dump(payload, stream, ensure_ascii=False, indent=2)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
            return True
        except OSError:
            if temporary:
                try:
                    Path(temporary).unlink(missing_ok=True)
                except OSError:
                    pass
            return False

    def missing_locked(self):
        """三项都齐才算可用；缺哪项要能说清楚，否则控制台只能给个“失败”。"""
        required = ('asr_url', 'asr_key', 'llm_url', 'llm_key', 'tts_url', 'tts_key')
        return [name for name in required if not self.values.get(name)]

    def payload_for_device(self):
        """下发给设备的扁平对象，键名与固件解析器一致。"""
        with self.lock:
            out = {name: self.values.get(name, '') for name in FIELD_ORDER}
            out['vision'] = bool(self.values.get('vision'))
            return out

    def fingerprint_locked(self):
        return fingerprint(self.values, bool(self.values.get('vision')))

    def fingerprint(self):
        with self.lock:
            return self.fingerprint_locked()

    def status(self):
        with self.lock:
            masked = {name: ('set' if self.values.get(name) else 'unset') for name in KEY_FIELDS}
            plain = {name: self.values.get(name, '') for name in FIELD_ORDER if name not in KEY_FIELDS}
            missing = self.missing_locked()
            return {'ok': True, 'values': plain, 'keys': masked,
                    'vision': bool(self.values.get('vision')),
                    'ready': not missing, 'missing': missing,
                    'fingerprint': self.fingerprint_locked(),
                    'pending_sync': self.pending_sync, 'synced_at': self.synced_at,
                    'load_error': self.load_error}

    def save(self, payload):
        """整份保存；密钥留空沿用旧值。保存成功即标记待下发。"""
        if not isinstance(payload, dict) or not payload:
            return {'ok': False, 'error': 'invalid_fields'}
        allowed = set(FIELD_ORDER) | {'vision'}
        if set(payload) - allowed:
            return {'ok': False, 'error': 'invalid_fields'}
        with self.lock:
            proposed = dict(self.values)
            for name in FIELD_ORDER:
                if name not in payload:
                    continue
                value = payload[name]
                if not isinstance(value, str):
                    return {'ok': False, 'error': f'invalid_{name}'}
                value = value.strip()
                if len(value) > FIELD_LIMITS[name]:
                    return {'ok': False, 'error': f'too_long_{name}'}
                if name in URL_FIELDS and not _valid_url(value):
                    return {'ok': False, 'error': f'insecure_{name}'}
                # 密钥留空 = 保留原值；要清空必须显式传 __clear__，避免误清。
                if name in KEY_FIELDS and value == '':
                    continue
                if name in KEY_FIELDS and value == '__clear__':
                    value = ''
                proposed[name] = value
            if 'vision' in payload:
                if not isinstance(payload['vision'], bool):
                    return {'ok': False, 'error': 'invalid_vision'}
                proposed['vision'] = payload['vision']
            self.values = proposed
            self.pending_sync = True
            if not self._persist_locked():
                return {'ok': False, 'error': 'endpoint_save_failed'}
        return self.status()

    def mark_synced(self, stamp):
        with self.lock:
            if not self.pending_sync and self.synced_at == stamp:
                return
            self.pending_sync = False
            self.synced_at = stamp
            self._persist_locked()

    def import_from_config(self):
        """把 PC 现有配置映射成设备可用的形式，返回值只用于预填表单。

        ASR 取 ``voice_provider_rollback_r30`` 里的 MiMo：一次性 HTTP + base64，
        设备能实现。TTS 反过来只看顶层 Ark：上板实测确认 MiMo 的 TTS 挂在
        chat/completions 的 SSE 上，而固件只实现了 Ark 的逐行 JSON 单向流，
        两者请求体与响应体都不兼容，预填过去等于把设备指到一条死路上。
        """
        try:
            config = json.loads(self.config_path.read_text(encoding='utf-8'))
        except (OSError, ValueError, UnicodeError):
            return {'ok': False, 'error': 'config_unreadable'}
        if not isinstance(config, dict):
            return {'ok': False, 'error': 'config_unreadable'}
        suggested = {name: '' for name in FIELD_ORDER}
        notes = []
        llm = config.get('llm') if isinstance(config.get('llm'), dict) else {}
        if llm.get('base_url') and llm.get('api_key'):
            suggested['llm_url'] = str(llm['base_url']).rstrip('/')
            suggested['llm_key'] = str(llm['api_key'])
            suggested['llm_model'] = str(llm.get('model') or '')
        else:
            notes.append('PC 主对话未配置，对话接口需要手动填写。')

        rollback = config.get('voice_provider_rollback_r30')
        asr = rollback.get('asr') if isinstance(rollback, dict) and isinstance(rollback.get('asr'), dict) else {}
        tts = rollback.get('tts') if isinstance(rollback, dict) and isinstance(rollback.get('tts'), dict) else {}
        if asr.get('provider') == 'mimo' and asr.get('base_url'):
            suggested['asr_url'] = str(asr['base_url']).rstrip('/') + MIMO_CHAT_PATH
            suggested['asr_key'] = str(asr.get('api_key') or '')
            suggested['asr_model'] = str(asr.get('model') or '')
        else:
            notes.append('PC 的 ASR 是流式 WebSocket，设备端不支持，需要另填一次性 HTTP 接口。')
        # TTS 必须优先 Ark：固件只实现了 Ark 的 ``req_params`` 单向流
        # （逐行 JSON 带 PCM）。MiMo 的 TTS 是 chat/completions 上的 SSE，
        # 请求体和响应体都对不上，填进去等于把设备指到一条死路上。
        top_tts = config.get('tts') if isinstance(config.get('tts'), dict) else {}
        if top_tts.get('provider') == 'ark' and top_tts.get('api_key'):
            suggested['tts_url'] = ARK_TTS_URL
            suggested['tts_key'] = str(top_tts.get('api_key') or '')
            suggested['tts_voice'] = str(top_tts.get('voice') or '')
            suggested['tts_resource'] = str(top_tts.get('resource_id') or ARK_TTS_RESOURCE)
            notes.append('TTS 已按 Ark 单向流填写，设备端按 PCM 16 kHz 解析。')
        elif tts.get('provider') == 'mimo' and tts.get('base_url'):
            # 故意不预填 tts_url/tts_key/tts_voice：填一条设备发不出去的地址，
            # 比留空更糟——用户会以为保存完就能说话。空着并把原因写在 notes 里，
            # 控制台会把这些提示显示在表单上方。
            notes.append('PC 的 TTS 是 MiMo 的 chat/completions 流式协议，设备端只实现了 '
                         'Ark 单向流，TTS 三项需要手动填写 Ark 的接口。')
        return {'ok': True, 'suggested': suggested, 'notes': notes}
