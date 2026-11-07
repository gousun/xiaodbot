import tempfile
import unittest
from pathlib import Path
from reminders import Reminders


class Voice:
    def __init__(self):self.v={'busy':False,'session':{'active':False}};self.calls=[]
    def status(self):return {'voice':dict(self.v)}
    def speak(self,text):
        self.calls.append(text);self.v.update(busy=True,job_id='job1',phase='playing')
        return 202,{'job_id':'job1'}


class ReminderTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.path=Path(self.tmp.name)/'reminders.sqlite'
        self.now=1800000000.;self.voice=Voice();self.r=Reminders(self.path,self.voice,now=lambda:self.now)
    def tearDown(self):self.r.close();self.tmp.cleanup()
    def create(self,key='one'):
        from datetime import datetime, timezone
        return self.r.execute('create_reminder',{'text':'合成喝水','at':datetime.fromtimestamp(self.now+60,timezone.utc).isoformat(),'advance_minutes':0},key)
    def test_create_is_persistent_and_idempotent(self):
        self.create();self.create();self.assertEqual(len(self.r.rows()),1)
        self.r.close();self.r=Reminders(self.path,self.voice,now=lambda:self.now)
        self.assertEqual(self.r.rows()[0]['text'],'合成喝水')
    def test_cancelled_never_speaks(self):
        result=self.create();self.r.execute('cancel_reminder',{'id':result['id']},'cancel')
        self.now+=120;self.r.tick();self.assertEqual(self.voice.calls,[])
    def test_busy_defers_and_playback_is_not_prematurely_marked(self):
        self.create();self.now+=60;self.voice.v['busy']=True;self.r.tick();self.assertEqual(self.voice.calls,[])
        self.voice.v['busy']=False;self.r.tick();self.assertEqual(self.r.rows()[0]['status'],'delivering')
        self.voice.v.update(busy=False,phase='done');self.r.tick();self.assertEqual(self.r.rows(),[])
        self.r.tick();self.assertEqual(len(self.voice.calls),1)
    def test_past_naive_bad_advance_are_rejected(self):
        for args in ({'text':'x','at':'2020-01-01T06:00:00+08:00'}, {'text':'x','at':'2030-01-01T06:00:00'}, {'text':'x','at':'2030-01-01T06:00:00+08:00','advance_minutes':True}):
            self.assertIn('error',self.r.execute('create_reminder',args,'bad'))
        self.assertEqual(self.r.rows(),[])
    def test_interrupted_delivery_never_automatically_replays(self):
        self.create();self.now+=60;self.r.tick();self.r.close();self.r=Reminders(self.path,self.voice,now=lambda:self.now)
        self.assertEqual(self.r.rows()[0]['status'],'uncertain')
        self.r.tick();self.assertEqual(len(self.voice.calls),1)
