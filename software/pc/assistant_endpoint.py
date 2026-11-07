"""One OpenAI-compatible transport for auxiliary planning and memory proposals."""
import ipaddress
import json
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import Request,ProxyHandler,HTTPRedirectHandler,build_opener
from local_assistant_extensions import LocalAssistant

class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):raise ValueError('model_redirect_rejected')

class AssistantClient(LocalAssistant):
    def __init__(self,profile,*,opener=None):
        super().__init__()
        self.base_url=profile['base_url'];self.model=profile['model'];self.profile=dict(profile)
        self.transport=opener or build_opener(NoRedirect(),*( [ProxyHandler({})] if profile['provider']=='local' else [])).open
        self.opener=self._open

    def plan_context(self,payload,*,cancel=None):
        # Context resolution is the same coordinated model decision, including
        # pose/history and host validation, rather than a second legacy planner
        # with a localhost-only deadline.
        result=self.infer('emotion',payload,cancel=cancel)
        return {'action':result['action']}

    def _open(self,request,*,timeout=15):
        body=json.loads(request.data)
        if self.profile['provider']=='cloud':
            # Widely supported by OpenAI-compatible cloud endpoints. The host
            # still validates expression, action bounds and memory evidence.
            schema=(body.get('response_format') or {}).get('json_schema',{}).get('schema',{})
            body['messages'][0]['content']+='\n只输出JSON对象，严格满足JSON Schema：'+json.dumps(schema,ensure_ascii=False)
            body['response_format']={'type':'json_object'}
            body['max_tokens']=max(body.get('max_tokens',512),768)
        headers={'Content-Type':'application/json'}
        if self.profile.get('api_key'):headers['Authorization']='Bearer '+self.profile['api_key']
        outgoing=Request(self.base_url+'/chat/completions',data=json.dumps(body,ensure_ascii=False).encode(),headers=headers,method='POST')
        return self.transport(outgoing,timeout=min(timeout,20))

