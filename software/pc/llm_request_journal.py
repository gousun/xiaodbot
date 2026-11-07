"""Local, user-visible LLM request snapshots without credentials or image data."""
import json
import os
from pathlib import Path
import threading
import time
import uuid

class LLMRequestJournal:
    def __init__(self, path):
        self.path=Path(path);self._lock=threading.RLock()

    def records(self, limit=100, turn_id=None):
        with self._lock:
            rows=json.loads(self.path.read_text(encoding='utf-8')) if self.path.exists() else []
            if turn_id is not None:rows=[r for r in rows if r.get('turn_id')==turn_id]
            return list(reversed(rows[-max(1,min(100,int(limit))):]))

    def record(self, request, *, route, turn_id=None):
        safe={k:request[k] for k in ('model','temperature','max_tokens','response_format','tools','tool_choice') if k in request}
        messages=[];images=0
        for message in request.get('messages',[]):
            item={'role':message.get('role')};content=message.get('content')
            for key in ('tool_calls','tool_call_id','name'):
                if key in message:item[key]=message[key]
            if isinstance(content,str):item['content']=content
            elif isinstance(content,list):
                parts=[]
                for part in content:
                    if part.get('type')=='text':parts.append({'type':'text','text':part.get('text','')})
                    elif part.get('type')=='image_url':
                        images+=1;parts.append({'type':'image','attached':True,'content_retained':False})
                item['content']=parts
            else:item['content']=''
            messages.append(item)
        safe['messages']=messages
        row={'request_id':uuid.uuid4().hex,'turn_id':turn_id,'route':route,'at':time.time(),
             'image_count':images,'request':safe,'state':'submitted'}
        encoded=json.dumps(row,ensure_ascii=False,allow_nan=False)
        if len(encoded)>512000:raise ValueError('request_snapshot_too_large')
        with self._lock:
            rows=list(reversed(self.records(100)));rows.append(row)
            self.path.parent.mkdir(parents=True,exist_ok=True)
            tmp=self.path.with_suffix('.tmp');tmp.write_text(json.dumps(rows[-100:],ensure_ascii=False,allow_nan=False),encoding='utf-8');os.replace(tmp,self.path)
        return row['request_id']

    def finish(self, request_id, result):
        with self._lock:
            rows=list(reversed(self.records(100)))
            for row in rows:
                if row.get('request_id')==request_id:
                    row['result']=result;row['state']='completed';row['completed_at']=time.time()
                    self._save(rows)
                    return True
        return False

    def _save(self, rows):
        self.path.parent.mkdir(parents=True,exist_ok=True)
        tmp=self.path.with_suffix('.tmp');tmp.write_text(json.dumps(rows[-100:],ensure_ascii=False,allow_nan=False),encoding='utf-8');os.replace(tmp,self.path)

    def activity(self, *, status, text, activity_id=None, session_epoch=None, metrics=None):
        if status not in ('queued','playing','played','failed','dropped'):raise ValueError('invalid_activity_status')
        activity_id=activity_id or uuid.uuid4().hex
        with self._lock:
            rows=list(reversed(self.records(100)))
            row=next((r for r in rows if r.get('activity_id')==activity_id),None)
            if row is None:
                row={'activity_id':activity_id,'kind':'proactive_speech','at':time.time(),'text':str(text)[:1200],'session_epoch':session_epoch};rows.append(row)
            if row.get('status') in ('played','failed','dropped'):return activity_id
            row.update(status=status,updated_at=time.time())
            if isinstance(metrics,dict):row['playback_metrics']={k:metrics[k] for k in ('sent_audio_bytes','played_audio_bytes','device_underrun_count','speech_segments_total','speech_segments_completed') if k in metrics}
            self._save(rows)
        return activity_id
