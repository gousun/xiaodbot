import datetime as dt
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch
from pathlib import Path
from reminders import Reminders
import json
from contextlib import closing
from types import SimpleNamespace
from iot_devices import IoTDevices,signature


class ReminderBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.temporary=tempfile.TemporaryDirectory();self.addCleanup(self.temporary.cleanup)
        self.now=1800000000.
        self.reminders=Reminders(Path(self.temporary.name)/'reminders.sqlite',now=lambda:self.now)
        self.addCleanup(self.reminders.close)
        self.args={'text':'喝水','at':dt.datetime.fromtimestamp(self.now+3600,dt.timezone.utc).isoformat(),'advance_minutes':0}

    def create(self,key):return self.reminders.execute('create_reminder',self.args,key)

    def test_old_uncertain_rows_do_not_hide_pending_capacity(self):
        db=self.reminders.db
        for i in range(100):
            db.execute('INSERT INTO reminder VALUES(?,?,?,?,?,?,?)',(f'old-{i}','历史任务',self.now-100,'old','uncertain',None,None))
        db.commit()
        for i in range(100):self.assertTrue(self.create(str(i)).get('created'))
        self.assertEqual(self.create('overflow').get('error'),'too_many_reminders')
        self.assertEqual(db.execute("SELECT COUNT(*) FROM reminder WHERE status='pending'").fetchone()[0],100)

    def test_active_reminders_visible_before_historical_failures(self):
        db=self.reminders.db
        for i in range(100):db.execute('INSERT INTO reminder VALUES(?,?,?,?,?,?,?)',(str(i),'旧任务',self.now-100,'old','failed',None,None))
        db.commit();result=self.create('active')
        self.assertIn(result['id'],[r['id'] for r in self.reminders.rows()])

    def test_retry_at_capacity_returns_same_persisted_reminder(self):
        for i in range(100):self.create(str(i))
        retry=self.create('0')
        self.assertTrue(retry.get('created'));self.assertEqual(retry['id'],'r-0')
        self.assertEqual(self.reminders.db.execute('SELECT COUNT(*) FROM reminder').fetchone()[0],100)

    def test_reused_request_with_different_payload_is_not_claimed_created(self):
        self.create('one');self.args={**self.args,'text':'出门'}
        self.assertEqual(self.create('one').get('error'),'request_id_conflict')
        self.assertEqual(self.reminders.rows()[0]['text'],'喝水')

    def test_cancelled_request_cannot_claim_new_creation(self):
        row=self.create('one');self.reminders.execute('cancel_reminder',{'id':row['id']},'cancel')
        self.assertEqual(self.create('one').get('error'),'reminder_request_already_finished')
        self.assertEqual(self.reminders.rows(),[])

    def test_failed_commit_does_not_leave_an_apparently_created_reminder(self):
        path=Path(self.temporary.name)/'reminders.sqlite'
        self.reminders.db.execute('PRAGMA busy_timeout=1')
        with closing(sqlite3.connect(path)) as reader:
            reader.execute('BEGIN');reader.execute('SELECT * FROM reminder').fetchall()
            with self.assertRaises(sqlite3.OperationalError):self.create('locked')
            self.assertFalse(self.reminders.db.in_transaction)
            reader.rollback()
        self.assertEqual(self.reminders.rows(),[])
        self.assertTrue(self.create('locked').get('created'))


class LauncherHealthTests(unittest.TestCase):
    def test_http_failure_does_not_mean_owned_process_exited(self):
        import desktop_runtime as desktop
        self.assertFalse(desktop.service_process_exited(Mock(poll=lambda:None),1234))
        self.assertTrue(desktop.service_process_exited(Mock(poll=lambda:0),1234))

    def test_unknown_reused_process_status_is_not_proof_of_exit(self):
        import desktop_runtime as desktop
        for status,expected in [(True,False),(None,False),(False,True)]:
            with self.subTest(status=status),patch.object(desktop,'process_running',return_value=status):
                self.assertEqual(desktop.service_process_exited(None,1234),expected)

    def test_native_liveness_query_identifies_current_process(self):
        import os,desktop_runtime as desktop
        self.assertTrue(desktop.process_running(os.getpid()))


