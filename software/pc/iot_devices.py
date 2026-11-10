"""BLE IoT application authentication, durable enqueue and serial reminder delivery.
Raw proofs and keys remain private; public status contains only profiles and events.
"""
import hashlib,hmac,json,math,re,sqlite3,threading,time
from pathlib import Path
TYPES={'bool','int','float','text','enum','event'}
CATEGORIES={'environment','contact','motion','appliance','button','alarm','custom'}
IDENT=re.compile(r'^[A-Za-z0-9_-]{1,40}$')
HEX=re.compile(r'^[0-9a-f]{64}$')
def parse_body(raw):
 def unique(pairs):
  out={}
  for k,v in pairs:
   if k in out:raise ValueError('duplicate')
   out[k]=v
  return out
 if not isinstance(raw,str) or len(raw.encode())>640:raise ValueError('body')
 d=json.loads(raw,object_pairs_hook=unique,parse_constant=lambda v:(_ for _ in ()).throw(ValueError('number')))
 if not isinstance(d,dict) or (not isinstance(d.get('id'),str) or not IDENT.fullmatch(d['id'])) or d.get('kind') not in ('hello','event'):raise ValueError('identity')
 if d['kind']=='hello':
  if set(d)!={'id','kind','model','fields'} or not isinstance(d['model'],str) or len(d['model'])>48:raise ValueError('hello')
  fields=d['fields']
  if not isinstance(fields,dict) or not 1<=len(fields)<=16 or any(not IDENT.fullmatch(k) or v not in TYPES for k,v in fields.items()):raise ValueError('fields')
 else:
  if set(d)!={'id','kind','mid','key','type','value'} or not isinstance(d['mid'],str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,48}',d['mid']) or not isinstance(d['key'],str) or not IDENT.fullmatch(d['key']) or d['type'] not in TYPES:raise ValueError('event')
  v=d['value'];t=d['type']
  valid=(type(v) is bool if t=='bool' else type(v) is int and abs(v)<=1e9 if t=='int' else type(v) in (int,float) and math.isfinite(v) and abs(v)<=1e9 if t=='float' else isinstance(v,str) and len(v.encode())<=128)
  if not valid:raise ValueError('value')
 return d

def signature(key,nonce,body):return hmac.new(bytes.fromhex(key),(nonce+body).encode(),hashlib.sha256).hexdigest()

