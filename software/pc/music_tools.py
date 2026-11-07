"""Control the current Windows media session, without toggling pause/play."""
from pathlib import Path
import json
import os
import subprocess


class MusicTools:
    def __init__(self, runner=None, *, features=None):
        self.runner = runner or subprocess.run
        self.features = features

    def is_enabled(self):
        return self.features is None or self.features.enabled('computer_music')

    def control(self, action):
        if not self.is_enabled():
            return {'ok':False,'error':'feature_disabled','action':action,
                    'recovery':'请在小D控制台的“功能”页开启电脑音乐控制。'}
        if action not in ('next', 'previous', 'pause', 'status'):
            return {'ok': False, 'error': 'invalid_music_action'}
        if os.name != 'nt':
            return {'ok': False, 'error': 'windows_required'}
        shell = Path(os.environ.get('SystemRoot', r'C:\Windows')) / 'System32/WindowsPowerShell/v1.0/powershell.exe'
        try:
            result = self.runner([str(shell), '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass',
                '-File', str(Path(__file__).with_name('windows_music.ps1')), '-Action', action],
                capture_output=True, timeout=12, creationflags=0x08000000)
            data = json.loads(result.stdout.decode('utf-8-sig').strip())
            if not isinstance(data, dict) or type(data.get('ok')) is not bool:
                raise ValueError('invalid_result')
            return {**data, 'action': action,
                    'recovery': None if data['ok'] else '请打开支持Windows媒体控制的播放器并播放一首歌，然后重试；不能把无会话或未确认当成成功。'}
        except (OSError, ValueError, subprocess.TimeoutExpired):
            return {'ok': False, 'error': 'music_control_unavailable', 'action': action,
                    'recovery': '媒体控制未确认，请检查本机播放器后重试。'}
