"""HTTP API for the final host: enrollment + agent state on top of the trial API.

The production UI handler keeps its explicit allowlist (``TrialApiRouter``);
this router adds exactly four routes and delegates everything else, so the
existing pages/endpoints keep working unchanged:

* ``GET  /api/agent/status``       session/turn/frame/enrollment/wiring state
* ``POST /api/face/enroll``        start the manual guided enrollment
* ``POST /api/face/enroll/name``   submit the name for the running enrollment
* ``POST /api/face/enroll/cancel`` cancel the running enrollment

Bodies are strict JSON objects with unique keys and a size limit; nothing here
returns embeddings, photos, raw memory text or credentials.
"""
from __future__ import annotations

import json
import time
from typing import Any, Mapping

__all__ = ["FinalApiRouter", "MAX_BODY_BYTES"]


def _now_stamp() -> str:
    """本地时间戳，只用于给“配置已同步”留个可读的时间点。"""
    return time.strftime('%Y-%m-%dT%H:%M:%S')

MAX_BODY_BYTES = 4096
EXTRA_ROUTES = {
    ("GET", "/api/agent/identity"),
    ("GET", "/api/memory/attribution"),
    ("POST", "/api/memory/attribution"),
    ("GET", "/api/agent/status"),
    ("POST", "/api/face/enroll"),
    ("POST", "/api/face/enroll/owner"),
    ("GET", "/api/face/persons"),
    ("POST", "/api/face/person/update"),
    ("POST", "/api/face/enroll/name"),
    ("POST", "/api/face/enroll/cancel"),
    ("GET", "/api/face/presence"),
}


def _unique_object(pairs: Any) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate_key")
        result[key] = value
    return result


