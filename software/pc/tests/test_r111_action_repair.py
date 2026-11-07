import io
import json
import threading
import time
import unittest
from local_assistant_extensions import LocalAssistant


INVALID = {'expression':'neutral','action':{'posture':'auto','duration_ms':3000,
    'joints':{},'tracks':{'turn':[[0,0],[1500,.4],[3000,.4],[3000,0]]}}}
VALID = {'expression':'curious','action':None}


class ActionRepairTests(unittest.TestCase):
    def assistant(self, values, cancel=None):
        sent=[]
        def opener(request, **kwargs):
            sent.append(json.loads(request.data))
            value=values[min(len(sent)-1,len(values)-1)]
            if cancel is not None:cancel.set()
            return io.BytesIO(json.dumps({'choices':[{'finish_reason':'stop',
                'message':{'content':json.dumps(value)}}]}).encode())
        return LocalAssistant(opener=opener),sent

    def test_invalid_times_repaired_by_model_without_modifying_original(self):
        client,sent=self.assistant([INVALID,VALID])
        result=client.infer('emotion',{'current_user':'你会投篮吗？'})
        self.assertEqual(result,VALID)
        self.assertEqual(len(sent),2)
        prior=json.loads(sent[1]['messages'][-1]['content'])
        self.assertNotIn('rejected_candidate',prior)
        self.assertFalse(prior['previous_attempt_executed'])
        self.assertEqual(INVALID['action']['tracks']['turn'][-2:],[[3000,.4],[3000,0]])
        self.assertEqual(prior['current_user'],'你会投篮吗？')
        self.assertEqual(sum(m['role']=='system' for m in sent[1]['messages']),1)
        self.assertEqual(client.last_metrics['inference_attempts'],2)
        self.assertEqual(client.last_metrics['repair_reason'],'compact_action_time_invalid')

    def test_repeated_bad_action_still_rejected_after_one_correction(self):
        client,sent=self.assistant([INVALID])
        with self.assertRaisesRegex(ValueError,'compact_action_time_invalid'):
            client.infer('emotion',{'current_user':'做个动作'})
        self.assertEqual(len(sent),2)

    def test_insufficient_original_budget_never_adds_another_request(self):
        client,sent=self.assistant([INVALID,VALID])
        with self.assertRaises(ValueError):
            client.infer('emotion',{'current_user':'做个动作'},deadline=time.monotonic()+.5)
        self.assertEqual(len(sent),1)

    def test_cancel_after_first_request_prevents_correction(self):
        cancel=threading.Event()
        client,sent=self.assistant([INVALID,VALID],cancel)
        with self.assertRaises(InterruptedError):
            client.infer('emotion',{'current_user':'做个动作'},cancel=cancel)
        self.assertEqual(len(sent),1)

    def test_valid_first_plan_is_not_retried(self):
        client,sent=self.assistant([VALID])
        self.assertEqual(client.infer('emotion',{'current_user':'你好'}),VALID)
        self.assertEqual(len(sent),1)


if __name__=='__main__':unittest.main()
