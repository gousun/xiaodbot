import asyncio
import json
import threading
import time
import unittest
from types import SimpleNamespace
from ble_bridge import BleBridge, SERVICE
from ui_server import ApiRouter

class Link:
    def __init__(self): self.device={"connected":False}
    def status(self): return {"device":self.device}
class Client:
    def __init__(self):self.is_connected=False;self.packets=[];self.disconnects=0
    async def connect(self):self.is_connected=True
    async def disconnect(self):self.is_connected=False;self.disconnects+=1
    async def read_gatt_char(self,char):return b'{"proto":2,"state":"idle"}'
    async def write_gatt_char(self,char,data,response):self.packets.append(bytes(data))
class BridgeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.link=Link();self.client=Client();self.scans=0;self.paired=True
        async def scan(**kwargs):
            self.scans+=1
            self.assertEqual(kwargs['service_uuids'],[SERVICE])
            return {'x':(SimpleNamespace(name='Spheribot-test',address='00:00:00:00:00:01'),SimpleNamespace(local_name='Spheribot-test',service_uuids=[SERVICE]))}
        async def paired(device):return self.paired
        self.b=BleBridge(self.link,scanner=scan,client_factory=lambda *a,**k:self.client,paired=paired)
        self.b._io=asyncio.Lock()
    async def test_network_mode_never_scans(self):
        self.link.device={'connected':True};await self.b._tick()
        self.assertEqual(self.scans,0);self.assertEqual(self.b.status()['phase'],'network_online')
    async def test_ota_maintenance_blocks_scanning_and_credentials(self):
        self.link.status=lambda:{'maintenance':{'active':True},'device':{'connected':False}}
        await self.b._tick();self.assertEqual(self.scans,0)
        with self.assertRaisesRegex(ValueError,'maintenance'):self.b.submit({'ssid':'test','password':'secret'})
    async def test_unpaired_requires_screen_pin_without_connecting(self):
        self.paired=False;await self.b._tick()
        self.assertEqual(self.b.status()['phase'],'pairing_required');self.assertFalse(self.client.is_connected)
    async def test_already_paired_robot_connects_without_browser_chooser(self):
        await self.b._tick();self.assertEqual(self.b.status()['phase'],'connected')
        self.assertEqual(len(self.b.status()['connection_id']),32)
    async def test_system_pairing_can_finish_after_advertising_stops(self):
        self.paired=False;await self.b._tick()
        self.paired=True;self.b._next_scan=0
        await self.b._tick()
        self.assertEqual(self.scans,1)
        self.assertEqual(self.b.status()['phase'],'connected')
    async def test_multiple_robots_are_not_silently_selected(self):
        original=self.b._scanner
        async def scan(**kwargs):
            found=await original(**kwargs);return {**found,'y':found['x']}
        self.b._scanner=scan;await self.b._tick()
        self.assertEqual(self.b.status()['phase'],'multiple_devices');self.assertFalse(self.client.is_connected)
    async def test_packet_protocol_and_credential_redaction(self):
        await self.b._tick();request='ab'*16;self.b._job={'id':request,'state':'sending','deadline':time.monotonic()+90}
        data=BleBridge.validate({'ssid':'中文 WiFi','password':'synthetic-secret'})
        await self.b._send(self.client,data,request)
        self.assertEqual(self.client.packets[0],bytes([1])+bytes.fromhex(request))
        self.assertEqual(self.client.packets[-1],bytes([3]))
        self.assertTrue(all(len(p)<=20 for p in self.client.packets))
        config=json.loads(b''.join(p[1:] for p in self.client.packets[1:-1]));self.assertEqual(config['ssid'],'中文 WiFi')
        self.assertNotIn('ws_url',config);self.assertFalse(any(data))
        self.assertNotIn('synthetic-secret',json.dumps(self.b.status()));self.assertFalse(self.client.is_connected)
    async def test_only_current_network_request_can_complete_job(self):
        self.b._job={'id':'a'*32,'state':'connecting','deadline':time.monotonic()+90}
        self.link.device={'connected':True,'telemetry':{'provisioning_id':'b'*32,'provisioning_state':'connected'}}
        await self.b._tick();self.assertEqual(self.b.status()['job']['state'],'connecting')
        self.link.device['telemetry']['provisioning_id']='a'*32
        await self.b._tick();self.assertEqual(self.b.status()['job']['state'],'connected')
    async def test_timeout_is_uncertain_not_success(self):
        self.b._job={'id':'a'*32,'state':'connecting','deadline':0}
        await self.b._tick();self.assertEqual(self.b.status()['job']['state'],'uncertain')
    async def test_stale_connection_cannot_receive_credentials(self):
        await self.b._tick();self.b._loop=asyncio.get_running_loop()
        with self.assertRaisesRegex(ValueError,'connection_changed'):
            self.b.submit({'ssid':'test','password':'synthetic','connection_id':'stale'})
        self.assertEqual(self.client.packets,[])
    async def test_invalid_payloads_rejected(self):
        for payload in [{'ssid':'a'*33,'password':''},{'ssid':'ok','password':7},{'ssid':'ok','password':'','ws_url':'ws://127.0.0.1:8765'},{'ssid':'ok','password':'','extra':'private'}]:
            with self.assertRaises(ValueError):BleBridge.validate(payload)
    async def test_router_validation_never_returns_credentials(self):
        r=ApiRouter();code,payload=r.handle('POST','/api/device/ble/provision',{},json.dumps({'ssid':'bad','password':'secret','extra':True}).encode(),{'ble_bridge':self.b})
        self.assertEqual(code,400);self.assertNotIn('secret',json.dumps(payload))
    async def test_connect_failure_releases_native_client(self):
        async def fail():raise OSError('private remote error')
        self.client.connect=fail
        with self.assertRaises(OSError):await self.b._tick()
        await self.b._disconnect();self.assertEqual(self.client.disconnects,1)

class LifecycleTests(unittest.TestCase):
    def test_worker_stops_without_a_robot_or_windows(self):
        link=Link()
        async def scan(**kwargs):await asyncio.sleep(30)
        bridge=BleBridge(link,scanner=scan,client_factory=Client,paired=lambda _:True)
        bridge.start();time.sleep(.05);bridge.close();self.assertFalse(bridge._thread.is_alive())
