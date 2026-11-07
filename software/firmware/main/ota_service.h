#pragma once

#include "esp_err.h"

esp_err_t ota_service_start(void);
void ota_service_set_session_token(const char *session_id);
void ota_service_clear_session_token(void);
