"""One bounded emotion job, independent of foreground reply/voice completion."""
import threading
from agent_decider import AgentDecider, _BoundedDaemonWorker, build_questions
from eye_expressions import select_eye_group

class ParallelEmotion:
    def __init__(self, adapter, policy, clock=None):
        self._decider=AgentDecider(adapter=adapter,policy=policy,clock=clock)
        self._worker=_BoundedDaemonWorker('emotion-selection')
        self._closed=threading.Event()
        self._lock=threading.RLock()
        self._latest=None
        self._questions={'eye_expression':build_questions()['eye_expression']}

    def select(self, token, text, *, cancel_event, emit, is_current, dialogue_context=None):
        with self._lock:
            self._latest=token
            if self._closed.is_set() or cancel_event.is_set() or self._worker.busy:
                emit('eyes.selection', {'status': 'skipped', 'reason': 'busy_or_cancelled'})
                return False
            def run():
                try:
                    result=self._decider.decide(token,text,questions=self._questions,
                        cancel_event=cancel_event,dialogue_context=dialogue_context)
                    if not result.available:
                        if not self._closed.is_set() and not cancel_event.is_set() and self._latest == token and is_current():
                            emit('eyes.selection', {'status': 'unavailable', 'reason': result.reason,
                                'latency_ms': result.latency_ms})
                        return
                    name,confidence,reason=select_eye_group(result.confidence.get('eye_expression'))
                    with self._lock:
                        if (self._closed.is_set() or cancel_event.is_set() or
                                self._latest!=token or not is_current()):return
                        emit('eyes.selected',{'name':name,'confidence':confidence,'source':reason,
                                              'mode':'parallel','latency_ms':result.latency_ms})
                        emit('eyes.selection', {'status': 'selected', 'reason': reason,
                            'name': name, 'latency_ms': result.latency_ms})
                except Exception:
                    if not self._closed.is_set() and not cancel_event.is_set() and self._latest == token and is_current():
                        emit('eyes.selection', {'status': 'failed', 'reason': 'selection_exception'})
                    return
            try:
                self._worker.submit(run)
                return True
            except RuntimeError:
                return False

    def close(self, timeout=.3):
        self._closed.set()
        self._decider.close(timeout=timeout)
        return self._worker.close(timeout)
