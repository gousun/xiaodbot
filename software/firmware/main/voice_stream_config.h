#pragma once
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

/* One wire limit for HTTP validation, negotiation and the playback pool.
 * Larger bodies amortize LAN request/ACK latency; total PSRAM stays 256 KiB. */
#define VOICE_STREAM_MAX_CHUNK_BYTES 16384U
#define VOICE_STREAM_MAX_PCM_CHUNK_BYTES 32768U
#define VOICE_STREAM_SLOT_COUNT 8U
#define VOICE_STREAM_PREBUFFER_BYTES 49152U

static inline bool voice_stream_chunk_length(size_t wire_bytes, bool mulaw, size_t *pcm_bytes)
{
    if (!pcm_bytes || !wire_bytes || wire_bytes > VOICE_STREAM_MAX_CHUNK_BYTES ||
        (!mulaw && (wire_bytes & 1U))) return false;
    *pcm_bytes = mulaw ? wire_bytes * 2U : wire_bytes;
    return true;
}

static inline int16_t voice_stream_decode_mulaw(uint8_t code)
{
    const uint8_t value = (uint8_t)~code;
    const int magnitude = (((value & 15) << 3) + 132) << ((value >> 4) & 7);
    return (int16_t)((value & 128) ? 132 - magnitude : magnitude - 132);
}

static inline void voice_stream_expand_mulaw(uint8_t *slot, size_t wire_bytes)
{
    for (size_t index = wire_bytes; index > 0; --index) {
        const size_t sample = index - 1;
        ((int16_t *)slot)[sample] = voice_stream_decode_mulaw(slot[sample]);
    }
}