class IoTDurabilityTests(unittest.TestCase):
    def test_failed_commit_cannot_be_acknowledged_as_durable_on_retry(self):
        with tempfile.TemporaryDirectory() as temporary:
            path=Path(temporary)/'iot.sqlite';replies=[]
            link=SimpleNamespace(send_iot_result=lambda reply,identity:replies.append(reply))
            iot=IoTDevices(path,link,None);key='12'*32;nonce='34'*16
            def wire(data):
                body=json.dumps(data,separators=(',',':'))
                return {'type':'iot.message','proto':1,'nonce':nonce,'body':body,'mac':signature(key,nonce,body)}
            try:
                iot._process(wire({'id':'sensor','kind':'hello','model':'fixture','fields':{'temperature':'float'}}),('session',1))
                self.assertTrue(iot.register({'id':'sensor','name':'测试设备','location':'','category':'environment','key':key})['ok'])
                iot.db.execute('PRAGMA journal_mode=DELETE');iot.db.execute('PRAGMA busy_timeout=1')
                event=wire({'id':'sensor','kind':'event','mid':'one','key':'temperature','type':'float','value':20.5})
                # A real reader permits INSERT but prevents COMMIT acquiring its
                # exclusive lock. The failed transaction must be rolled back.
                with closing(sqlite3.connect(path)) as reader:
                    reader.execute('BEGIN');reader.execute('SELECT * FROM events').fetchall()
                    with self.assertRaises(sqlite3.OperationalError):iot._process(event,('session',1))
                    reader.rollback()
                iot._process(event,('session',1))
                self.assertEqual(replies[-1]['state'],'queued')
                self.assertFalse(iot.db.in_transaction)
                with closing(sqlite3.connect(path)) as reader:
                    self.assertEqual(reader.execute('SELECT COUNT(*) FROM events').fetchone()[0],1)
                self.assertFalse(iot.db.in_transaction)
            finally:iot.close()

    def test_delivery_owner_is_kept_if_recording_accepted_job_fails(self):
        with tempfile.TemporaryDirectory() as temporary:
            path=Path(temporary)/'iot.sqlite';reader=sqlite3.connect(path)
            calls=[];key='12'*32;nonce='34'*16
            def submit(event,**kwargs):
                calls.append(event)
                self.assertEqual(iot.db.execute('SELECT state FROM events').fetchone()[0],'submitted')
                reader.execute('BEGIN');reader.execute('SELECT * FROM events').fetchall()
                return 'job'
            delivery=SimpleNamespace(submit_event=submit,poll=lambda job:'played')
            iot=IoTDevices(path,SimpleNamespace(send_iot_result=lambda *a:None),delivery)
            def process(data):
                body=json.dumps(data,separators=(',',':'))
                iot._process({'type':'iot.message','proto':1,'nonce':nonce,'body':body,'mac':signature(key,nonce,body)},('session',1))
            try:
                process({'id':'sensor','kind':'hello','model':'fixture','fields':{'temperature':'float'}})
                self.assertTrue(iot.register({'id':'sensor','name':'测试设备','location':'','category':'environment','key':key})['ok'])
                iot.db.execute('PRAGMA journal_mode=DELETE');iot.db.execute('PRAGMA busy_timeout=1')
                process({'id':'sensor','kind':'event','mid':'one','key':'temperature','type':'float','value':20.5})
                with self.assertRaises(sqlite3.OperationalError):iot._deliver()
                self.assertIsNotNone(iot.inflight)
                self.assertFalse(iot.db.in_transaction)
                reader.rollback();iot._deliver();iot._deliver()
                self.assertEqual(len(calls),1)
                self.assertIsNone(iot.inflight)
                self.assertEqual(iot.db.execute('SELECT state FROM events').fetchone()[0],'played')
            finally:reader.close();iot.close()
