"""Local background memory decisions over completed, host-attributed voice turns."""
import queue
import re
import threading
import time
from collections import deque
from local_assistant_extensions import LocalAssistant
from memory_search_assistant import CATEGORIES

EXPLICIT = re.compile(r'记住|记下|记一下|更正|纠正|记错|帮我(?:记录|保存)|记录(?:一下)?(?:我|本人)|(?:修改|更新).{0,8}(?:记忆|资料|偏好)')
SCOPE_KEYS = ('person_id', 'session_token', 'voice_epoch', 'connection_generation')


def validated_facts(value, text, known_ids):
    """The model selects durable facts; the host retains literal evidence and IDs."""
    from conversation_agent import _META
    if not isinstance(value, dict) or _META.search(text) or EXPLICIT.search(text):
        return []
    result = []
    facts = value.get('facts')
    if not isinstance(facts, list):
        return []
    for fact in facts[:3]:
        if not isinstance(fact, dict):
            continue
        content, evidence = fact.get('text'), fact.get('evidence')
        kind, replaces = fact.get('kind'), fact.get('replaces', '')
        if (fact.get('persist') is not True or kind not in CATEGORIES
                or fact.get('subject') != 'self'
                or not isinstance(content, str) or not 1 <= len(content) <= 400
                or not isinstance(evidence, str) or not evidence or evidence not in text
                or content not in evidence or content.endswith(('?', '？'))
                or not isinstance(replaces, str) or (replaces and replaces not in known_ids)):
            continue
        result.append({'text': content, 'kind': kind, 'replaces': replaces})
    return result


class AutomaticMemory:
    def __init__(self, pipeline, runtime, scope_runtime, memory):
        self.pipeline, self.runtime, self.scope_runtime, self.memory = pipeline, runtime, scope_runtime, memory
        self.local = LocalAssistant(pipeline.action_base_url, pipeline.action_model_name)
        self.lock = threading.RLock()
        self.queue = queue.Queue(maxsize=8)
        self.rows = deque(maxlen=20)
        self.closed = False
        self.foreground = False
        self.generation = 0
        self.cancel = threading.Event()
        self.last_error = None
        runtime.add_event_listener(self.on_event)
        self.worker = threading.Thread(target=self._run, name='automatic-memory', daemon=True)
        self.worker.start()

    def _scope(self):
        return self.scope_runtime.conversation_tool_scope() if self.scope_runtime else {}

    def on_event(self, event):
        kind = event.get('type')
        if kind in ('stop', 'manual_mode.enter'):
            with self.lock:
                self.generation += 1
                self.cancel.set()
            while not self.queue.empty():
                try:
                    self.queue.get_nowait()
                except queue.Empty:
                    break
            return
        if kind == 'turn.started':
            with self.lock:
                self.foreground = True
                self.cancel.set()
            return
        if kind in ('turn.done', 'turn.cancelled', 'turn.failed', 'turn.error'):
            with self.lock:
                self.foreground = False
        if kind != 'turn.done' or self.closed:
            return
        row = self.runtime.turn_snapshot(event.get('turn_id')) or {}
        text = row.get('text')
        from conversation_agent import _META
        if (row.get('status') != 'done' or row.get('_source') != 'voice'
                or not isinstance(text, str) or not text.strip() or EXPLICIT.search(text)
                or _META.search(text)):
            return
        scope = dict(self._scope())
        if not scope.get('person_id') or not scope.get('session_token'):
            self.last_error = 'confirmed_identity_required'
            return
        try:
            self.queue.put_nowait((dict(row), scope, 0, self.generation))
        except queue.Full:
            self.last_error = 'automatic_memory_queue_full'

    def _run(self):
        while not self.closed:
            try:
                row, scope, retries, generation = self.queue.get(timeout=.2)
            except queue.Empty:
                continue
            while self.foreground and not self.closed:
                time.sleep(.05)
            if self.closed:
                break
            with self.lock:
                cancel = threading.Event()
                self.cancel = cancel
            endpoint = getattr(self.pipeline, '_assistant_endpoint', None)
            revision = endpoint.generation() if endpoint else None
            def guard():
                current = self._scope()
                if (self.closed or self.foreground or cancel.is_set() or generation != self.generation
                        or any(current.get(key) != scope.get(key) for key in SCOPE_KEYS)
                        or (endpoint and revision != endpoint.generation())):
                    raise InterruptedError('automatic_memory_scope_changed')
            started = time.perf_counter()
            try:
                guard()
                known = self.memory.automatic_memory_candidates(scope['person_id'], guard=guard)
                client = endpoint.client() if endpoint else self.local
                value = client.infer('auto_memory', {'current_user': row['text'][:1200], 'known_facts': known}, cancel=cancel)
                guard()
                facts = validated_facts(value, row['text'], {str(item['id']) for item in known})
                receipts = []
                for fact in facts:
                    guard()
                    target = fact['replaces']
                    receipts.append(self.memory.conversation_fact('update' if target else 'remember',
                        person_id=scope['person_id'], person_name=scope.get('person_name') or '',
                        text=fact['text'], memory_id=int(target) if target else None,
                        turn_key=str(row['turn_id']), keywords=fact['text'], guard=guard,
                        classification_hint=fact['kind'], write_origin='automatic'))
                    fact['saved'] = bool(receipts[-1].get('saved'))
                    fact['memory_id'] = receipts[-1].get('memory_id')
                guard()
                with self.lock:
                    self.rows.appendleft({'turn_id': row['turn_id'], 'facts': facts,
                        'saved': bool(receipts) and all(item.get('saved') for item in receipts),
                        'receipts': receipts, 'backend': 'local' if not endpoint else client.profile['provider'],
                        'elapsed_ms': round((time.perf_counter()-started)*1000), 'person_id': scope['person_id']})
                    self.last_error = None
            except InterruptedError:
                # A fresh foreground turn gets priority. Retry the same evidence only
                # in the same identity/session, never in a newly attributed session.
                current = self._scope()
                if (not self.closed and generation == self.generation
                        and all(current.get(key) == scope.get(key) for key in SCOPE_KEYS)):
                    try:
                        self.queue.put_nowait((row, scope, retries+1, generation))
                    except queue.Full:
                        self.last_error = 'automatic_memory_queue_full'
            except Exception:
                self.last_error = 'automatic_memory_inference_unavailable'

    def status(self):
        with self.lock:
            return {'items': list(self.rows), 'error': self.last_error, 'automatic_save': True}

    def close(self):
        self.closed = True
        self.cancel.set()
        self.runtime.remove_event_listener(self.on_event)
        self.worker.join(timeout=2)