class FinalApiRouter:
    """Allowlist router: four new routes, everything else delegated."""

    def __init__(self, wiring: Any = None, base: Any = None) -> None:
        self._wiring = wiring
        self._base = base

    # --------------------------------------------------------------- router

    def handle(self, method: str, path: str, query: Mapping[str, str] | None,
               body: bytes | None, ctx: Mapping[str, Any]) -> tuple[int, dict]:
        wiring = self._resolve_wiring(ctx)
        if path=='/api/integrations':
            features=ctx.get('integration_features')
            if features is None:return 503,{'ok':False,'error':'integrations_unavailable'}
            if method=='GET':return 200,features.status()
            if method!='POST':return 405,{'ok':False,'error':'method_not_allowed'}
            payload,error=self._parse(body)
            if error:return 400,{'ok':False,'error':error}
            result=features.update(payload)
            if result.get('ok'):
                for key,controller in (('codex_wake',ctx.get('codex_notifications')),('iot_devices',ctx.get('iot_devices'))):
                    if not result['features'][key] and controller is not None:
                        controller.discard_pending()
                return 200,result
            return (500 if result.get('error')=='feature_save_failed' else 400),result
        if path in ('/api/iot/status','/api/iot/register','/api/iot/remove'):
            iot=ctx.get('iot_devices')
            if iot is None:return 503,{'ok':False,'error':'iot_unavailable'}
            if path=='/api/iot/status':
                return (200,iot.status()) if method=='GET' else (405,{'ok':False,'error':'method_not_allowed'})
            if method!='POST':return 405,{'ok':False,'error':'method_not_allowed'}
            payload,error=self._parse(body)
            if error:return 400,{'ok':False,'error':error}
            result=iot.register(payload) if path.endswith('register') else iot.remove(payload)
            return (200 if result.get('ok') else 400),result
        if path=='/api/device/run-mode':
            # 模式归设备所有：这里只转发意图并回报设备状态帧里的确认值。
            # 不缓存“上次设置成功的模式”，避免断连时给出与设备不一致的答案。
            link=ctx.get('device_link')
            if link is None:return 503,{'ok':False,'error':'device_link_unavailable'}
            if method=='GET':
                status=link.status()
                device=status.get('device') or {}
                cloud=ctx.get('cloud_endpoint')
                info=cloud.status() if cloud is not None else {}
                return 200,{'ok':True,'run_mode':device.get('run_mode'),
                            'cloud_ready':device.get('cloud_ready'),
                            'cloud_fingerprint':device.get('cloud_fingerprint'),
                            'console_fingerprint':info.get('fingerprint'),
                            'cloud_pending':info.get('pending_sync'),
                            'connected':bool(device.get('connected'))}
            if method!='POST':return 405,{'ok':False,'error':'method_not_allowed'}
            payload,error=self._parse(body)
            if error:return 400,{'ok':False,'error':error}
            if set(payload)!={'mode'}:return 400,{'ok':False,'error':'invalid_fields'}
            mode=payload.get('mode')
            if mode not in ('pc','standalone'):return 400,{'ok':False,'error':'invalid_mode'}
            # 进独立模式前先比一次凭据：设备只上报指纹，密钥原文不出设备。
            # 不一致就把配置随切换命令一起带下去，由固件先落盘再切模式。
            cloud=ctx.get('cloud_endpoint')
            cloud_config=None;cloud_fp=None
            if mode=='standalone' and cloud is not None:
                info=cloud.status()
                device_now=link.status().get('device') or {}
                # 连接中的设备若两个云端字段都没有，说明固件还不认识这套配置；
                # 此时切过去只会有动作、没有对话，直接说明需要升级。
                if (device_now.get('connected') and device_now.get('cloud_ready') is None
                        and device_now.get('cloud_fingerprint') is None):
                    return 409,{'ok':False,'error':'firmware_too_old'}
                if info.get('ready'):
                    cloud_config=cloud.payload_for_device()
                    cloud_fp=info.get('fingerprint')
                elif device_now.get('connected') and not device_now.get('cloud_ready'):
                    # 本地没配好、设备上也没有：切过去只会“能唤醒、没反应”，
                    # 直接说清缺哪几项比让用户自己猜要好。
                    return 409,{'ok':False,'error':'cloud_not_configured',
                                'missing':info.get('missing') or []}
            try:
                status=link.set_run_mode(mode,cloud_config=cloud_config,cloud_fingerprint=cloud_fp)
            except ValueError:
                return 400,{'ok':False,'error':'invalid_mode'}
            except RuntimeError as exc:
                return 409,{'ok':False,'error':str(exc)}
            # 人设跟着模式一起下去：独立模式没有 PC 供 prompt，人设必须落在板上。
            # 推送失败不回滚模式——能对话但语气不对，比切不回去要好。
            persona_state={'pushed':False,'bytes':0,'truncated':False,'error':None}
            if mode=='standalone':
                # 真实服务注入的键叫 persona_service；早期版本和测试用的是 persona。
                # 取错键不会报错，只会永远 pushed=False，所以两个都认。
                provider=ctx.get('persona_service') or ctx.get('persona')
                text=None
                if provider is not None:
                    try:
                        text=provider.snapshot().text
                    except Exception:
                        text=None
                if text:
                    try:
                        pushed=link.push_persona(text)
                        persona_state={'pushed':True,
                                       'bytes':int(pushed.get('persona_bytes') or 0),
                                       'truncated':bool(pushed.get('persona_truncated')),
                                       'error':None}
                    except (ValueError,RuntimeError) as exc:
                        persona_state['error']=str(exc)
            device=status.get('device') or {}
            return 200,{'ok':True,'requested':mode,'run_mode':device.get('run_mode'),
                        'cloud_ready':device.get('cloud_ready'),
                        'cloud_synced':bool(status.get('cloud_synced')),
                        'cloud_unsupported':bool(status.get('cloud_unsupported')),
                        'persona':persona_state,
                        'connected':bool(device.get('connected'))}
        if path=='/api/device/cloud-endpoint/suggest' and method=='GET':
            cloud=ctx.get('cloud_endpoint')
            if cloud is None:return 503,{'ok':False,'error':'cloud_endpoint_unavailable'}
            result=cloud.import_from_config()
            return (200 if result.get('ok') else 409),result
        if path=='/api/device/cloud-endpoint' and method in ('GET','POST'):
            cloud=ctx.get('cloud_endpoint')
            if cloud is None:return 503,{'ok':False,'error':'cloud_endpoint_unavailable'}
            link=ctx.get('device_link')
            device=(link.status().get('device') or {}) if link is not None else {}
            if method=='GET':
                # 设备自己上报指纹，两边一致就说明这次保存已真正生效；
                # 此时才清掉待同步标记，而不是“命令发出去了就算成功”。
                if (device.get('cloud_fingerprint') and
                        device.get('cloud_fingerprint')==cloud.fingerprint()):
                    cloud.mark_synced(_now_stamp())
                return 200,{'ok':True,**cloud.status(),
                            'device_ready':bool(device.get('cloud_ready')),
                            'device_fingerprint':device.get('cloud_fingerprint'),
                            'connected':bool(device.get('connected'))}
            payload,error=self._parse(body)
            if error:return 400,{'ok':False,'error':error}
            if 'values' not in payload or set(payload)-{'values','apply'}:
                return 400,{'ok':False,'error':'invalid_fields'}
            result=cloud.save(payload['values'])
            if not result.get('ok'):return 400,result
            applied=False
            if payload.get('apply') is True:
                if link is None:return 503,{**result,'ok':False,'error':'device_link_unavailable'}
                try:
                    link.push_cloud_config(cloud.payload_for_device())
                except (RuntimeError,ValueError) as exc:
                    return 409,{**result,'ok':False,'error':str(exc)}
                applied=True
            return 200,{**result,'applied':applied,'connected':bool(device.get('connected'))}
        if method=='GET' and path=='/api/device/ota/status':
            ota=ctx.get('device_ota')
            if ota is not None:return 200,ota.status()
        if method=='POST' and path=='/api/device/ota/check':
            payload,error=self._parse(body)
            if error or payload:return 400,{'ok':False,'error':error or 'invalid_fields'}
            ota=ctx.get('device_ota')
            return ota.check() if ota else (503,{'ok':False,'error':'ota_unavailable'})
        if path=='/api/settings' and method in ('GET','POST'):
            settings=getattr(ctx.get('pipeline'),'_runtime_settings',None)
            if settings is None:return 503,{'ok':False,'error':'settings_unavailable'}
            if method=='GET':return 200,settings.status()
            payload,error=self._parse(body)
            if error:return 400,{'ok':False,'error':error}
            result=settings.save(payload)
            if result.get('ok') and isinstance(ctx,dict):
                ctx['restart_required']=result['restart_required']
                ctx['saved_config']={'llm':{'model':result['settings']['llm']['model']}}
            return (200 if result.get('ok') else 400),result
        if path in ('/api/assistant-model','/api/assistant-model/test') and method in ('GET','POST'):
            endpoint=getattr(ctx.get('pipeline'),'_assistant_endpoint',None)
            if endpoint is None:return 503,{'ok':False,'error':'assistant_unavailable'}
            if method=='GET' and path=='/api/assistant-model':return 200,{'ok':True,**endpoint.status()}
            if method!='POST':return 405,{'ok':False,'error':'method_not_allowed'}
            payload,error=self._parse(body)
            if error:return 400,{'ok':False,'error':error}
            result=endpoint.test(payload) if path.endswith('/test') else endpoint.apply(payload)
            return (200 if result.get('ok') else 409),result
        if path=='/api/service/shutdown' and method=='POST':
            payload,error=self._parse(body)
            if error or set(payload)!={'confirm'} or payload.get('confirm') is not True:return 400,{'ok':False,'error':error or 'shutdown_confirmation_required'}
            callback=ctx.get('request_shutdown')
            if not callable(callback):return 503,{'ok':False,'error':'service_shutdown_unavailable'}
            result=callback()
            return (202 if result.get('ok') else 503),result
        if path=='/api/memory/candidates' and method=='GET':
            worker=getattr(ctx.get('pipeline'),'_memory_candidates',None)
            return 200,{'ok':True,**(worker.status() if worker else {'items':[],'automatic_save':False})}
        if (method, path) == ('GET', '/api/codex-notifications/status'):
            worker = getattr(ctx.get('pipeline'), '_codex_notifications', None)
            return 200, {'ok':True, **(worker.status() if worker else {'state':'unavailable'})}
        if (method, path) == ('GET', '/api/continuous-action/status'):
            controller = getattr(ctx.get('pipeline'), '_continuous_actions', None)
            return 200, {'ok':True, **(controller.status() if controller else {'active':False,'state':'unavailable'})}
        if (method, path) == ('POST', '/api/continuous-action/stop'):
            _, error = self._parse(body)
            if error:
                return 400, {'ok':False,'error':error}
            controller = getattr(ctx.get('pipeline'), '_continuous_actions', None)
            return 200, controller.cancel('console_stop') if controller else {'ok':True,'cancelled':False}
        if method == 'POST' and path in ('/api/device/manual','/api/device/control'):
            # Console-owned manual control retains the existing lease, sequence,
            # neutral/arm and device-readiness checks in ApiRouter/DeviceLink.
            # These capabilities are not exposed as foreground LLM tools.
            _,error=self._parse(body)
            if error:return 400,{'ok':False,'error':error}
            from ui_server import ApiRouter
            return ApiRouter().handle(method,path,query,body,ctx)
        if (method, path) == ("GET", "/api/agent/identity"):
            # Served even before the wiring exists so a launcher can verify the
            # service identity without adopting an unknown occupant.
            identity = {}
            if isinstance(ctx, Mapping):
                identity = dict(ctx.get("service_identity") or {})
            if not identity:
                identity = {"service": "xiaod-pc-agent",
                            "protocol": "xiaod.final.service/2"}
            return 200, {"ok": True, **identity}
        if (method, path) in EXTRA_ROUTES:
            if wiring is None:
                return 503, {"ok": False, "error": "agent_unavailable"}
            if method == "GET" and path == "/api/agent/status":
                return 200, {"ok": True, **wiring.status()}
            if method == "GET" and path == "/api/memory/attribution":
                return 200, {"ok": True, **wiring.attribution_status()}
            if method == "GET" and path == "/api/face/presence":
                runtime = getattr(wiring, "_runtime", None)
                region = runtime.presence_region() if runtime is not None else {}
                provider=getattr(wiring,'_presence_for_prompt',None)
                if callable(provider):region=provider()
                reader=getattr(runtime,'face_console_state',None)
                recognition=reader() if callable(reader) else {}
                return 200, {"ok": True, "presence": region, "recognition":recognition}
            if method == "GET" and path == "/api/face/persons":
                result = wiring.face_persons()
                return (200 if result.get("ok") else 503), result
            payload, error = self._parse(body)
            if error is not None:
                return 400, {"ok": False, "error": error}
            if path == "/api/memory/attribution" and method == "POST":
                action = payload.get("action", "status")
                if action == "start":
                    result = wiring.request_attribution("ui")
                    return (200 if result.get("started") else 409,
                            {"ok": bool(result.get("started")), **result})
                if action == "confirm":
                    result = wiring.confirm_attribution(payload.get("name", ""))
                    return (200 if result.get("started") else 409,
                            {"ok": bool(result.get("started")), **result})
                if action == "cancel":
                    reason = payload.get("reason", "user_cancel")
                    if not isinstance(reason, str) or not reason:
                        reason = "user_cancel"
                    result = wiring.cancel_attribution(reason[:40])
                    return 200, {"ok": True, **result}
                return 400, {"ok": False, "error": "invalid_action"}
            if path == "/api/face/person/update":
                if set(payload) != {"person_id","name","relationship","expected_updated_at"}:
                    return 400, {"ok": False,"error": "invalid_fields"}
                result = wiring.update_face_person(payload)
                return (200 if result.get("ok") else 409), result
            if path in ("/api/face/enroll", "/api/face/enroll/owner"):
                if set(payload) != {"source","name","relationship"} or payload.get("source") != "ui":
                    return 400, {"ok": False, "error": "console_details_required"}
                result = wiring.request_enrollment("ui",name=payload.get("name"),
                    relationship=payload.get("relationship"),
                    role="owner" if path.endswith("/owner") else "member")
                return (200 if result.get("started") else 409), {"ok": bool(result.get("started")),
                                                                **result}
            if path == "/api/face/enroll/name":
                return 409, {"ok": False, "error": "use_console_start_with_details"}
            if path == "/api/face/enroll/cancel":
                reason = payload.get("reason", "user_cancel")
                if not isinstance(reason, str) or not reason:
                    reason = "user_cancel"
                result = wiring.cancel_enrollment(reason[:40])
                return 200, {"ok": bool(result.get("cancelled")), **result}
        if method == "GET" and path == "/api/state":
            status, payload = self._delegate(method, path, query, body, ctx)
            identity = ctx.get("service_identity") if isinstance(ctx, Mapping) else None
            if (status != 200 or not isinstance(payload, dict) or
                    not isinstance(identity, Mapping) or not identity):
                return status, payload
            features = identity.get("features")
            if not isinstance(features, Mapping):
                return status, payload
            # Only the full service supplies a verified identity. Legacy trial
            # contexts have no identity and retain TrialApiRouter's exact state.
            if (identity.get("service") != "xiaod-pc-agent" or
                    identity.get("protocol") != "xiaod.final.service/2"):
                return status, payload
            state = dict(payload)
            memory_enabled = bool(features.get("memory"))
            face_enabled = bool(features.get("face"))
            face_state = features.get("face_state")
            face_failed = isinstance(face_state, str) and (
                face_state in {"start_failed", "start_timeout", "worker_exited",
                               "shutdown_timeout"} or
                face_state.startswith("start_failed:")
            )
            if not face_enabled:
                safe_face_status = "disabled"
            elif face_state in ("ok", "already_running"):
                safe_face_status = "ready"
            elif face_failed:
                safe_face_status = "unavailable"
            else:
                safe_face_status = "configured"
            state.update({
                "mode": "agent_continuous",
                "memory": {"enabled": memory_enabled,
                           "namespace": ("fresh" if memory_enabled and
                                         features.get("memory_namespace") == "fresh"
                                         else None)},
                "face": {"enabled": face_enabled,
                         "status": safe_face_status},
                "maintenance": {"enabled": bool(features.get("maintenance"))},
            })
            return status, state
        return self._delegate(method, path, query, body, ctx)

    # -------------------------------------------------------------- helpers

    def _resolve_wiring(self, ctx: Mapping[str, Any]) -> Any:
        if isinstance(ctx, Mapping):
            wiring = ctx.get("agent_wiring")
            if wiring is not None:
                return wiring
        return self._wiring

    def _delegate(self, method: str, path: str, query: Mapping[str, str] | None,
                  body: bytes | None, ctx: Mapping[str, Any]) -> tuple[int, dict]:
        base = self._base
        if base is None:
            try:
                from trial_pipeline import TrialApiRouter
                base = TrialApiRouter()
            except Exception:
                return 503, {"ok": False, "error": "router_unavailable"}
        handler = getattr(base, "handle", None)
        if not callable(handler):
            return 503, {"ok": False, "error": "router_unavailable"}
        return handler(method, path, query, body, ctx)

    @staticmethod
    def _parse(body: bytes | None) -> tuple[dict[str, Any], str | None]:
        if body is None:
            return {}, None
        if not isinstance(body, bytes):
            return {}, "invalid_request"
        if len(body) > MAX_BODY_BYTES:
            return {}, "request_too_large"
        if not body.strip():
            return {}, None
        try:
            payload = json.loads(body.decode("utf-8"), object_pairs_hook=_unique_object)
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
            return {}, "invalid_json"
        if not isinstance(payload, dict):
            return {}, "invalid_json"
        return payload, None
