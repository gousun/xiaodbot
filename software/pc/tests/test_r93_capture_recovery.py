import http.client
import json
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import parse_qs,urlsplit
from device_voice import DeviceVoice,VoiceError,_CaptureTransportError
from device_link import DeviceLink
import test_r62_empty_asr_resume as empty_asr


class CaptureRecoveryTests(unittest.TestCase):
    def setUp(self):
        empty_asr.EmptyAsrTests.setUp(self)
        self.voice._device_json_on=Mock(return_value={'ok':True,'busy':False})
        self.voice._voice_turn=Mock(return_value=False)

    def fail_capture(self,task):
        self.voice._session.begin_capture();self.voice._session.begin_turn()
        task['capture']={'capture_id':'failed','capture_bytes':20,'capture_chunks':1,'phase':'failed'}
        raise _CaptureTransportError('device auto capture failed: TimeoutError')

    def test_timeout_reopens_capture_without_asr_or_idle_deadline_extension(self):
        calls=[];deadline=self.voice._session._idle_deadline
        def capture(*args):
            calls.append(self.voice._session.status())
            if len(calls)==1:self.fail_capture(args[-1])
            self.assertFalse(calls[-1]['turn_active'])
            self.assertEqual(self.voice._session._idle_deadline,deadline)
            self.voice._session.invalidate('test_finished');return None
        self.voice._capture_auto_transcribing=capture
        self.voice._do_task(self.task)
        self.assertEqual(len(calls),2);self.assertTrue(calls[-1]['active'])
        self.voice._voice_turn.assert_not_called();self.voice.runtime.submit.assert_not_called()
        self.assertTrue(any(row.get('recoverable') and row.get('capture_reason')=='transport_retry' for row in self.voice.status()['voice']['history']))

    def test_busy_cleanup_is_polled_before_retry(self):
        self.voice._device_json_on.side_effect=[{'ok':True},{'busy':True},{'busy':False}]
        self.assertTrue(self.voice._recover_capture_transport(self.task,self.link.generation,self.task['session_epoch']))
        self.assertEqual(self.voice._device_json_on.call_count,3)

    def test_cannot_confirm_stop_does_not_restart_capture(self):
        self.voice._device_json_on.side_effect=VoiceError('unavailable')
        self.voice._capture_auto_transcribing=Mock(side_effect=lambda *args:self.fail_capture(args[-1]))
        self.voice._do_task(self.task)
        self.voice._capture_auto_transcribing.assert_called_once()
        self.assertFalse(self.voice._session.status()['active'])

    def test_user_cancel_never_restarts_or_sends_cleanup_to_new_work(self):
        self.task['cancel'].set()
        self.assertFalse(self.voice._recover_capture_transport(self.task,self.link.generation,self.task['session_epoch']))
        self.voice._device_json_on.assert_not_called()

    def test_changed_connection_never_receives_old_capture_cleanup(self):
        generation=self.link.generation;self.link.generation+=1
        self.assertFalse(self.voice._recover_capture_transport(self.task,generation,self.task['session_epoch']))
        self.voice._device_json_on.assert_not_called()

    def test_new_session_is_not_resumed_by_old_recovery(self):
        self.voice._session.activate()
        self.assertFalse(self.voice._recover_capture_transport(self.task,self.link.generation,self.task['session_epoch']))
        self.voice._device_json_on.assert_not_called()

    def test_connection_replacement_during_stop_prevents_status_on_new_link(self):
        generation=self.link.generation
        def stop(*args,**kwargs):self.link.generation+=1;return {'ok':True}
        self.voice._device_json_on.side_effect=stop
        self.assertFalse(self.voice._recover_capture_transport(self.task,generation,self.task['session_epoch']))
        self.voice._device_json_on.assert_called_once()
        self.assertEqual(self.voice._device_json_on.call_args.args[0]['connection_generation'],generation)

    def test_protocol_failure_remains_a_hard_failure(self):
        self.voice._capture_auto_transcribing=Mock(side_effect=VoiceError('device auto capture identity is invalid'))
        self.voice._do_task(self.task)
        self.voice._capture_auto_transcribing.assert_called_once()
        self.voice._device_json_on.assert_not_called()
        self.assertFalse(self.voice._session.status()['active'])

    def playback_failure(self):
        error=VoiceError('device voice request failed: TimeoutError')
        error.operation='chunk';error.transport_retryable=True
        self.voice._active_turn='failed-turn'
        return error

    def test_playback_timeout_resumes_listening_without_replaying_turn_or_tools(self):
        error=self.playback_failure();deadline=self.voice._session._idle_deadline
        self.voice._voice_turn.side_effect=error
        calls=[]
        def capture(*args):
            calls.append(self.voice._session.status())
            if len(calls)==1:return b'\0\0'
            self.assertEqual(self.voice._session._idle_deadline,deadline)
            self.voice._session.invalidate('test_finished');return None
        self.voice._capture_auto_transcribing=capture;self.voice._do_task(self.task)
        self.assertEqual(len(calls),2);self.assertTrue(calls[1]['active'])
        self.voice._voice_turn.assert_called_once();self.voice.runtime.submit.assert_not_called()
        self.voice.runtime.cancel.assert_called_once_with('failed-turn')
        self.assertTrue(any(h.get('capture_reason')=='playback_transport_retry' and h.get('playback_complete')is False for h in self.voice.status()['voice']['history']))

    def test_unconfirmed_playback_cleanup_does_not_resume(self):
        self.voice._voice_turn.side_effect=self.playback_failure()
        self.voice._device_json_on.side_effect=VoiceError('unavailable')
        self.voice._capture_auto_transcribing=Mock(return_value=b'\0\0')
        self.voice._do_task(self.task)
        self.voice._capture_auto_transcribing.assert_called_once()
        self.assertFalse(self.voice._session.status()['active'])

    def test_invalid_playback_ack_is_not_treated_as_a_transport_retry(self):
        self.voice._voice_turn.side_effect=VoiceError('device audio stream acknowledgement failed')
        self.voice._capture_auto_transcribing=Mock(return_value=b'\0\0')
        self.voice._do_task(self.task)
        self.voice._capture_auto_transcribing.assert_called_once()
        self.voice._device_json_on.assert_not_called()


