"""Versioned concurrency capability; older firmware keeps audio exclusivity."""
CONCURRENT_CAPABILITY='camera_audio_concurrent'
def supports_concurrent(link):
    try:return CONCURRENT_CAPABILITY in ((link.status().get('device') or {}).get('capabilities') or [])
    except Exception:return False

def voice_allows_camera(voice, concurrent=False):
    """Playback always owns bandwidth; the busy flag also covers microphone I/O."""
    phase = voice.get('phase')
    if phase == 'playing':
        return False
    if concurrent and phase in {'recording', 'synthesizing'}:
        return True
    return not voice.get('device_playback_busy') and phase not in {'recording', 'synthesizing'}
