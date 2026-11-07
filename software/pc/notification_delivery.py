"""One serial speech adapter for reminders and local application notifications.

Storage, due dates, expiry and deduplication remain owned by their source.
DeviceVoice owns admission, playback, session identity and user-turn priority.
"""
import threading
import time


class NotificationDelivery:
    def __init__(self, voice, *, controller=None, clock=time.monotonic, features=None):
        self.voice = voice
        self.controller = controller
        self.clock = clock
        self._inflight = None
        self._lock = threading.RLock()
        self.features = features

    def submit(self, text, *, activity_id):
        """Return an accepted job reference, or None to defer without side effects."""
        with self._lock:
            if self._inflight is not None:
                return None
            if self.voice is None:
                return None
            if self.controller is not None and self.controller.status().get('active'):
                return None
            link = getattr(self.voice, 'link', None)
            if link is not None and not link.status().get('device', {}).get('connected'):
                return None
            state = self.voice.status()['voice']
            # Listening is busy too: a live session must use its serial owner.
            if state.get('session', {}).get('active'):
                accepted, _ = self.voice.request_proactive_speech(text,
                    session_epoch=self.voice.current_session_epoch(), activity_id=activity_id)
                job = 'activity:'+activity_id if accepted else None
                if job is not None:
                    self._inflight = (job, self.clock())
                return job
            if state.get('busy'):
                return None
            code, result = self.voice.speak(text)
            job = result['job_id'] if code == 202 else None
            if job is not None:
                self._inflight = (job, self.clock())
            return job

    def release(self, job):
        """Forget only the specified owner after terminal/uncertain persistence."""
        with self._lock:
            if self._inflight is not None and self._inflight[0] == job:
                self._inflight = None

    def submit_event(self, event, *, activity_id):
        """Wake and enqueue a normal cloud conversation turn, without fixed TTS."""
        with self._lock:
            feature={'codex':'codex_wake','iot':'iot_devices'}.get(event.get('source'))
            if self.features is not None and feature and not self.features.enabled(feature):
                return None
            if self._inflight is not None or self.voice is None:
                return None
            if self.controller is not None and self.controller.status().get('active'):
                return None
            state = self.voice.status()['voice']
            if state.get('busy') and not state.get('session', {}).get('active'):
                return None
            accepted, _ = self.voice.request_notification_turn(event, activity_id=activity_id)
            if not accepted:
                return None
            job = 'event:' + activity_id
            self._inflight = (job, self.clock())
            return job

    def poll(self, job):
        """None means pending; terminal states require the matching playback job."""
        with self._lock:
            if self._inflight is not None and self._inflight[0] == job and self.clock()-self._inflight[1] > 120:
                terminal = 'uncertain'
            elif job.startswith('event:'):
                terminal = self.voice.notification_result(job[len('event:'):])
            elif job.startswith('activity:'):
                activity_id = job[len('activity:'):]
                records = self.voice.runtime.console_activities(100)
                record = next((r for r in records if r.get('activity_id') == activity_id), {})
                status = record.get('status')
                terminal = 'played' if status == 'played' else 'failed' if status in ('failed', 'dropped') else None
            else:
                state = self.voice.status()['voice']
                terminal = None if state.get('busy') else 'played' if state.get('phase') == 'done' and state.get('job_id') == job else 'uncertain'
            if terminal:
                self.release(job)
            return terminal

    def wake_after_playback(self, job, *, request_id):
        """Call only after persisting played; do not manufacture a camera lease."""
        if job.startswith(('activity:', 'event:')):
            return
        with self._lock:
            link = getattr(self.voice, 'link', None)
            reader = getattr(link, 'ota_connection', None)
            connection = reader() if callable(reader) else None
            if isinstance(connection, dict):
                self.voice.on_device_request(request_id, 'wake',
                    session_id=connection.get('token'),
                    connection_generation=connection.get('connection_generation'))
