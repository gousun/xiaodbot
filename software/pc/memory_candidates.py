"""Bounded background proposals. No database writes or identity assumptions."""
import queue
import re
import threading
import time
from collections import deque
from local_assistant_extensions import LocalAssistant

def validated_facts(value,text):
    facts=[]
    for fact in value.get('facts',[])[:5]:
        if (isinstance(fact,dict) and isinstance(fact.get('text'),str) and fact['text'] and
            isinstance(fact.get('evidence'),str) and fact['evidence'] and re.search(r'我|本人',fact['text']) and
            fact['text'] in text and fact['evidence'] in text and
            fact.get('kind') in ('preference','profile','temporary','schedule')):
            facts.append({'text':fact['text'][:400],'kind':fact['kind'],
                          'long_term':fact.get('persist') is True and fact['kind'] in ('preference','profile')})
    return facts

class MemoryCandidates:
    def __init__(self,pipeline,runtime,scope_runtime):
        self.pipeline,self.runtime,self.scope_runtime=pipeline,runtime,scope_runtime
        self.local=LocalAssistant(pipeline.action_base_url,pipeline.action_model_name)
        self.rows=deque(maxlen=20);self.lock=threading.Lock();self.queue=queue.Queue(maxsize=1)
        self.cancel=threading.Event();self.closed=False;self.last_error=None;self.sequence=0
        runtime.add_event_listener(self.on_event)
        self.worker=threading.Thread(target=self._run,name='memory-candidates',daemon=True);self.worker.start()

    def on_event(self,event):
        if event.get('type')=='turn.started':
            with self.lock:
                self.sequence+=1
                self.cancel.set()
            while not self.queue.empty():
                try:self.queue.get_nowait()
                except queue.Empty:break
        if event.get('type')!='turn.done' or self.closed:return
        row=self.runtime.turn_snapshot(event.get('turn_id')) or {}
        if row.get('status')!='done' or not row.get('text'):return
        from conversation_agent import _META
        if not re.search(r'我|本人',row['text']) or _META.search(row['text']) or re.search(r'如果|假如',row['text']):return
        scope=self.scope_runtime.conversation_tool_scope() if self.scope_runtime else {}
        item=(row,dict(scope),self.sequence)
        try:self.queue.put_nowait(item)
        except queue.Full:pass

    def _run(self):
        while not self.closed:
            try:row,scope,sequence=self.queue.get(timeout=.5)
            except queue.Empty:continue
            with self.lock:
                if sequence!=self.sequence:continue
                cancel=threading.Event();self.cancel=cancel
            started=time.perf_counter()
            try:
                payload={'current_user':row['text'][:1200],'known_facts':[]}
                endpoint=getattr(self.pipeline,'_assistant_endpoint',None)
                revision=endpoint.generation() if endpoint else None
                client=endpoint.client() if endpoint else self.local
                value=client.infer('memory',payload,cancel=cancel)
                if endpoint and revision!=endpoint.generation():continue
                current=self.scope_runtime.conversation_tool_scope() if self.scope_runtime else {}
                if cancel.is_set() or sequence!=self.sequence or current!=scope:continue
                facts=validated_facts(value,row['text'])
                with self.lock:
                    if self.closed or cancel.is_set() or sequence!=self.sequence:continue
                    self.rows.appendleft({'turn_id':row['turn_id'],'facts':facts,'saved':False,
                         'backend':(client.profile['provider'] if endpoint else 'local'),'elapsed_ms':round((time.perf_counter()-started)*1000),
                         'person_id':scope.get('person_id')})
                    self.last_error=None
            except Exception:
                if not cancel.is_set():self.last_error='candidate_inference_unavailable'

    def status(self):
        with self.lock:
            return {'items':[dict(r) for r in self.rows],
                    'error':self.last_error,'automatic_save':False}

    def close(self):
        self.closed=True;self.cancel.set();self.runtime.remove_event_listener(self.on_event)
