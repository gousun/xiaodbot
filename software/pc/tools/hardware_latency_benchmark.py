import json,time,threading,urllib.request,urllib.error,serial,datetime as dt
from pathlib import Path
BASE='http://127.0.0.1:8080';OUT=Path(r'E:\PROJECTS\spheribot\reports\r89_long_benchmark\hardware_final');OUT.mkdir(parents=True,exist_ok=True);rows=[]
if (OUT/'hardware-rounds.json').exists():raise RuntimeError('Preserve prior hardware evidence; choose a new output directory')
VALUES=[24.1,24.6,25.2,25.8,26.3]
(OUT/'hardware-manifest.json').write_text(json.dumps({'pairs':5,'values':VALUES,'order':'speech_only then ble_cloud on odd pairs; reversed on even pairs','speaker_baseline':'current /api/device/voice/speak, equivalent speech-only replay; not an old-firmware measurement','cloud_path':'COM11 BLE -> authenticated relay -> event context -> ordinary cloud -> TTS','timing_boundary':'first_pcm_observed_ms is first PC-observed sent PCM, not acoustic first sound','confounders':['Different ingress: HTTP vs BLE','Cloud reply length is unconstrained natural response','No ASR or active image processing in this comparison'],'speaker_volume':'preserved current setting'},ensure_ascii=False,indent=2),encoding='utf8')
def api(path,body=None):
 req=urllib.request.Request(BASE+path,data=None if body is None else json.dumps(body).encode(),headers={'Content-Type':'application/json'})
 return json.load(urllib.request.urlopen(req,timeout=8))
def stop_confirmed():
 for attempt in range(1,4):
  start=time.perf_counter()
  try:
   result=api('/api/device/voice/stop',{})
   code=200
  except urllib.error.HTTPError as e:
   code=e.code
   if code!=409:raise
  with (OUT/'cleanup-attempts.jsonl').open('a',encoding='utf8') as f:
   f.write(json.dumps({'attempt':attempt,'http_status':code,'ms':round((time.perf_counter()-start)*1000,3)})+'\n')
  if code==200:return
  time.sleep(.5)
 raise RuntimeError('Device stop remains unconfirmed after three attempts')
def sender(value,result):
 s=serial.Serial();s.port='COM11';s.baudrate=115200;s.timeout=.2;s.write_timeout=3;s.dtr=True;s.rts=False
 start=time.perf_counter()
 try:
  s.open();s.write(f'IOT send float temperature {value}\n'.encode());end=time.monotonic()+65
  while time.monotonic()<end:
   line=s.readline().decode('utf8','replace').strip()
   if 'IOT_SEND result=' in line:result['sender_result']=line.split('result=',1)[1][:64];break
  else:result['sender_result']='timeout'
 except Exception as e:result['sender_error']=type(e).__name__
 finally:s.close();result['ble_ack_ms']=round((time.perf_counter()-start)*1000,3)
for pair,value in enumerate(VALUES,1):
 for arm in (('speech_only','ble_cloud') if pair%2 else ('ble_cloud','speech_only')):
  stop_confirmed();time.sleep(.5)
  previous_job=api('/api/device/voice/status')['voice'].get('job_id')
  before={e['n'] for e in api('/api/iot/status')['events']};start=time.perf_counter();row={'pair':pair,'arm':arm,'value':value};first_pcm=None;timeline=[];job=None;thread=None;event=None;metrics={};reply=''
  if arm=='speech_only':
   reply=f'测试提醒：开发桌测试ESP32-S3上报温度{value}度。'
   job=api('/api/device/voice/speak',{'text':reply})['job_id']
  else:
   thread=threading.Thread(target=sender,args=(value,row));thread.start()
  end=time.monotonic()+100;terminal='timeout';last_phase=None
  while time.monotonic()<end:
   elapsed=round((time.perf_counter()-start)*1000,3);v=api('/api/device/voice/status')['voice'];m=v.get('metrics',{})
   if v.get('phase')!=last_phase:timeline.append({'ms':elapsed,'phase':v.get('phase')});last_phase=v.get('phase')
   if arm=='ble_cloud':
    d=api('/api/iot/status');event=next((e for e in d['events'] if e['n'] not in before and e['key']=='temperature' and abs(e['value']-value)<.001),None)
   current_job=(v.get('job_id')==job if arm=='speech_only' else event is not None and v.get('job_id')!=previous_job)
   if current_job and v.get('phase') in ('playing','synthesizing') and m.get('sent_audio_bytes',0)>0:
    metrics=dict(m)
    if first_pcm is None:first_pcm=elapsed
   if arm=='speech_only':
    if v.get('job_id')==job and not v.get('busy'):
     terminal=v.get('phase');metrics=dict(v.get('metrics',{}));break
   else:
    if event and event['state'] in ('played','failed','uncertain','expired'):
     terminal=event['state'];row['event_number']=event['n']
     receipt=next((h for h in v.get('history',[]) if h.get('capture_id')=='iot-'+str(event['n']) and h.get('playback_complete')),None)
     if receipt:
      metrics=receipt.get('playback_metrics',{});tid=receipt.get('turn_id');turn=next((r for r in api('/api/turns')['turns'] if r['turn_id']==tid),{})
      reply=turn.get('result',{}).get('reply_text','');rmetrics=turn.get('metrics',{});row['cloud_timing']=rmetrics.get('conversation_timing',{});row['reply_context']=rmetrics.get('reply_context',{});row['reply_route']=rmetrics.get('reply_input',{})
     row['session_active_after_playback']=v.get('session',{}).get('active');break
   time.sleep(.25)
  row.update(terminal=terminal,total_ms=round((time.perf_counter()-start)*1000,3),first_pcm_observed_ms=first_pcm,reply=reply,reply_chars=len(reply),timeline=timeline,
   playback={k:metrics.get(k) for k in ['sent_audio_bytes','played_audio_bytes','device_underrun_count','backpressure_retries','max_chunk_roundtrip_ms','first_audio_ms','tts_finished_ms']})
  if thread:thread.join(70)
  p=row['playback'];row['pass']=terminal in ('done','played') and p.get('sent_audio_bytes',0)>0 and p.get('sent_audio_bytes')==p.get('played_audio_bytes') and p.get('device_underrun_count')==0
  if arm=='ble_cloud':row['pass']=bool(row['pass'] and row.get('sender_result')=='ESP_OK' and str(value) in reply and row.get('session_active_after_playback'))
  rows.append(row);(OUT/'hardware-rounds.json').write_text(json.dumps(rows,ensure_ascii=False,indent=2),encoding='utf8');print(json.dumps({k:row[k] for k in ['pair','arm','terminal','total_ms','first_pcm_observed_ms','pass']},ensure_ascii=False),flush=True)
stop_confirmed()
(OUT/'hardware-complete.json').write_text(json.dumps({'rounds':len(rows),'pass':sum(r['pass'] for r in rows)}),encoding='utf8')