class IoTDevices:
 def __init__(self,path,link,delivery,*,clock=time.time,features=None):
  path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
  self.db=sqlite3.connect(path,check_same_thread=False);self.db.row_factory=sqlite3.Row
  self.db.executescript("PRAGMA journal_mode=WAL;\nCREATE TABLE IF NOT EXISTS peers(id TEXT PRIMARY KEY,name TEXT NOT NULL,location TEXT NOT NULL,category TEXT NOT NULL,secret TEXT NOT NULL,fields TEXT NOT NULL,enabled INTEGER NOT NULL DEFAULT 1);\nCREATE TABLE IF NOT EXISTS events(n INTEGER PRIMARY KEY AUTOINCREMENT,device TEXT NOT NULL,mid TEXT NOT NULL,payload TEXT NOT NULL,state TEXT NOT NULL,created REAL NOT NULL,job TEXT,UNIQUE(device,mid));\n")
  self.db.commit();self.link=link;self.delivery=delivery;self.clock=clock;self.lock=threading.RLock();self.pending={};self.queue=[];self.stop=threading.Event();self.thread=None;self.inflight=None
  self.features=features
  self.rejected=0;self.duplicates=0;self.errors=0;binder=getattr(link,'bind_iot_controller',None)
  if callable(binder):binder(self)
 def start(self):
  with self.lock,self.db:self.db.execute("UPDATE events SET state='uncertain' WHERE state='submitted'")
  self.thread=threading.Thread(target=self._run,name='iot-reminders',daemon=True);self.thread.start()
 def close(self):
  self.stop.set()
  if self.thread:self.thread.join(3)
  with self.lock:self.db.close()
 def enqueue_wire(self,wire,identity):
  # DeviceLink has checked session/generation; bound this queue before worker I/O.
  with self.lock:
   if len(self.queue)>=16:return
   if set(wire)!={'type','proto','nonce','body','mac'}:return
   if not isinstance(wire['nonce'],str) or not re.fullmatch('[0-9a-f]{32}',wire['nonce']) or not isinstance(wire['mac'],str) or not HEX.fullmatch(wire['mac']):return
   if not isinstance(wire['body'],str) or len(wire['body'].encode())>640:return
   self.queue.append((dict(wire),identity))
 def _process(self,w,identity):
  try:d=parse_body(w['body'])
  except (ValueError,TypeError):
   with self.lock:self.rejected+=1
   return
  ident=d['id'];mid=d.get('mid','hello');state='unregistered';secret=None
  with self.lock:
   peer=self.db.execute('SELECT * FROM peers WHERE id=?',(ident,)).fetchone()
   if self.features is not None and not self.features.enabled('iot_devices'):
    secret=peer['secret'] if peer else None;state='disabled'
   elif peer:
    secret=peer['secret']
    if not hmac.compare_digest(signature(secret,w['nonce'],w['body']),w['mac']):state='rejected';self.rejected+=1
    elif not peer['enabled']:state='disabled'
    elif d['kind']=='hello':state='registered'
    elif json.loads(peer['fields']).get(d['key'])!=d['type']:state='rejected';self.rejected+=1
    else:
     old=self.db.execute('SELECT n,payload FROM events WHERE device=? AND mid=?',(ident,mid)).fetchone()
     if old:
      if old['payload']==w['body']:self.duplicates+=1;state='queued'
      else:state='rejected';self.rejected+=1
     elif self.db.execute("SELECT COUNT(*) FROM events WHERE state IN ('queued','submitted')").fetchone()[0]>=100:state='busy'
     else:
      with self.db:
       self.db.execute("INSERT INTO events(device,mid,payload,state,created) VALUES(?,?,?,'queued',?)",(ident,mid,w['body'],self.clock()))
      state='queued'
   elif d['kind']=='hello':
    self.pending={k:v for k,v in self.pending.items() if self.clock()-v['at']<300}
    if ident in self.pending or len(self.pending)<8:self.pending[ident]={'at':self.clock(),'hello':d,'proof':w}
    state='pending'
  # ACK is authenticated end-to-end; a BLE write response alone is never acceptance.
  reply={'nonce':w['nonce'],'id':ident,'mid':mid,'state':state}
  if secret:reply['mac']=signature(secret,w['nonce'],mid+':'+state)
  self.link.send_iot_result(reply,identity)
 def register(self,data):
  if self.features is not None and not self.features.enabled('iot_devices'):return {'ok':False,'error':'feature_disabled'}
  if not isinstance(data,dict) or set(data)!={'id','name','location','category','key'}:return {'ok':False,'error':'invalid_fields'}
  ident=data['id'];key=data['key'];name=data['name'];location=data['location'];category=data['category']
  if not isinstance(ident,str) or not IDENT.fullmatch(ident) or not isinstance(key,str) or not HEX.fullmatch(key) or not isinstance(name,str) or not 1<=len(name.strip())<=40 or not isinstance(location,str) or len(location)>40 or not isinstance(category,str) or category not in CATEGORIES:return {'ok':False,'error':'invalid_profile'}
  with self.lock:
   pending=self.pending.get(ident)
   if not pending or self.clock()-pending['at']>300:return {'ok':False,'error':'discovery_expired'}
   w=pending['proof']
   if not hmac.compare_digest(signature(key,w['nonce'],w['body']),w['mac']):return {'ok':False,'error':'pairing_key_mismatch'}
   if self.db.execute('SELECT COUNT(*) FROM peers').fetchone()[0]>=16:return {'ok':False,'error':'device_limit'}
   try:
    with self.db:self.db.execute('INSERT INTO peers VALUES(?,?,?,?,?,?,1)',(ident,name.strip(),location,category,key,json.dumps(pending['hello']['fields'])))
   except sqlite3.IntegrityError:return {'ok':False,'error':'already_registered'}
   self.pending.pop(ident,None)
  return {'ok':True}
 def remove(self,data):
  if not isinstance(data,dict) or set(data)!={'id'} or not isinstance(data['id'],str):return {'ok':False,'error':'invalid_fields'}
  with self.lock,self.db:
   self.db.execute("UPDATE events SET state='cancelled' WHERE device=? AND state='queued'",(data['id'],))
   self.db.execute('DELETE FROM peers WHERE id=?',(data['id'],))
  return {'ok':True}
 def status(self):
  with self.lock:
   peers=[{**dict(r),'fields':json.loads(r['fields'])} for r in self.db.execute('SELECT id,name,location,category,fields,enabled FROM peers ORDER BY id')]
   pending=[{'id':k,'model':v['hello']['model'],'fields':v['hello']['fields']} for k,v in self.pending.items() if self.clock()-v['at']<300]
   events=[{'n':r['n'],'device':r['device'],'mid':r['mid'],'state':r['state'],'created':r['created'],'key':json.loads(r['payload'])['key'],'value':json.loads(r['payload'])['value']} for r in self.db.execute('SELECT * FROM events ORDER BY n DESC LIMIT 30')]
   radio=((self.link.status().get('device') or {}).get('telemetry') or {}).get('iot_ble',{}) if callable(getattr(self.link,'status',None)) else {}
   return {'ok':True,'enabled':self.features is None or self.features.enabled('iot_devices'),'radio':radio,'devices':peers,'pending':pending,'events':events,'rejected':self.rejected,'duplicates':self.duplicates,'worker_errors':self.errors,'offline_policy':'retry_same_message_id_until_queued_ack'}
 def discard_pending(self):
  with self.lock,self.db:
   self.pending.clear();self.queue.clear()
   self.db.execute("UPDATE events SET state='disabled' WHERE state='queued'")
 def _deliver(self):
  if self.inflight:
   n,job=self.inflight;result=self.delivery.poll(job)
   if result:
    with self.lock,self.db:self.db.execute('UPDATE events SET state=? WHERE n=?',(result,n))
    self.inflight=None
   return
  if self.features is not None and not self.features.enabled('iot_devices'):
   self.discard_pending();return
  with self.lock:
   r=self.db.execute("SELECT e.*,p.name,p.location,p.category FROM events e JOIN peers p ON p.id=e.device WHERE e.state='queued' AND p.enabled=1 ORDER BY n LIMIT 1").fetchone()
   if r is None:return
   if self.clock()-r['created']>3600:
    with self.db:self.db.execute("UPDATE events SET state='expired' WHERE n=?",(r['n'],))
    return
   d=json.loads(r['payload'])
   # Persist admission before an external wake can begin. A crash from here
   # has unknown delivery outcome and is marked uncertain on the next start.
   with self.db:self.db.execute("UPDATE events SET state='submitted',job=NULL WHERE n=?",(r['n'],))
  try:
   job=self.delivery.submit_event({'source':'iot','kind':'device_event','event_id':d['mid'],
     'device_id':r['device'],'device_name':r['name'],'location':r['location'],'category':r['category'],
     'field':d['key'],'data_type':d['type'],'value':d['value'],'created':r['created']},activity_id='iot-'+str(r['n']))
  except BaseException:
   with self.lock,self.db:self.db.execute("UPDATE events SET state='uncertain' WHERE n=?",(r['n'],))
   raise
  if job:
   # Keep polling the accepted owner even if recording its job ID fails.
   self.inflight=(r['n'],job)
   with self.lock,self.db:self.db.execute("UPDATE events SET job=? WHERE n=?",(job,r['n']))
  else:
   with self.lock,self.db:
    enabled=self.features is None or self.features.enabled('iot_devices')
    present=self.db.execute('SELECT enabled FROM peers WHERE id=?',(r['device'],)).fetchone()
    state='disabled' if not enabled else 'queued' if present and present['enabled'] else 'cancelled'
    self.db.execute('UPDATE events SET state=? WHERE n=?',(state,r['n']))
 def _run(self):
  while not self.stop.wait(.1):
   with self.lock:item=self.queue.pop(0) if self.queue else None
   try:
    if item:self._process(*item)
    self._deliver()
   except Exception:
    # Only a bounded count is public; never emit keys/bodies/provider exceptions.
    with self.lock:self.errors+=1