class CaptureReadTimeoutTests(unittest.TestCase):
    def test_valid_chunked_capture_survives_gap_longer_than_three_seconds(self):
        capture_id=[]
        class Handler(BaseHTTPRequestHandler):
            protocol_version='HTTP/1.1'
            def do_POST(self):
                ident=parse_qs(urlsplit(self.path).query)['capture_id'][0];capture_id.append(ident)
                self.send_response(200)
                for key,value in [('Content-Type','application/octet-stream'),('Transfer-Encoding','chunked'),('Connection','close'),('X-Voice-Capture-Id',ident),('X-Voice-Capture-Mode','auto'),('X-Audio-Rate','16000'),('X-Audio-Channels','1')]:self.send_header(key,value)
                self.end_headers();self.wfile.write(b'2\r\n\x00\x00\r\n');self.wfile.flush()
                time.sleep(3.3)
                try:self.wfile.write(b'2\r\n\x00\x00\r\n0\r\n\r\n');self.wfile.flush()
                except OSError:pass
            def log_message(self,*args):pass
        server=ThreadingHTTPServer(('127.0.0.1',0),Handler);server.daemon_threads=True
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        voice=DeviceVoice.__new__(DeviceVoice);voice._config={};voice._lock=threading.RLock();voice._generation=1
        from voice_session import VoiceSession
        voice._session=VoiceSession(mode='continuous',capture_window_seconds=15);epoch=voice._session.activate()
        voice._endpoint_detector=None;voice._onset_event=threading.Event();voice._device_maybe_busy=False
        voice._connection=lambda *args,**kwargs:{'ip':'127.0.0.1','token':'fixture','connection_generation':1}
        voice._update_metrics=Mock();voice._history_event=Mock();voice._cancel_stream=Mock()
        voice._device_json_on=lambda *a,**kw:{'capture_id':capture_id[-1],'phase':'done','reason':'no_speech','captured_bytes':4}
        task={};real_connection=http.client.HTTPConnection
        try:
            with patch('device_voice.http.client.HTTPConnection',side_effect=lambda host,port,**kw:real_connection(host,server.server_port,**kw)):
                self.assertIsNone(voice._capture_auto(threading.Event(),1,1,epoch,task))
            self.assertEqual(task['capture']['capture_bytes'],4)
            self.assertTrue(voice._session.is_current(epoch))
            voice._cancel_stream.assert_not_called()
        finally:server.shutdown();server.server_close();thread.join(2)


class PlaybackCompletionTimeoutTests(unittest.TestCase):
    def test_delayed_end_and_status_still_require_exact_playback_confirmation(self):
        import test_device_voice_http_transport as transport
        fixture=transport.DeviceVoiceHTTPTransportTests()
        fixture.setUp()
        handler=fixture.server.RequestHandlerClass
        original_post,original_get=handler.do_POST,handler.do_GET
        def delayed_post(request):
            if request.path.startswith('/voice/stream/end?'):time.sleep(2.3)
            original_post(request)
        def delayed_get(request):
            if fixture.server.ended:time.sleep(2.3)
            original_get(request)
        handler.do_POST,handler.do_GET=delayed_post,delayed_get
        voice=DeviceVoice.__new__(DeviceVoice)
        voice._lock=threading.RLock();voice._generation=7;voice._closed=threading.Event()
        from device_voice import _empty_metrics
        voice._state={'phase':'synthesizing','busy':True,'metrics':_empty_metrics()}
        voice.tts=transport._OneChunkTTS();voice._connection=lambda *args,**kwargs:fixture.connection
        voice._cancel_stream=Mock();fixture.server.playback=True
        try:
            with patch('device_voice.http.client.HTTPConnection',fixture._local_connection_factory()):
                voice._stream_play('test',threading.Event(),7,3)
            self.assertEqual(voice._playback_metrics(7)['played_audio_bytes'],64)
            voice._cancel_stream.assert_not_called()
        finally:fixture.tearDown()


