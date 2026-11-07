import importlib.util
import json
import math
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest

from agent_runtime import AgentRuntime
from device_link import DeviceLink
from device_ports import DeviceLinkActionDispatcher
from face_enrollment import FaceEnrollment, default_center_action
from face_registry import FaceRegistry, EnrollmentSample, RegistryError
from final_api import FinalApiRouter
from host_wiring import HostWiring
from trial_pipeline import TrialPipeline


def samples():
    result=[]
    for i,angle in enumerate(('front','left','right','up','down')):
        vector=[0.0]*512; vector[0]=math.sqrt(1-(.01*(i+1))**2);vector[i+1]=.01*(i+1)
        result.append(EnrollmentSample(angle,vector,1000+i))
    return result


class FaceConsoleTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.db=str(Path(self.temp.name)/'faces.db')
        self.registry=FaceRegistry(self.db)
    def tearDown(self):
        self.registry.close();self.temp.cleanup()

    def test_complete_owner_atomic_details_and_duplicate_owner_rejected(self):
        pid=self.registry.enroll_person('Owner',samples(),role='owner',relationship='ignored')
        row=self.registry.management_persons()[0]
        self.assertEqual((row['role'],row['relationship'],row['template_count']),('owner','主人',5))
        self.assertEqual(len(row['angles']),5)
        with self.assertRaises(RegistryError) as caught:
            self.registry.enroll_person('Other',samples(),role='owner')
        self.assertEqual(caught.exception.code,'owner_exists')
        self.assertEqual(self.registry.count_persons(),1)
        self.assertNotIn('vector',json.dumps(row))
        self.assertEqual(pid,row['person_id'])

    def test_incomplete_enrollment_cannot_leave_person_or_details(self):
        with self.assertRaises(RegistryError):
            self.registry.enroll_person('Incomplete',samples()[:1],role='owner')
        self.assertEqual(self.registry.management_persons(),[])
        self.assertEqual(self.registry._conn.execute('SELECT COUNT(*) FROM person_details').fetchone()[0],0)

    def test_edit_cas_preserves_id_role_and_all_template_bytes(self):
        pid=self.registry.enroll_person('Member',samples(),relationship='朋友')
        row=self.registry.management_persons()[0]
        vectors=self.registry._conn.execute('SELECT embedding_id,vector FROM embeddings ORDER BY embedding_id').fetchall()
        changed=self.registry.update_person(pid,'Renamed','家人',row['updated_at'])
        self.assertEqual((changed['person_id'],changed['name'],changed['relationship'],changed['role']),
                         (pid,'Renamed','家人','member'))
        self.assertEqual(vectors,self.registry._conn.execute('SELECT embedding_id,vector FROM embeddings ORDER BY embedding_id').fetchall())
        with self.assertRaises(RegistryError) as caught:
            self.registry.update_person(pid,'Stale','旧',row['updated_at'])
        self.assertEqual(caught.exception.code,'stale_revision')

    def test_owner_edit_cannot_change_role_or_owner_relationship(self):
        pid=self.registry.enroll_person('Owner',samples(),role='owner')
        row=self.registry.management_persons()[0]
        changed=self.registry.update_person(pid,'New owner name','朋友',row['updated_at'])
        self.assertEqual((changed['role'],changed['relationship']),('owner','主人'))

    def test_old_schema_persons_and_vectors_survive_metadata_extension(self):
        self.registry.close()
        with sqlite3.connect(self.db) as db:
            db.execute('DROP TABLE person_details')
            db.execute('INSERT INTO persons VALUES(?,?,?,?)',('legacy','Existing',1000.,1000.))
        db.close()
        self.registry=FaceRegistry(self.db)
        row=self.registry.management_persons()[0]
        self.assertEqual((row['person_id'],row['name'],row['relationship'],row['role']),
                         ('legacy','Existing','未设置','member'))

    def test_fsm_atomic_save_includes_console_metadata(self):
        fsm=FaceEnrollment(self.registry,None,None,None,registration_details={'role':'owner','relationship':'主人'})
        fsm._name='Owner'
        fsm._samples={s.angle:[s] for s in samples()}
        fsm._tick_saving()
        self.assertEqual(self.registry.management_persons()[0]['role'],'owner')

    def test_console_requires_details_and_voice_never_creates_enrollment(self):
        runtime=AgentRuntime()
        wiring=HostWiring(runtime=runtime)
        wiring.set_face_registry(self.registry)
        self.assertEqual(wiring.request_enrollment('decision')['reason'],'console_required')
        self.assertEqual(wiring.request_enrollment('ui')['reason'],'invalid_name')
        self.assertFalse(wiring._on_enroll_decision()['started'])
        self.assertEqual(self.registry.count_persons(),0)

    def test_real_console_start_carries_metadata_and_cancel_is_json_serializable(self):
        received=[]
        def factory(binding,head,voice,source,**kw):
            received.append(kw['registration_details'])
            return FaceEnrollment(self.registry,None,None,None,
                registration_details=kw['registration_details'])
        runtime=AgentRuntime(enrollment_factory=factory)
        runtime.start_session(epoch=1,connection_generation=1)
        wiring=HostWiring(runtime=runtime);wiring.set_face_registry(self.registry)
        result=wiring.request_enrollment('ui',name='Owner',role='owner')
        self.assertTrue(result['started'])
        self.assertEqual(received,[{'name':'Owner','relationship':'主人','role':'owner'}])
        self.assertTrue(runtime.status()['enrollment']['has_name'])
        result=wiring.cancel_enrollment()
        json.dumps(result)
        self.assertEqual(runtime.status()['enrollment_result']['state'],'cancelled')
        self.assertEqual(self.registry.count_persons(),0)

    def test_stale_factory_cannot_attach_to_replacement_session(self):
        runtime=None
        def factory(binding,head,voice,source,**kw):
            runtime.end_session("replaced")
            runtime.start_session(epoch=2,connection_generation=2)
            return FaceEnrollment(self.registry,None,None,None)
        runtime=AgentRuntime(enrollment_factory=factory)
        runtime.start_session(epoch=1,connection_generation=1)
        result=runtime.request_enrollment('ui')
        self.assertFalse(result['started'])
        self.assertEqual(result['reason'],'stale_session')
        self.assertIsNone(runtime.status()['enrollment'])

    def test_routes_have_separate_owner_entry_and_no_role_update(self):
        calls=[]
        class Wiring:
            def request_enrollment(self, source, **kw):
                calls.append((source,kw));return {'started':True}
            def face_persons(self):return {'ok':True,'persons':[]}
        router=FinalApiRouter(wiring=Wiring())
        def post(path,body):return router.handle('POST',path,{},json.dumps(body).encode(),{})
        payload={'source':'ui','name':'Owner','relationship':'主人'}
        self.assertEqual(post('/api/face/enroll/owner',payload)[0],200)
        self.assertEqual(calls[-1][1]['role'],'owner')
        self.assertEqual(post('/api/face/enroll',dict(payload,role='owner'))[0],400)
        self.assertEqual(post('/api/face/enroll',{})[0],400)
        self.assertEqual(post('/api/face/person/update',dict(payload,role='owner'))[0],400)
        self.assertEqual(post('/api/face/enroll/name',{'name':'Speech'})[0],409)

    def test_voice_request_has_fixed_console_instruction_no_cloud_reply_or_motion(self):
        pipeline=TrialPipeline({},action_base_url='http://127.0.0.1:1/v1')
        decision=SimpleNamespace(available=True,face_enroll=True,use_camera=False,
            retrieve_memory=False,memory_attribution=False,end_session=False,as_dict=lambda:{})
        pipeline._decide_turn=lambda *a,**kw:decision
        pipeline.bind_enroll_hook(lambda:{'started':False,'reason':'console_required'})
        def forbidden(*a,**kw):raise AssertionError('ordinary model path used')
        pipeline._cloud_reply=forbidden;pipeline._local_action=forbidden
        result=pipeline.process('开始人脸录入')
        self.assertIn('控制台',result.reply_text)
        self.assertIsNone(result.action)
        self.assertTrue(result.metrics['enrollment_console_required'])

    def test_actual_dispatch_identifier_matches_mcu_charset(self):
        link=DeviceLink()
        link._device.update(connected=True,session_id='s')
        link._diag_connection_generation=1
        dispatcher=DeviceLinkActionDispatcher(link)
        action=default_center_action()|{'request_id':'1234567890abcdef','session_token':'12345678-abcd-efgh',
            'connection_generation':1}
        self.assertIsNotNone(dispatcher.dispatch(action))
        command=link._out.get_nowait()
        self.assertRegex(command['payload']['turn_id'],r'^[A-Za-z0-9_-]{1,64}$')
        self.assertEqual(set(command['payload']['action']['keyframes'][0]['joints']),{'head_lift','head_yaw'})


if __name__=='__main__':unittest.main()
