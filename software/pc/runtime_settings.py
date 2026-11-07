"""Curated console settings; write-only credentials and explicit restart state."""
import copy
import hashlib
import ipaddress
import json
import math
import os
from pathlib import Path
import tempfile
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo
from ui_server import _CONFIG_LOCK

DEFAULTS={
 'llm':{'base_url':'https://api.deepseek.com','model':'deepseek-flash','temperature':.2,'thinking':'disabled'},
 'asr':{'provider':'ark','base_url':'','model':''},
 'tts':{'provider':'ark','base_url':'','model':'','voice':'zh_female_vv_uranus_bigtts'},
 'interaction':{'enabled':True,'idle_timeout_seconds':120,'vad_threshold':.5,'vad_silence_ms':800,
                'smart_turn_candidate_ms':500,'long_silence_ms':1800,'min_speech_ms':128,'max_duration_ms':20000},
 'web_search':{'enabled':False,'count':3,'timeout':8},
 'local_context':{'city':'','timezone':'Asia/Shanghai','network_location_enabled':False}}
BOUNDS={'temperature':(0,2,False),'idle_timeout_seconds':(30,1800,True),'vad_threshold':(0,1,False),
 'vad_silence_ms':(100,3000,True),'smart_turn_candidate_ms':(100,3000,True),'long_silence_ms':(500,8000,True),
 'min_speech_ms':(32,3000,True),'max_duration_ms':(1000,20000,True),'count':(1,5,True),'timeout':(.2,15,False)}

def location(group,key):
 if group!='interaction':return group,key
 if key in ('enabled','idle_timeout_seconds'):return 'speech','conversation',('idle_timeout_ms' if key=='idle_timeout_seconds' else key)
 return 'speech','endpointing',key

def value_at(cfg,path,default=None):
 node=cfg
 for key in path:
  if not isinstance(node,dict) or key not in node:return default
  node=node[key]
 return node

def valid_url(value):
 try:
  parsed=urlsplit(value);port=parsed.port
  if parsed.scheme not in ('http','https') or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:raise ValueError()
  if parsed.scheme=='http':
   try:
    address=ipaddress.ip_address(parsed.hostname)
    local=address.is_loopback or any(address in ipaddress.ip_network(n) for n in ('10.0.0.0/8','172.16.0.0/12','192.168.0.0/16','fc00::/7'))
   except ValueError:local=parsed.hostname=='localhost'
   if not local:raise ValueError()
 except Exception:raise ValueError('invalid_url') from None
 return value.rstrip('/')

def public_url(value):
 try:
  p=urlsplit(value);host=p.hostname or ''
  if ':' in host:host='['+host+']'
  return p._replace(netloc=host+(':'+str(p.port) if p.port else ''),query='',fragment='').geturl()
 except Exception:return ''

class RuntimeSettings:
 def __init__(self,path):
  self.path=Path(path)
  with _CONFIG_LOCK:self.boot=self._fingerprint(self._read())

 def _read(self):
  cfg=json.loads(self.path.read_text(encoding='utf-8'))
  if not isinstance(cfg,dict):raise ValueError('invalid_config')
  return cfg

 def _project(self,cfg,secret=False):
  result=copy.deepcopy(DEFAULTS)
  for group,fields in result.items():
   for key,default in list(fields.items()):
    value=value_at(cfg,location(group,key),default*1000 if key=='idle_timeout_seconds' else default)
    fields[key]=value/1000 if key=='idle_timeout_seconds' else value
    if key=='base_url' and not secret:fields[key]=public_url(fields[key])
   if group in ('llm','asr','tts'):
    key=value_at(cfg,(group,'api_key'),'')
    fields['api_key' if secret else 'api_key_set']=key if secret else bool(key)
  return result

 def _fingerprint(self,cfg):
  return hashlib.sha256(json.dumps(self._project(cfg,True),sort_keys=True).encode()).hexdigest()

 def status(self):
  with _CONFIG_LOCK:
   cfg=self._read()
   return {'ok':True,'settings':self._project(cfg),'restart_required':self._fingerprint(cfg)!=self.boot}

 def save(self,payload):
  try:
   if not isinstance(payload,dict) or not payload or set(payload)-set(DEFAULTS):raise ValueError('invalid_settings')
   with _CONFIG_LOCK:
    cfg=self._read();updated=copy.deepcopy(cfg);changes=[]
    for group,fields in payload.items():
     allowed=set(DEFAULTS[group])|({'api_key'} if group in ('llm','asr','tts') else set())
     if not isinstance(fields,dict) or not fields or set(fields)-allowed:raise ValueError('invalid_fields')
     proposed={**self._project(cfg,True)[group],**fields}
     old=self._project(cfg,True)[group]
     destination_changed=any(proposed.get(k)!=old.get(k) for k in ('base_url','provider'))
     if group in ('llm','asr','tts') and destination_changed and not (isinstance(fields.get('api_key'),str) and fields['api_key'].strip()):
      raise ValueError('new_destination_key_required')
     if group in ('asr','tts') and proposed['provider']=='ark' and set(fields)&{'base_url','model'}:
      raise ValueError('ark_uses_builtin_endpoint')
     for key,value in fields.items():
      if key=='api_key' and value=='':continue
      if key in ('enabled','network_location_enabled'):
       if type(value) is not bool:raise ValueError('invalid_boolean')
      elif key in BOUNDS:
       lo,hi,integer=BOUNDS[key]
       if type(value) not in (int,float) or not math.isfinite(value) or not lo<=value<=hi or integer and type(value) is not int:raise ValueError('invalid_number')
      else:
       if not isinstance(value,str) or len(value)> (2048 if key=='api_key' else 500) or any(ord(c)<32 for c in value):raise ValueError('invalid_text')
       value=value.strip()
       if key=='api_key' and not value:continue
       if key=='provider' and value not in ('ark','mimo'):raise ValueError('invalid_provider')
       if key=='thinking' and value not in ('enabled','disabled'):raise ValueError('invalid_thinking')
       if key in ('model','voice') and not value:raise ValueError('required_field')
       if key=='base_url':value=valid_url(value)
       if key=='timezone':
        try:ZoneInfo(value)
        except Exception:raise ValueError('invalid_timezone') from None
      path=location(group,key)
      if key=='idle_timeout_seconds':value=int(value*1000)
      node=updated
      for part in path[:-1]:
       if not isinstance(node.get(part),dict):node[part]={}
       node=node[part]
      if node.get(path[-1])!=value:node[path[-1]]=value;changes.append(group+'.'+key)
    if changes:
     fd,name=tempfile.mkstemp(prefix='.settings-',suffix='.tmp',dir=str(self.path.parent))
     try:
      with os.fdopen(fd,'w',encoding='utf-8') as stream:
       json.dump(updated,stream,ensure_ascii=False,indent=2);stream.flush();os.fsync(stream.fileno())
      os.replace(name,self.path)
     finally:
      if os.path.exists(name):os.unlink(name)
    return {'ok':True,'changed':changes,'restart_required':self._fingerprint(updated)!=self.boot,'settings':self._project(updated)}
  except ValueError as error:
   code=str(error)
   return {'ok':False,'error':code if code in {'invalid_settings','invalid_fields','new_destination_key_required','ark_uses_builtin_endpoint','invalid_boolean','invalid_number','invalid_text','invalid_provider','invalid_thinking','required_field','invalid_url','invalid_timezone'} else 'settings_invalid'}
  except Exception:return {'ok':False,'error':'settings_save_failed'}
