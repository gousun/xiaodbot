"""Shared endpoint scheduling and cancellable OpenAI-compatible response reads."""
from contextlib import contextmanager
import json
import threading
import time
from urllib.request import Request


class _Gate:
    def __init__(self):
        self.condition = threading.Condition()
        self.active = 0
        self.waiting = 0
        self.background = None

    @contextmanager
    def lease(self, background, cancel, deadline):
        interrupted = threading.Event()
        with self.condition:
            if not background:
                self.waiting += 1
                if self.background is not None:
                    self.background.set()
            try:
                while True:
                    check(cancel, deadline)
                    if (not self.active and not self.waiting if background else
                            self.active < 2 and self.background is None):
                        break
                    self.condition.wait(.025)
                self.active += 1
                if background:
                    self.background = interrupted
            finally:
                if not background:
                    self.waiting -= 1
                self.condition.notify_all()
        try:
            yield interrupted
        finally:
            with self.condition:
                self.active -= 1
                if background:
                    self.background = None
                self.condition.notify_all()


_gates = {}
_lock = threading.Lock()


def gate(endpoint, model):
    # Clients are disposable, but all tasks using an endpoint share its slots.
    key = (endpoint.rstrip('/').replace('://localhost:', '://127.0.0.1:'), model)
    with _lock:
        return _gates.setdefault(key, _Gate())


def check(cancel, deadline):
    if cancel is not None and cancel.is_set():
        raise InterruptedError('cancelled')
    if time.monotonic() >= deadline:
        raise TimeoutError('assistant_inference_timeout')


def completion(opener, endpoint, body, *, cancel, deadline, background=False):
    """Close partial streams on cancellation/preemption; retry only background work.

    Foreground errors are never retried. A preempted background proposal has no
    commit/side effects and may resume from its original evidence when idle.
    """
    started = time.perf_counter()
    waiting = 0.
    preemptions = 0
    while True:
        queued = time.perf_counter()
        with gate(endpoint, body['model']).lease(background, cancel, deadline) as interrupted:
            waiting += time.perf_counter()-queued
            class Combined:
                def is_set(self):
                    return interrupted.is_set() or cancel is not None and cancel.is_set()
            combined = Combined()
            try:
                check(combined, deadline)
                outgoing = {**body, 'stream': True, 'stream_options': {'include_usage': True}}
                request = Request(endpoint+'/chat/completions',
                    data=json.dumps(outgoing, ensure_ascii=False).encode('utf-8'),
                    headers={'Content-Type': 'application/json'}, method='POST')
                with opener(request, timeout=max(.001, min(15, deadline-time.monotonic()))) as response:
                    data = read_completion(response, combined, deadline)
                check(combined, deadline)
                return data, {'queue_ms': round(waiting*1000, 2), 'preemptions': preemptions,
                    'elapsed_ms': round((time.perf_counter()-started)*1000, 2)}
            except InterruptedError:
                check(cancel, deadline)
                if not background or not interrupted.is_set():
                    raise
                preemptions += 1


def read_completion(response, cancel, deadline):
    """Bound network bytes and require the model's explicit stop marker."""
    buffer = bytearray()
    parts = []
    finish = None
    usage = None
    total = 0
    streaming = None
    read = getattr(response, 'read1', None) or response.read
    while True:
        check(cancel, deadline)
        sock = getattr(getattr(getattr(response, 'fp', None), 'raw', None), '_sock', None)
        if sock is not None:
            sock.settimeout(max(.001, min(1., deadline-time.monotonic())))
        block = read(4096)
        check(cancel, deadline)
        if not block:
            break
        total += len(block)
        # SSE has considerable per-token metadata; retain a strict wire bound.
        if total > 1048576:
            raise ValueError('local_response_too_large')
        buffer.extend(block)
        if streaming is None and buffer.strip():
            streaming = not buffer.lstrip().startswith(b'{')
        if streaming:
            while b'\n' in buffer:
                line, _, tail = buffer.partition(b'\n')
                buffer = bytearray(tail)
                if not line.startswith(b'data:'):
                    continue
                payload = line[5:].strip()
                if payload == b'[DONE]':
                    return {'choices': [{'finish_reason': finish, 'message': {'content': ''.join(parts)}}], 'usage': usage}
                event = json.loads(payload)
                if event.get('error'):
                    raise ValueError('local_stream_error')
                usage = event.get('usage') or usage
                choices = event.get('choices') or []
                if choices:
                    choice = choices[0]
                    parts.append(choice.get('delta', {}).get('content') or '')
                    finish = choice.get('finish_reason') or finish
        elif len(buffer) > 131072:
            raise ValueError('local_response_too_large')
    if streaming:
        raise ValueError('local_response_incomplete')
    return json.loads(buffer)
