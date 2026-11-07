import unittest
from face_presence import FacePresence, FaceObservation, FrameObservation


class SingleFrameTests(unittest.TestCase):
    def setUp(self):
        self.now = 1000.0
        self.presence = FacePresence(now_fn=lambda: self.now)
        self.presence.start_session('current', 7)

    def submit(self, seq=1, person='person-a', quality=True, token='current', generation=7, at=1000.0):
        faces = () if person == '' else (FaceObservation(person, 'Synthetic', quality),)
        return self.presence.submit(FrameObservation(seq, at, generation, faces), token)

    def test_first_frame_confirms_and_never_assigns_speaker(self):
        state = self.submit()['state']
        self.assertEqual(state['stage'], 'confirmed')
        self.assertEqual(state['counts']['stable_frames'], 1)
        context = self.presence.snapshot_context('current')['context']
        self.assertEqual(context['confirmed_person_ids'], ['person-a'])
        self.assertEqual(context['speaker'], 'unknown')

    def test_changed_identity_confirms_on_first_new_frame(self):
        self.submit()
        self.submit(2, person='person-b')
        self.assertEqual(self.presence.snapshot_context('current')['context']['confirmed_person_ids'], ['person-b'])

    def test_invalid_frames_cannot_confirm(self):
        for kwargs in ({'token':'old'}, {'generation':6}, {'at':990.0}, {'at':1002.0}, {'quality':False}, {'person':None}, {'person':''}):
            with self.subTest(kwargs=kwargs):
                self.presence.start_session('current', 7)
                self.submit(**kwargs)
                self.assertEqual(self.presence.snapshot_context('current')['context']['confirmed_person_ids'], [])

    def test_duplicate_frame_cannot_replace_identity(self):
        self.submit()
        result = self.submit(person='person-b')
        self.assertEqual(result['dropped'], 'sequence_regressed')
        self.assertEqual(self.presence.snapshot_context('current')['context']['confirmed_person_ids'], ['person-a'])

    def test_unknown_and_absence_revoke(self):
        for person in (None, ''):
            self.presence.start_session('current', 7)
            self.submit()
            self.submit(2, person=person)
            self.assertEqual(self.presence.snapshot_context('current')['context']['confirmed_person_ids'], [])

    def test_timeout_and_session_end_revoke(self):
        self.submit()
        self.now += 3.1
        self.assertEqual(self.presence.snapshot_context('current')['context']['confirmed_person_ids'], [])
        self.presence.end_session('current')
        self.assertEqual(self.presence.snapshot_context('current')['status'], 'no_session')
