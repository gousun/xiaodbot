#pragma once

#include <stdbool.h>
#include <stddef.h>

/* 系统时间。设备要发 HTTPS，时间不可信时证书校验必然失败；
 * 人设提示里也要写“现在是几点”，所以这两个用途绑在一起。 */

/* 幂等；由 Wi-Fi 拿到 IP 时触发。内部会设 TZ=CST-8 并启动 SNTP。 */
void cloud_time_start(void);

/* 已同步且年份 >= 2024 才算可用。开机未同步时为 false。 */
bool cloud_time_ready(void);

/* "2026-11-10 17:02 周二"；不可用时写 "unknown" 并返回 false。 */
bool cloud_time_format(char *out, size_t capacity);

/* 串口 `cloud time`。 */
void cloud_time_report(void);
