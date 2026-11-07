"""Agent-facing volume controls sharing the console's ACK/persistence path."""
from pathlib import Path


class VolumeTools:
    def __init__(self, voice, config_path):
        self.voice = voice
        self.config_path = str(Path(config_path).resolve())

    def read(self):
        state = self.voice.status().get('voice') or {}
        online = self.voice.link.status().get('device', {}).get('connected') is True
        percent = state.get('volume_percent')
        confirmed = online and state.get('volume_synced') is True and type(percent) is int and 0 <= percent <= 100
        return {'ok': confirmed, 'percent': percent if confirmed else None,
                'target_percent': state.get('volume_target_percent'),
                'error': None if confirmed else 'volume_not_confirmed',
                'recovery': None if confirmed else '等待设备联网并确认音量后再做相对调节；不要用未知音量猜算。'}

    def set(self, percent):
        if type(percent) is not int or not 0 <= percent <= 100:
            return {'ok': False, 'error': 'volume_out_of_range',
                    'recovery': 'percent必须是0到100的整数，0表示静音。'}
        from ui_server import ApiRouter
        code, result = ApiRouter()._api_device_voice_volume(
            {'device_voice': self.voice, 'config_path': self.config_path}, {}, {'volume': percent})
        if code == 200 and result.get('ok') is True and result.get('volume') == percent:
            return {'ok': True, 'volume_applied': True, 'percent': percent,
                    'persisted': result.get('saved') is True}
        applied = code == 500 and str(result.get('error') or '').startswith('volume applied, but configuration save failed:')
        return {'ok': False, 'volume_applied': applied,
                'percent': percent if applied else None, 'persisted': False,
                'error': 'volume_save_failed' if applied else 'volume_change_failed',
                'recovery': '设备已调整，但保存失败。' if applied else '设备未确认音量变化；检查连接后再试，不能宣称调整成功。'}
