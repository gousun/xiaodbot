"""Persistent live switches for optional integrations, separate from API settings."""
import json
import os
from pathlib import Path
import tempfile
import threading

DEFAULTS={'codex_wake':True,'computer_music':True,'iot_devices':True}
LABELS={'codex_wake':'Codex 唤醒','computer_music':'电脑音乐控制','iot_devices':'物联网接入'}


def default_path():
    return Path(os.environ['LOCALAPPDATA'])/'spheribot/integrations/features.json'


class IntegrationFeatures:
    def __init__(self,path=None):
        self.path=Path(path) if path is not None else default_path()
        self.lock=threading.RLock();self.values=dict(DEFAULTS);self.load_error=None
        if self.path.exists():
            try:
                saved=json.loads(self.path.read_text(encoding='utf-8'))
                if not isinstance(saved,dict) or set(saved)-set(DEFAULTS) or any(type(v)is not bool for v in saved.values()):
                    raise ValueError('invalid_flags')
                self.values.update(saved)
            except (OSError,ValueError,UnicodeError):
                self.values={k:False for k in DEFAULTS};self.load_error='stored_features_invalid'

    def enabled(self,name):
        with self.lock:return self.values.get(name,False) is True

    def status(self):
        with self.lock:return {'ok':True,'features':dict(self.values),'load_error':self.load_error}

    def update(self,payload):
        if not isinstance(payload,dict) or set(payload)!={'features'}:
            return {'ok':False,'error':'invalid_fields'}
        changes=payload['features']
        if not isinstance(changes,dict) or not changes or set(changes)-set(DEFAULTS) or any(type(v)is not bool for v in changes.values()):
            return {'ok':False,'error':'invalid_features'}
        with self.lock:
            proposed={**self.values,**changes};temporary=None
            try:
                self.path.parent.mkdir(parents=True,exist_ok=True)
                with tempfile.NamedTemporaryFile('w',encoding='utf-8',dir=self.path.parent,delete=False) as stream:
                    temporary=stream.name;json.dump(proposed,stream,ensure_ascii=False,indent=2);stream.flush();os.fsync(stream.fileno())
                os.replace(temporary,self.path)
            except OSError:
                if temporary:
                    try:Path(temporary).unlink(missing_ok=True)
                    except OSError:pass
                return {'ok':False,'error':'feature_save_failed'}
            self.values=proposed;self.load_error=None
            return self.status()

    def context_text(self):
        with self.lock:
            return ('[接入功能状态]\n'+'；'.join(LABELS[k]+('已开启' if v else '已关闭') for k,v in self.values.items())+
                '。用户请求已关闭功能时，说明可在小D控制台的“功能”页开启，不声称操作成功。')
