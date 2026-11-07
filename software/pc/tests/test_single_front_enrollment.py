import math
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from face_registry import FaceRegistry, EnrollmentSample, RegistryError
from service import Service

class SingleFrontTests(unittest.TestCase):
    def test_production_factory_and_registry_save_single_front_with_owner_details(self):
        with tempfile.TemporaryDirectory() as tmp:
            registry=FaceRegistry(str(Path(tmp)/'face.db'),required_angles=('front',))
            try:
                factory=Service._build_enrollment_factory(registry)
                fsm=factory(SimpleNamespace(),None,None,None,
                    registration_details={'role':'owner','relationship':'主人'})
                self.assertEqual(fsm._config.poses,('front',))
                fsm.start(session_token='s',connection_generation=1)
                fsm.submit_name('Owner')
                fsm._samples={'front':[EnrollmentSample('front',[1.]+[0.]*511,1000.)]}
                fsm._tick_saving()
                self.assertEqual(fsm.state()['state'],'releasing')
                row=registry.management_persons()[0]
                self.assertEqual(row['template_count'],1)
                self.assertEqual(row['angles'][0]['angle'],'front')
                self.assertEqual(row['role'],'owner')
                with self.assertRaises(RegistryError):registry.enroll_person('Missing',[])
            finally:registry.close()

    def test_old_multiview_templates_survive_single_front_configuration(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=str(Path(tmp)/'face.db');old=FaceRegistry(path)
            samples=[]
            for i,angle in enumerate(('front','left','right','up','down')):
                v=[0.]*512;v[0]=math.sqrt(1-(.01*(i+1))**2);v[i+1]=.01*(i+1)
                samples.append(EnrollmentSample(angle,v,1000.+i))
            pid=old.enroll_person('Existing',samples);old.close()
            new=FaceRegistry(path,required_angles=('front',))
            try:
                self.assertEqual(new.count_embeddings(),5)
                self.assertEqual(new.get_person(pid)['name'],'Existing')
                self.assertEqual(new.match(samples[0].embedding).person_id,pid)
            finally:new.close()

if __name__=='__main__':unittest.main()