class AssistantEndpoint:
    def __init__(self,pipeline,path,*,runtime=None,voice=None):
        self.pipeline,self.path,self.runtime,self.voice=pipeline,Path(path),runtime,voice
        self.lock=threading.RLock();self.update_lock=threading.Lock();self.revision=0
        self.profile={'provider':'local','base_url':pipeline.action_base_url,'model':pipeline.action_model_name,'api_key':''}
        if self.path.exists():
            try:self.profile=self._validate(json.loads(self.path.read_text(encoding='utf-8')),saved=True)
            except Exception:raise ValueError('assistant_config_invalid') from None
        self.pipeline.action_model_name=self.profile['model']

    def _validate(self,data,*,saved=False):
        if not isinstance(data,dict) or set(data)-{'provider','base_url','model','api_key','use_primary_cloud'}:raise ValueError('invalid_assistant_fields')
        if data.get('use_primary_cloud') is True:
            primary=self.pipeline.config.get('llm') or {}
            data={'provider':'cloud','base_url':primary.get('base_url') or 'https://api.deepseek.com',
                  'model':primary.get('model'),'api_key':primary.get('api_key')}
        provider=data.get('provider');url=data.get('base_url');model=data.get('model')
        if provider not in ('local','cloud') or not isinstance(url,str) or not isinstance(model,str):raise ValueError('invalid_assistant_profile')
        url=url.strip().rstrip('/');model=model.strip()
        if not model or len(model)>160 or any(ord(c)<32 for c in model):raise ValueError('invalid_model_name')
        parsed=urlsplit(url)
        if (not parsed.hostname or parsed.scheme not in ('http','https') or parsed.username or parsed.password or
            parsed.query or parsed.fragment or len(url)>500 or any(ord(c)<33 for c in url)):raise ValueError('invalid_model_url')
        try:parsed.port
        except ValueError:raise ValueError('invalid_model_url') from None
        if provider=='cloud' and parsed.scheme!='https':raise ValueError('cloud_https_required')
        if provider=='local':
            try:
                address=ipaddress.ip_address(parsed.hostname)
                allowed=address.is_loopback or any(address in ipaddress.ip_network(n) for n in ('10.0.0.0/8','172.16.0.0/12','192.168.0.0/16','fc00::/7'))
            except ValueError:allowed=parsed.hostname=='localhost'
            if not allowed:raise ValueError('local_address_required')
        key=data.get('api_key','')
        if not isinstance(key,str) or len(key)>2048 or any(ord(c)<32 for c in key):raise ValueError('invalid_api_key')
        key=key.strip()
        if not key and not saved and provider==self.profile['provider'] and url==self.profile['base_url']:
            key=self.profile.get('api_key','')
        if provider=='cloud' and not key:raise ValueError('cloud_api_key_required')
        return {'provider':provider,'base_url':url,'model':model,'api_key':key}

    def client(self):
        with self.lock:return AssistantClient(self.profile)

    def generation(self):
        with self.lock:return self.revision

    def status(self):
        with self.lock:
            primary=self.pipeline.config.get('llm') or {}
            primary_url=urlsplit(primary.get('base_url') or 'https://api.deepseek.com')
            public_primary=primary_url._replace(netloc=(primary_url.hostname or '')+(':'+str(primary_url.port) if primary_url.port else ''),query='',fragment='').geturl()
            return {**{k:v for k,v in self.profile.items() if k!='api_key'},'api_key_set':bool(self.profile.get('api_key')),
                    'revision':self.revision,'primary_cloud_available':bool(primary.get('api_key')),
                    'primary_cloud':{'base_url':public_primary,'model':primary.get('model') or ''}}

    def test(self,data):
        try:
            with self.lock:profile=self._validate(data)
            started=time.perf_counter()
            AssistantClient(profile).infer('memory',{'current_user':'我喜欢喝绿茶。','known_facts':[]})
            return {'ok':True,'model':profile['model'],'provider':profile['provider'],'elapsed_ms':round((time.perf_counter()-started)*1000)}
        except ValueError as exc:
            code=str(exc)
            return {'ok':False,'error':code if code in SAFE_ERRORS else 'assistant_response_invalid'}
        except Exception:return {'ok':False,'error':'assistant_connection_failed'}

    def apply(self,data):
        if not self.update_lock.acquire(False):return {'ok':False,'error':'assistant_update_busy'}
        try:
            with self.lock:profile=self._validate(data)
            # Test the exact resolved profile before committing or interrupting a session.
            result=self.test(profile)
            if not result['ok']:return result
            if self.runtime:self.runtime.stop()
            controller=getattr(self.pipeline,'_continuous_actions',None)
            if controller:controller.cancel('assistant_changed')
            if self.voice:
                state=self.voice.status()
                if state.get('busy') or state.get('worker_active') or (state.get('session') or {}).get('active'):
                    if not self.voice.stop(timeout=4):return {'ok':False,'error':'voice_stop_unconfirmed'}
            with self.lock:
                self.path.parent.mkdir(parents=True,exist_ok=True)
                temporary=self.path.with_suffix('.tmp')
                temporary.write_text(json.dumps(profile,ensure_ascii=False,indent=2),encoding='utf-8');temporary.replace(self.path)
                self.profile=profile;self.revision+=1;self.pipeline.action_model_name=profile['model']
            return {'ok':True,**self.status()}
        except ValueError as exc:return {'ok':False,'error':str(exc) if str(exc) in SAFE_ERRORS else 'invalid_assistant_profile'}
        except Exception:return {'ok':False,'error':'assistant_update_failed'}
        finally:self.update_lock.release()

SAFE_ERRORS={'invalid_assistant_fields','invalid_assistant_profile','invalid_model_name','invalid_model_url',
             'cloud_https_required','local_address_required','invalid_api_key','cloud_api_key_required'}
