"""Optional speech companding; PCM remains the compatibility fallback."""
import warnings

try:
    with warnings.catch_warnings():
        warnings.simplefilter('ignore', DeprecationWarning)
        import audioop as _audioop
except ImportError:
    _audioop = None


def mulaw_available():
    return _audioop is not None


def encode_mulaw(pcm):
    if _audioop is None or not isinstance(pcm, bytes) or not pcm or len(pcm) % 2:
        raise ValueError('invalid PCM or unavailable speech codec')
    return _audioop.lin2ulaw(pcm, 2)
