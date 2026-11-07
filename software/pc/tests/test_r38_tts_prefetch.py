import threading,time,unittest
from unittest.mock import Mock
from ark_voice import ArkTTS,ArkVoiceError

class PrefetchTests(unittest.TestCase):
    def test_provider_drains_while_playback_consumer_is_paused(self):
        tts=ArkTTS('synthetic');drained=threading.Event()
        def network(*args,**kwargs):
            for i in range(30):yield bytes([i])*4096
            drained.set()
        tts._iter_pcm_network=network
        source=tts.iter_pcm_chunks('合成文本')
        first=next(source)
        self.assertTrue(drained.wait(.5),'device backpressure must not hold the provider read open')
        self.assertEqual(first+b''.join(source),b''.join(bytes([i])*4096 for i in range(30)))

    def test_consumer_cancellation_stops_full_queue_reader(self):
        tts=ArkTTS('synthetic');cancel=threading.Event();stopped=threading.Event()
        def network(*args,**kwargs):
            try:
                for _ in range(1000):yield bytes(2)
            finally:stopped.set()
        tts._iter_pcm_network=network
        source=tts.iter_pcm_chunks('合成文本',cancel_event=cancel);next(source);cancel.set()
        with self.assertRaisesRegex(ArkVoiceError,'cancelled'):next(source)
        self.assertTrue(stopped.wait(.5))

    def test_provider_failure_is_not_silently_treated_as_eof(self):
        tts=ArkTTS('synthetic')
        def network(*args,**kwargs):
            yield bytes(20)
            raise ArkVoiceError('TTS incomplete audio')
        tts._iter_pcm_network=network
        with self.assertRaisesRegex(ArkVoiceError,'incomplete'):list(tts.iter_pcm_chunks('合成文本'))

    def test_slow_reader_does_not_accumulate_another_network_thread(self):
        tts=ArkTTS('synthetic');release=threading.Event();entered=threading.Event()
        def network(*args,**kwargs):
            yield bytes(20);entered.set();release.wait(2)
        tts._iter_pcm_network=network
        source=tts.iter_pcm_chunks('合成文本');next(source);self.assertTrue(entered.wait(.5))
        try:
            with self.assertRaisesRegex(ArkVoiceError,'reader busy'):list(tts.iter_pcm_chunks('另一条合成文本'))
        finally:release.set();source.close()

if __name__=='__main__':unittest.main()
