import json,tempfile,unittest,time
from pathlib import Path
from types import SimpleNamespace
from iot_devices import IoTDevices,parse_body,signature
KEY='12'*32
NONCE='34'*16
class Link:
 def __init__(self):self.replies=[]
 def bind_iot_controller(self,c):self.controller=c
 def send_iot_result(self,r,i):self.replies.append(r);return True
class Delivery:
 def __init__(self):self.texts=[];self.available=True;self.wakes=[];self.result='played'
 def submit(self,text,**kwargs):
  if not self.available:return None
  self.texts.append(text);return 'job'
 def submit_event(self,event,**kwargs):return self.submit(event,**kwargs)
 def poll(self,job):return self.result
 def wake_after_playback(self,job,**kwargs):self.wakes.append((job,kwargs))
class IoTTests(unittest.TestCase):
 def setUp(self):
  self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup);self.link=Link();self.delivery=Delivery();self.now=100
  self.iot=IoTDevices(Path(self.temp.name)/'iot.sqlite',self.link,self.delivery,clock=lambda:self.now);self.addCleanup(self.iot.close)
 def wire(self,d,key=KEY,nonce=NONCE):
  body=json.dumps(d,separators=(',',':'));return {'type':'iot.message','proto':1,'nonce':nonce,'body':body,'mac':signature(key,nonce,body)}
 def hello(self):return {'id':'test-s3','kind':'hello','model':'fixture','fields':{'temperature':'float','door_open':'bool','button':'event'}}
 def event(self,mid='one',**kw):return dict({'id':'test-s3','kind':'event','mid':mid,'key':'temperature','type':'float','value':28.5},**kw)
 def process(self,d,**kw):self.iot._process(self.wire(d,**kw),('session',1))
 def register(self):
  self.process(self.hello());r=self.iot.register({'id':'test-s3','name':'测试设备','location':'书房','category':'environment','key':KEY});self.assertTrue(r['ok'])
 def test_unknown_hello_only_creates_pending_profile(self):
  self.process(self.hello());s=self.iot.status();self.assertEqual(len(s['pending']),1);self.assertEqual(s['events'],[]);self.assertEqual(self.link.replies[-1]['state'],'pending')
 def test_unknown_event_never_wakes(self):
  self.process(self.event());self.iot._deliver();self.assertFalse(self.delivery.texts);self.assertEqual(self.iot.status()['events'],[])
 def test_registration_requires_matching_bootstrap_key(self):
  self.process(self.hello());r=self.iot.register({'id':'test-s3','name':'test','location':'','category':'custom','key':'56'*32});self.assertEqual(r['error'],'pairing_key_mismatch');self.assertFalse(self.iot.status()['devices'])
 def test_expired_discovery_cannot_register(self):
  self.process(self.hello());self.now=401;r=self.iot.register({'id':'test-s3','name':'test','location':'','category':'custom','key':KEY});self.assertEqual(r['error'],'discovery_expired')
 def test_registered_message_is_durably_queued_before_authenticated_ack(self):
  self.register();self.process(self.event());ack=self.link.replies[-1];self.assertEqual(ack['state'],'queued');self.assertEqual(ack['mac'],signature(KEY,NONCE,'one:queued'));self.assertEqual(len(self.iot.status()['events']),1)
 def test_wrong_mac_and_tampered_body_never_enqueue(self):
  self.register();self.process(self.event(),key='56'*32);self.assertEqual(self.iot.status()['rejected'],1);self.assertEqual(self.iot.status()['events'],[])
 def test_same_message_id_retry_is_not_announced_twice(self):
  self.register();self.process(self.event());self.process(self.event(),nonce='ab'*16);self.assertEqual(len(self.iot.status()['events']),1);self.assertEqual(self.iot.status()['duplicates'],1)
  self.iot._deliver();self.iot._deliver();self.iot._deliver();self.assertEqual(len(self.delivery.texts),1);self.assertEqual(self.iot.status()['events'][0]['state'],'played')
  self.assertFalse(self.delivery.wakes);self.assertEqual(self.delivery.texts[0]['source'],'iot');self.assertEqual(self.delivery.texts[0]['value'],28.5)
 def test_failed_reminder_does_not_wake_or_replay(self):
  self.register();self.process(self.event());self.delivery.result='failed'
  self.iot._deliver();self.iot._deliver();self.iot._deliver()
  self.assertEqual(self.iot.status()['events'][0]['state'],'failed');self.assertFalse(self.delivery.wakes);self.assertEqual(len(self.delivery.texts),1)
 def test_message_id_payload_conflict_is_rejected(self):
  self.register();self.process(self.event());self.process(self.event(value=20));self.assertEqual(self.link.replies[-1]['state'],'rejected');self.assertEqual(len(self.iot.status()['events']),1)
 def test_declared_field_type_cannot_change(self):
  self.register();self.process(self.event(key='door_open',type='text',value='yes'));self.assertFalse(self.iot.status()['events'])
 def test_invalid_values_duplicate_json_and_oversized_body_fail(self):
  for value in [True,float('inf'),{'x':1},None]:
   with self.assertRaises((ValueError,TypeError)):parse_body(json.dumps(self.event(value=value)))
  with self.assertRaises(ValueError):parse_body('{"id":"a","id":"b","kind":"hello"}')
  with self.assertRaises(ValueError):parse_body('x'*641)
 def test_public_status_has_no_key_nonce_mac_or_proof(self):
  self.register();raw=json.dumps(self.iot.status());self.assertNotIn(KEY,raw);self.assertNotIn(NONCE,raw);self.assertNotIn('proof',raw);self.assertNotIn('secret',raw)
 def test_removed_device_cannot_publish(self):
  self.register();self.process(self.event());self.iot.remove({'id':'test-s3'});self.process(self.event(mid='two'));self.assertEqual(len(self.iot.status()['events']),1);self.assertEqual(self.iot.status()['events'][0]['state'],'cancelled')
 def test_busy_delivery_defers_without_losing_queued_event(self):
  self.register();self.process(self.event());self.delivery.available=False;self.iot._deliver();self.assertEqual(self.iot.status()['events'][0]['state'],'queued');self.assertFalse(self.delivery.texts)
 def test_wire_queue_is_bounded(self):
  for i in range(30):self.iot.enqueue_wire(self.wire(self.hello()),('session',1))
  self.assertEqual(len(self.iot.queue),16)
 def test_reregister_fails_without_overwriting_key(self):
  self.register();self.process(self.hello());r=self.iot.register({'id':'test-s3','name':'new','location':'','category':'custom','key':'56'*32});self.assertFalse(r['ok']);self.assertEqual(self.iot.status()['devices'][0]['name'],'测试设备')

