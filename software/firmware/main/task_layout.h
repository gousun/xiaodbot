#pragma once

/* ESP32-S3 application task placement. Keep driver-owned task settings in
 * their component configuration and document changes in RTOS_DUAL_CORE_20261021.md.
 */
#define SPHERIBOT_CORE_NETWORK 0
#define SPHERIBOT_CORE_CONTROL 1

