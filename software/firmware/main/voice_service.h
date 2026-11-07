#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#include "esp_err.h"
#include "esp_http_server.h"

typedef struct {
    bool active;
    char stream_id[33];
    uint32_t received_bytes;
    uint32_t played_bytes;
    uint32_t received_chunks;
    uint32_t queue_depth;
    uint32_t pending_bytes;
    uint32_t buffered_bytes;
    /* Software queue starvation windows, not hardware DAC/I2S underruns. */
    uint32_t underrun_count;
    uint32_t max_slot_count;
    uint32_t first_play_ms;
    bool first_play_valid;
    bool producer_done;
    char stream_error[24];
    /* R19-R2 bounded chunk-receive diagnostics (numbers only). ``rx_stage``:
     * 0 not applicable, 1 receive, 2 accept/queue, 3 ack send. */
    uint32_t rx_seq;
    uint32_t rx_expected_bytes;
    uint32_t rx_received_bytes;
    uint32_t rx_timeouts;
    uint32_t rx_stage;
    int32_t rx_err;
    uint32_t rx_valid;
} voice_stream_status_t;

typedef struct {
    char capture_id[33];
    char phase[12];
    char reason[20];
    uint32_t session_generation;
    uint32_t captured_bytes;
} voice_capture_status_t;

esp_err_t voice_service_start(bool audio_ready);
void voice_service_cancel(void);
void voice_service_get_status(bool *busy, bool *audio_ready,
                              char *phase, size_t phase_size);
esp_err_t voice_service_capture_async(httpd_req_t *request,
                                      uint32_t duration_ms);
esp_err_t voice_service_play_async(httpd_req_t *request, size_t pcm_bytes);
esp_err_t voice_service_capture_stream_async(httpd_req_t *request,
                                             uint32_t duration_ms);
esp_err_t voice_service_capture_auto_async(httpd_req_t *request,
                                           uint32_t session_generation,
                                           const char *capture_id,
                                           uint32_t max_duration_ms,
                                           uint32_t speech_wait_ms);
esp_err_t voice_service_capture_end(uint32_t session_generation,
                                    const char *capture_id,
                                    const char *reason);
bool voice_service_capture_status(uint32_t session_generation,
                                  const char *capture_id,
                                  voice_capture_status_t *status);
esp_err_t voice_service_stream_start(uint32_t session_generation,
                                     char stream_id[33]);
esp_err_t voice_service_stream_chunk_async(httpd_req_t *request,
                                           uint32_t session_generation,
                                           const char *stream_id,
                                           uint32_t seq,
                                           size_t wire_bytes, bool mulaw);
esp_err_t voice_service_stream_end(uint32_t session_generation,
                                   const char *stream_id);
void voice_service_get_stream_status(voice_stream_status_t *status);