class IoTLinkFenceTests(unittest.TestCase):
 def test_iot_wire_is_bound_to_current_robot_connection(self):
  from device_link import DeviceLink
  link=DeviceLink();self.addCleanup(link.close);received=[]
  link.bind_iot_controller(SimpleNamespace(enqueue_wire=lambda message,identity:received.append(identity)))
  with link._lock:
   link._device.update(connected=True,session_id='session',capabilities=['ble_iot_v1']);link._diag_connection_generation=9
  message={'type':'iot.message','proto':1}
  link._handle_device_message(message,session='old',connection_generation=9)
  link._handle_device_message(message,session='session',connection_generation=8)
  link._handle_device_message({**message,'proto':True},session='session',connection_generation=9)
  self.assertEqual(received,[])
  link._handle_device_message(message,session='session',connection_generation=9)
  self.assertEqual(received,[('session',9)])
 def test_radio_diagnostics_are_bounded_and_exclude_raw_fields(self):
  from device_link import DeviceLink
  link=DeviceLink();self.addCleanup(link.close)
  link._handle_device_message({'type':'device.status','proto':1,'iot_ble':{'state':'iot_ready','active':True,'connected':False,'internal_free':40000,'largest':True,'secret':'do not retain'}})
  radio=link.status()['device']['telemetry']['iot_ble']
  self.assertEqual(radio,{'state':'iot_ready','active':True,'connected':False,'internal_free':40000})
