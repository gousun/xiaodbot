import io
import json
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from assistant_inference import _Gate, completion, read_completion
from agent_decider import AgentDecider, DecisionPolicy, TurnToken
from memory_search_assistant import LocalTypedMemoryAdapter


def stream(value):
    events = [dict(choices=[dict(delta={'content': json.dumps(value)}, finish_reason=None)]),
              dict(choices=[dict(delta={}, finish_reason='stop')])]
    return b''.join(b'data: '+json.dumps(event).encode()+b'\n\n' for event in events)+b'data: [DONE]\n\n'


class PriorityTests(unittest.TestCase):
    def test_waiting_action_preempts_write_and_two_foreground_slots_can_enter(self):
        gate = _Gate()
        write_started = threading.Event()
        foreground = threading.Barrier(2)
        order = []
        def writer():
            with gate.lease(True, None, time.monotonic()+2) as interrupted:
                write_started.set()
                self.assertTrue(interrupted.wait(1))
                order.append('write_yield')
        def action():
            with gate.lease(False, None, time.monotonic()+2):
                order.append('foreground')
                foreground.wait(1)
        with ThreadPoolExecutor(3) as pool:
            w = pool.submit(writer)
            self.assertTrue(write_started.wait(1))
            jobs = [pool.submit(action) for _ in range(2)]
            w.result()
            for job in jobs: job.result()
        self.assertEqual(order[0], 'write_yield')

    def test_cancelled_queue_never_calls_transport(self):
        cancel = threading.Event()
        cancel.set()
        def forbidden(*args, **kwargs): raise AssertionError('request_sent')
        with self.assertRaises(InterruptedError):
            completion(forbidden, 'http://fixture-cancel', {'model':'fixture'},
                       cancel=cancel, deadline=time.monotonic()+1)

    def test_stream_stop_and_usage_preserved_and_truncation_rejected(self):
        result = read_completion(io.BytesIO(stream({'scores':[100]})), None, time.monotonic()+1)
        self.assertEqual(json.loads(result['choices'][0]['message']['content']), {'scores':[100]})
        self.assertEqual(result['choices'][0]['finish_reason'], 'stop')
        with self.assertRaises(ValueError):
            read_completion(io.BytesIO(stream({}).replace(b'data: [DONE]\n\n', b'')), None, time.monotonic()+1)

    def test_real_client_stream_cancel_closes_partial_response_and_background_retries(self):
        started = threading.Event()
        responses = []
        value = {'facts': []}
        class Slow(io.BytesIO):
            def read1(self, size=-1):
                started.set()
                time.sleep(.03)
                return super().read(size)
        def opener(request, **kwargs):
            response = Slow(stream(value)) if not responses else io.BytesIO(stream(value))
            responses.append(response)
            return response
        def writer():
            return completion(opener, 'http://fixture-priority', {'model':'fixture'},
                cancel=None, deadline=time.monotonic()+2, background=True)
        with ThreadPoolExecutor(2) as pool:
            job = pool.submit(writer)
            self.assertTrue(started.wait(1))
            completion(opener, 'http://fixture-priority', {'model':'fixture'},
                cancel=None, deadline=time.monotonic()+1)
            _, metrics = job.result()
        self.assertEqual(metrics['preemptions'], 1)
        self.assertTrue(all(response.closed for response in responses))

    def test_decider_timeout_reaches_transport_worker_and_releases_slot(self):
        stopped = threading.Event()
        class Adapter:
            def decide(self, state, questions, *, images=None, timeout=None, cancel_event=None):
                if cancel_event.wait(1): stopped.set()
                return {}
        decider = AgentDecider(adapter=Adapter(), policy=DecisionPolicy(timeout_sec=.2))
        result = decider.decide(TurnToken(1, 'timeout'), 'test')
        self.assertFalse(result.available)
        self.assertTrue(stopped.wait(.3))
        self.assertTrue(decider.close(.3))

    def test_retrieval_forwards_cancel_and_time_budget_to_local_client(self):
        captured = {}
        cancel = threading.Event()
        class Client:
            def infer(self, task, payload, **kwargs):
                captured.update(kwargs)
                return {'scores':[100], 'categories':[1]}
        adapter = LocalTypedMemoryAdapter(Client)
        before = time.monotonic()
        adapter.decide({'text':'饮料'}, {'relevant_0':{'instructions':{'candidate':'绿茶'}}},
                       cancel_event=cancel, timeout=.3)
        self.assertIs(captured['cancel'], cancel)
        self.assertTrue(before+.29 <= captured['deadline'] <= time.monotonic()+.31)

    def test_passive_retrieval_propagates_turn_cancel_and_does_not_publish_late_context(self):
        from agent_runtime import AgentRuntime
        from types import SimpleNamespace
        from collections import defaultdict
        cancel = threading.Event()
        captured = {}
        class Memory:
            def retrieve(self, *args, **kwargs):
                captured.update(kwargs)
                cancel.set()
                return None
        runtime = AgentRuntime.__new__(AgentRuntime)
        runtime._lock = threading.RLock()
        runtime._binding = SimpleNamespace(token='synthetic')
        runtime._memory = Memory()
        runtime._turn_index = 0
        runtime._counters = defaultdict(int)
        runtime._prepared_retrieval = {'text':'unchanged'}
        result = runtime.prepare_turn_query('饮料', cancel_event=cancel)
        self.assertEqual(result, {'prepared':False,'reason':'cancelled'})
        self.assertIs(captured['cancel_event'],cancel)
        self.assertEqual(runtime._prepared_retrieval, {'text':'unchanged'})


if __name__ == '__main__': unittest.main()
