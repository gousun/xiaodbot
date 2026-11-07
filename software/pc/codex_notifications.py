"""Local Codex event spool. No prompts, command bodies or assistant text stored."""
from pathlib import Path
from contextlib import contextmanager
import hashlib
import json
import os
import sqlite3
import threading
import time
from notification_delivery import NotificationDelivery

def default_path():
    return Path(os.environ['LOCALAPPDATA']) / 'spheribot/codex-notifications/events.sqlite'


@contextmanager
def connect(path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=3)
    db.row_factory = sqlite3.Row
    db.execute('CREATE TABLE IF NOT EXISTS events (id TEXT PRIMARY KEY, kind TEXT, created REAL, state TEXT, job TEXT, started REAL, scope TEXT)')
    try:
        with db:
            yield db
    finally:
        db.close()


def enqueue(payload, path=None, now=None):
    event = payload.get('hook_event_name') or payload.get('type')
    kind = {'Stop': 'completion', 'agent-turn-complete': 'completion',
            'PermissionRequest': 'approval', 'approval-requested': 'approval'}.get(event)
    # A worker ending is not completion of the owner's main task.
    if kind is None or payload.get('parent_thread_id') or payload.get('is_subagent'):
        return {'queued': False, 'reason': 'ignored_event'}
    if path is None:
        from integration_features import IntegrationFeatures
        if not IntegrationFeatures().enabled('codex_wake'):
            return {'queued':False,'reason':'feature_disabled'}
    session = payload.get('session_id') or payload.get('thread-id') or payload.get('thread_id')
    turn = payload.get('turn_id') or payload.get('turn-id')
    if not isinstance(session, str) or not session or not isinstance(turn, str) or not turn:
        return {'queued': False, 'reason': 'missing_event_identity'}
    # Hash command data solely to distinguish multiple approvals; never persist it.
    request = (payload.get('tool_use_id') or payload.get('request_id') or
               json.dumps(payload.get('tool_input') or {}, sort_keys=True, ensure_ascii=False)) if kind == 'approval' else ''
    ident = hashlib.sha256(json.dumps([kind, session, turn, request]).encode()).hexdigest()
    scope = hashlib.sha256(json.dumps([session,turn]).encode()).hexdigest()
    stamp = time.time() if now is None else now
    with connect(path or default_path()) as db:
        db.execute('DELETE FROM events WHERE created < ?', (stamp - 7*86400,))
        if kind == 'approval' and db.execute("SELECT 1 FROM events WHERE scope=? AND kind='completion' LIMIT 1", (scope,)).fetchone():
            return {'queued':False,'reason':'turn_already_finished'}
        if kind == 'completion':
            db.execute("UPDATE events SET state='superseded' WHERE scope=? AND kind='approval' AND state='pending'", (scope,))
        result = db.execute('INSERT OR IGNORE INTO events VALUES(?,?,?,\'pending\',NULL,NULL,?)', (ident, kind, stamp, scope))
        return {'queued': result.rowcount == 1, 'id': ident, 'kind': kind}


class CodexNotifications:
    def __init__(self, voice, path=None, *, controller=None, now=time.time, delivery=None, features=None):
        self.voice, self.path = voice, Path(path or default_path())
        self.delivery = delivery or NotificationDelivery(voice, controller=controller)
        self.now = now
        self.features = features
        self.stop = threading.Event()
        self.thread = None
        with connect(self.path) as db:
            # A process crash during playback cannot prove whether it was heard.
            db.execute("UPDATE events SET state='uncertain' WHERE state='delivering'")

    @property
    def controller(self):
        return self.delivery.controller

    @controller.setter
    def controller(self, value):
        self.delivery.controller = value

    def status(self):
        with connect(self.path) as db:
            return {'counts': {r['state']: r['n'] for r in db.execute('SELECT state, COUNT(*) AS n FROM events GROUP BY state')},
                    'recent': [dict(r) for r in db.execute('SELECT kind,state,created FROM events ORDER BY created DESC LIMIT 10')]}

    def tick(self):
        with connect(self.path) as db:
            stamp = self.now()
            db.execute("UPDATE events SET state='expired' WHERE state='pending' AND created < ?", (stamp-1800,))
            db.execute("UPDATE events SET state='expired' WHERE state='pending' AND kind='approval' AND created < ?", (stamp-300,))
            row = db.execute("SELECT * FROM events WHERE state='delivering' ORDER BY created LIMIT 1").fetchone()
            if row:
                terminal = self.delivery.poll(row['job'])
                if terminal or stamp-row['started'] > 120:
                    db.execute('UPDATE events SET state=? WHERE id=?', (terminal or 'uncertain', row['id']))
                    db.commit()
                    self.delivery.release(row['job'])
                return
            row = db.execute("SELECT * FROM events WHERE state='pending' ORDER BY CASE kind WHEN 'approval' THEN 0 ELSE 1 END,created LIMIT 1").fetchone()
            if not row:
                return
            if self.features is not None and not self.features.enabled('codex_wake'):
                db.execute("UPDATE events SET state='disabled' WHERE state='pending'")
                return
            job = self.delivery.submit_event({'source':'codex','kind':row['kind'],
                'event_id':row['id'],'created':row['created']}, activity_id='codex-'+row['id'])
            if job is None:
                return
            db.execute("UPDATE events SET state='delivering',job=?,started=? WHERE id=? AND state='pending'", (job, stamp, row['id']))

    def discard_pending(self):
        with connect(self.path) as db:
            db.execute("UPDATE events SET state='disabled' WHERE state='pending'")

    def start(self):
        if self.thread:
            return
        self.thread = threading.Thread(target=self._run, name='codex-notifications', daemon=True)
        self.thread.start()

    def _run(self):
        while not self.stop.wait(1):
            try:
                self.tick()
            except Exception:
                # Retry busy/temporarily unavailable local I/O on the next tick.
                pass

    def close(self):
        self.stop.set()
        if self.thread:
            self.thread.join(timeout=4)
