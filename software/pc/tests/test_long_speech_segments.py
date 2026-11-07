import json
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from device_link import DeviceLink
from device_voice import DeviceVoice, VoiceError, MAX_PCM_BYTES, _empty_metrics
from mimo_api import MiMoError
from voice_limits import MAX_SPEECH_TURN_SECONDS, SpeechDeadlineCancel, split_speech_segments


class BoundedTTS:
    def __init__(self):
        self.inputs = []

    def iter_pcm_chunks(self, text, *, max_output_bytes, chunk_bytes, cancel_event):
        self.inputs.append(text)
        size = len(text) * 10000
        sent = 0
        for _ in range(0, size, chunk_bytes):
            if cancel_event.is_set():
                raise MiMoError('speech task cancelled')
            block = b'\x01\x00' * (min(chunk_bytes, size - sent) // 2)
            sent += len(block)
            if sent > min(MAX_PCM_BYTES, max_output_bytes):
                raise MiMoError('TTS audio exceeded the device size limit')
            yield block


def make_voice(*, fail_stream=None, stop_after=None, reconnect_after=None):
    voice = DeviceVoice.__new__(DeviceVoice)
    voice._lock = threading.RLock()
    voice._closed = threading.Event()
    voice._generation = 7
    voice._state = {'phase': 'synthesizing', 'busy': True, 'metrics': _empty_metrics()}
    voice._device_maybe_busy = False
    voice._active_token = None
    voice._active_link_generation = None
    voice.tts = BoundedTTS()
    voice.cancel = threading.Event()
    voice.streams = []
    voice.cancel_calls = 0
    voice._cancel_stream = lambda *_: setattr(voice, 'cancel_calls', voice.cancel_calls + 1)
    voice.completed = 0
    connection = {'ip': '127.0.0.1', 'token': 'synthetic', 'connection_generation': 3}

    def connected(expected=None):
        if reconnect_after is not None and voice.completed >= reconnect_after:
            raise VoiceError('connection changed')
        return connection

    def request(_connection, existing, method, path, *, body=b'', **_kwargs):
        if path == '/voice/stream/start':
            stream = {'id': f'{len(voice.streams) + 1:032x}', 'bytes': 0, 'chunks': 0, 'ended': False}
            voice.streams.append(stream)
            data = {'ok': True, 'stream_id': stream['id'], 'max_chunk_bytes': 8192, 'next_seq': 0}
        else:
            stream = voice.streams[-1]
            if path.startswith('/voice/stream/chunk?'):
                query = parse_qs(urlsplit(path).query)
                assert query['stream_id'][0] == stream['id']
                assert int(query['seq'][0]) == stream['chunks']
                stream['bytes'] += len(body)
                assert stream['bytes'] <= MAX_PCM_BYTES, 'per-stream firmware bound must remain'
                stream['chunks'] += 1
                data = {'ok': True, 'next_seq': stream['chunks'], 'accepted_bytes': len(body)}
            elif path.startswith('/voice/stream/end?'):
                stream['ended'] = True
                data = {'ok': True, 'phase': 'draining'}
            elif path == '/voice/status':
                played = stream['bytes']
                if stream['ended']:
                    voice.completed += 1
                    if fail_stream == len(voice.streams):
                        played -= 2
                    if stop_after == voice.completed:
                        voice.cancel.set()
                data = {'ok': True, 'stream_id': stream['id'], 'stream_error': None,
                    'busy': not stream['ended'], 'producer_done': stream['ended'],
                    'received_bytes': stream['bytes'], 'played_bytes': played,
                    'received_chunks': stream['chunks'], 'underrun_count': 0,
                    'queue_depth': 0, 'pending_bytes': 0, 'buffered_bytes': 0}
            else:
                raise AssertionError(path)
        return 200, json.dumps(data).encode(), existing

    voice._connection = connected
    voice._stream_http = request
    return voice


class LongSpeechTests(unittest.TestCase):
    def test_long_reply_exceeding_40_seconds_finishes_all_matching_streams(self):
        voice = make_voice()
        text = ('这是合成测试句子。' * 25) + '故事完整结束。'
        voice._stream_play(text, voice.cancel, 7, 3)
        metrics = voice._playback_metrics(7)
        self.assertEqual(''.join(voice.tts.inputs), text)
        self.assertGreater(len(voice.streams), 1)
        self.assertGreater(metrics['sent_audio_bytes'], MAX_PCM_BYTES)
        self.assertEqual(metrics['sent_audio_bytes'], metrics['played_audio_bytes'])
        self.assertEqual(metrics['speech_segments_completed'], len(voice.streams))
        self.assertEqual(voice.cancel_calls, 0)

    def test_partial_second_segment_is_not_complete_and_never_plays_the_third(self):
        voice = make_voice(fail_stream=2)
        with self.assertRaises(VoiceError):
            voice._stream_play('测试完整内容。' * 40, voice.cancel, 7, 3)
        metrics = voice._playback_metrics(7)
        self.assertEqual(len(voice.streams), 2)
        self.assertEqual(metrics['speech_segments_completed'], 1)
        self.assertLess(metrics['played_audio_bytes'], metrics['sent_audio_bytes'])
        self.assertEqual(voice.cancel_calls, 1)

    def test_cancel_or_reconnect_between_parts_never_starts_a_later_stream(self):
        for kwargs in ({'stop_after': 1}, {'reconnect_after': 1}):
            with self.subTest(kwargs=kwargs):
                voice = make_voice(**kwargs)
                with self.assertRaises(VoiceError):
                    voice._stream_play('测试完整内容。' * 40, voice.cancel, 7, 3)
                self.assertEqual(len(voice.streams), 1)

    def test_split_preserves_punctuation_whitespace_and_complete_tail(self):
        for text in ('测试句子。' * 60, 'word ' * 100, '连续文字' * 100, '第一段。\n第二段！ ' * 30):
            parts = split_speech_segments(text)
            self.assertEqual(''.join(parts), text)
            self.assertTrue(all(0 < len(part) <= 80 for part in parts))

    def test_whole_reply_deadline_stops_before_tts_and_wakes_waiter(self):
        voice = make_voice()
        with patch('device_voice.MAX_SPEECH_TURN_SECONDS', 0):
            with self.assertRaises(VoiceError):
                voice._stream_play('测试内容。' * 40, voice.cancel, 7, 3)
        self.assertEqual(voice.tts.inputs, [])
        token = SpeechDeadlineCancel(threading.Event(), time.monotonic() + .03)
        started = time.monotonic()
        self.assertTrue(token.wait(1))
        self.assertLess(time.monotonic() - started, .3)

    def test_long_owner_extension_requires_exact_live_owner_and_cannot_renew_forever(self):
        link = DeviceLink()
        with link._lock:
            link._device.update(connected=True, session_id='s')
            link._diag_connection_generation = 3
        self.assertTrue(link.begin_action_voice_playback('t', 'o', 3))
        self.assertFalse(link.extend_action_voice_playback('wrong', 'o', 3, MAX_SPEECH_TURN_SECONDS))
        self.assertFalse(link.extend_action_voice_playback('t', 'o', 4, MAX_SPEECH_TURN_SECONDS))
        self.assertTrue(link.extend_action_voice_playback('t', 'o', 3, MAX_SPEECH_TURN_SECONDS))
        deadline = link._active_action_voice_playbacks['o']['deadline']
        self.assertTrue(link.extend_action_voice_playback('t', 'o', 3, MAX_SPEECH_TURN_SECONDS))
        self.assertEqual(link._active_action_voice_playbacks['o']['deadline'], deadline)
        link._active_action_voice_playbacks['o']['deadline'] = time.monotonic() - 1
        self.assertFalse(link.extend_action_voice_playback('t', 'o', 3, MAX_SPEECH_TURN_SECONDS))

    def test_extension_error_releases_only_the_owner_already_claimed(self):
        from tests.test_trial_voice_parallel import make_voice as voice_fixture, _Link
        link = _Link()
        voice = voice_fixture(link=link)
        voice._active_turn = 'long-turn'
        def fail_extension(*_args):
            raise RuntimeError('synthetic_extension_failure')
        link.extend_action_voice_playback = fail_extension
        voice.on_runtime_event({'type': 'reply.speech_ready', 'turn_id': 'long-turn',
                                'data': {'reply_text': '测试内容。' * 40}})
        self.assertIsNone(link.owner)
        self.assertTrue(voice._events.empty())
        self.assertFalse(voice._trial_speech_states['long-turn']['owner_ok'])
        self.assertEqual([call[0] for call in link.calls], ['begin', 'end'])


if __name__ == '__main__':
    unittest.main()
