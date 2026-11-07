"""User-requested recent 100 dialogues; text and bounded diagnostics only."""
import json
import math
import os
from pathlib import Path
import threading

class ConversationJournal:
    def __init__(self, path=None):
        self.path = Path(path) if path else Path(os.environ['LOCALAPPDATA']) / 'spheribot/diagnostics/conversations-100.json'
        self._lock = threading.RLock()

    def _read(self):
        if not self.path.exists():
            return []
        if self.path.stat().st_size > 8_000_000:
            raise ValueError('conversation_journal_size')
        rows = json.loads(self.path.read_text(encoding='utf-8'))
        if not isinstance(rows, list) or not all(isinstance(r, dict) and isinstance(r.get('turn_id'), str) for r in rows):
            raise ValueError('conversation_journal_invalid')
        return rows[-100:]

    def records(self, limit=100):
        with self._lock:
            return list(reversed(self._read()[-max(1, min(100, int(limit))):]))

    def record(self, row):
        body = row.get('result') or {}
        metrics = {**(row.get('metrics') or {}), **(body.get('metrics') or {})}
        safe_metrics = {k: metrics[k] for k in (
            'conversation_end', 'speech_completed', 'reply_context', 'reply_input',
            'cloud_ms', 'cloud_error_code', 'cloud_format_attempts', 'first_content_ms', 'speech_ready_ms', 'total_ms',
            'emotion_mode', 'eye_expression', 'eye_selection', 'action_status', 'llm_request_id') if k in metrics}
        def duration(value):
            return value if type(value) in (int, float) and math.isfinite(value) and 0 <= value <= 600000 else None
        for key in ('queue_ms', 'vision_wait_ms', 'decision_wait_ms', 'local_action_ms', 'retrieval_ms'):
            value = duration(metrics.get(key))
            if value is not None: safe_metrics[key] = value
        foreground = duration(body.get('latency_ms', metrics.get('pipeline_foreground_ms')))
        if foreground is not None: safe_metrics['pipeline_foreground_ms'] = foreground
        timing = metrics.get('conversation_timing')
        if isinstance(timing, dict):
            safe_timing = {key: duration(timing.get(key)) for key in ('total_ms', 'llm_ms', 'tool_ms', 'other_ms')}
            steps = timing.get('llm_steps')
            safe_timing['llm_steps'] = [
                {'step': item['step'], 'elapsed_ms': duration(item.get('elapsed_ms')), 'ok': item.get('ok') is True}
                for item in (steps[:8] if isinstance(steps, list) else [])
                if isinstance(item, dict) and type(item.get('step')) is int and 1 <= item['step'] <= 8]
            safe_metrics['conversation_timing'] = safe_timing
        # Context receipt may contain display names; retain counters only here.
        if isinstance(safe_metrics.get('reply_context'), dict):
            safe_metrics['reply_context'] = {k: v for k, v in safe_metrics['reply_context'].items()
                if k in ('history_messages', 'history_turns', 'memory_chars', 'presence_chars', 'person_chars', 'scope')}
        tools=metrics.get('agent_tools')
        if isinstance(tools,dict):
            safe_metrics['agent_tools']={'calls':tools.get('calls'),'steps':tools.get('steps'),
                'partial':tools.get('partial') is True,'events':[
                    {'name':str(e.get('name',''))[:64],'status':'error' if e.get('status')=='error' else 'ok',
                     'elapsed_ms':duration(e.get('elapsed_ms')),
                     'step':e.get('step') if type(e.get('step')) is int and 1 <= e['step'] <= 8 else None}
                    for e in tools.get('events',[])[:20] if isinstance(e,dict)]}
        entry = {'turn_id': row['turn_id'], 'created_at': row.get('created_at'),
            'status': row.get('status'), 'source': row.get('_source', 'text'),
            'input_text': str(row.get('text') or '')[:10000],
            'reply_text': str(body.get('reply_text') or '')[:10000], 'metrics': safe_metrics}
        with self._lock:
            rows = [r for r in self._read() if r['turn_id'] != entry['turn_id']]
            rows.append(entry)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix('.tmp')
            tmp.write_text(json.dumps(rows[-100:], ensure_ascii=False, allow_nan=False), encoding='utf-8')
            os.replace(tmp, self.path)