class LostPlaybackAckTests(unittest.TestCase):
    def test_real_connection_closed_after_accepting_body_is_not_replayed(self):
        import test_device_voice_http_transport as transport
        fixture=transport.DeviceVoiceHTTPTransportTests();fixture.setUp()
        handler=fixture.server.RequestHandlerClass;original=handler.do_POST
        def lose_ack(request):
            if request.path.startswith('/voice/stream/chunk?'):
                body=request.rfile.read(int(request.headers['Content-Length']))
                fixture.server.received_bytes+=len(body);fixture.server.received_chunks+=1
                request.close_connection=True
                return
            original(request)
        handler.do_POST=lose_ack;fixture.server.playback=True
        voice=DeviceVoice.__new__(DeviceVoice);voice._generation=7;voice._closed=threading.Event();voice._lock=threading.RLock()
        from device_voice import _empty_metrics
        voice._state={'phase':'synthesizing','busy':True,'metrics':_empty_metrics()}
        voice.tts=transport._OneChunkTTS();voice._connection=lambda *a,**kw:fixture.connection;voice._cancel_stream=Mock()
        try:
            with patch('device_voice.http.client.HTTPConnection',fixture._local_connection_factory()):
                voice._stream_play('test',threading.Event(),7,3)
            self.assertEqual(fixture.server.received_chunks,1)
            self.assertEqual(voice._playback_metrics(7)['played_audio_bytes'],64)
            self.assertEqual(voice._playback_metrics(7)['chunk_ack_reconciled_count'],1)
            voice._cancel_stream.assert_not_called()
        finally:fixture.tearDown()

    def test_status_proof_rejects_mismatch_error_cancel_and_replaced_owner(self):
        voice=DeviceVoice.__new__(DeviceVoice);voice._generation=1;voice._connection=Mock(return_value={'token':'test'})
        good={'ok':True,'stream_id':'a','busy':True,'producer_done':False,'stream_error':None,'received_bytes':64,'received_chunks':1}
        def check(status,cancel=None,request=None):
            return voice._reconcile_stream_chunk(request or (lambda *a,**kw:(200,json.dumps(status).encode())),{'token':'test'},'a',64,1,cancel or threading.Event(),1,3,time.monotonic()+8)
        self.assertTrue(check(good))
        for replacement in ({'stream_id':'old'},{'received_bytes':62},{'received_chunks':2},{'received_chunks':True},{'stream_error':'chunk_receive'},{'busy':False},{'producer_done':True}):
            with self.subTest(replacement=replacement):self.assertFalse(check(dict(good,**replacement)))
        cancel=threading.Event();cancel.set();request=Mock()
        self.assertFalse(check(good,cancel,request));request.assert_not_called()
        def replace(*args,**kwargs):
            voice._generation=2;return 200,json.dumps(good).encode()
        self.assertFalse(check(good,request=replace))
        voice._generation=1;voice._connection.side_effect=VoiceError('device session changed')
        self.assertFalse(check(good))


class DeviceStatusWatchdogTests(unittest.TestCase):
    def tick(self,link,age):
        with link._lock:
            link._device.update(connected=True,last_seen=100-age)
            link._manual.update(enabled=True,armed=True,arm_pending=False)
            link._lease_last=99
        with patch.object(link,'_closed',SimpleNamespace(wait=Mock(side_effect=[False,True]))),patch('device_link.time.monotonic',return_value=100):
            link._watchdog()

    def test_short_status_gap_keeps_link_but_manual_lease_still_stops_motion(self):
        link=DeviceLink();link.close()
        self.tick(link,3)
        self.assertTrue(link._device['connected'])
        self.assertFalse(link._manual['armed'])
        self.assertEqual(link._manual['reason'],'lease_timeout')
        self.assertEqual(link.lease_sec,.3)

    def test_six_second_status_gap_still_closes_stale_link(self):
        link=DeviceLink();link.close();self.tick(link,7)
        self.assertFalse(link._device['connected'])
        self.assertEqual(link._diag_device_watchdog_count,1)

    def test_explicit_shorter_timeout_is_honored(self):
        link=DeviceLink(device_timeout_ms=2000);link.close();self.tick(link,3)
        self.assertFalse(link._device['connected'])


if __name__=='__main__':unittest.main()
