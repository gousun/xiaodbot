#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#include "esp_err.h"

#include "run_mode.h"

/* 设备端云端凭据与运行模式。与 Wi-Fi 配网（netcfg）分开存放：
 * 换云端账号不该触发重新配网，改 Wi-Fi 也不该动凭据。
 *
 * 安全边界：凭据以明文存于 NVS，和 netcfg 里的 Wi-Fi 密码同级。
 * 任何日志、状态上报、串口回显都不允许带出 key 原文，只允许出现“有没有配”。
 */
#define DEVICE_CONFIG_NAMESPACE "devcfg"
#define DEVICE_CONFIG_BLOB_KEY "cfg_v2"
#define DEVICE_CONFIG_PERSONA_KEY "persona"
#define DEVICE_CONFIG_JSON_MAX 1400
#define DEVICE_CONFIG_PERSONA_MAX 4096

typedef struct {
    uint8_t run_mode; /* device_run_mode_t；用定宽存，避免枚举宽度影响 blob 兼容性 */
    uint8_t vision_enabled;
    uint16_t reserved;
    char asr_url[128];      /* MiMo 兼容的 /v1 chat/completions 端点 */
    char asr_key[96];
    char asr_model[48];
    char llm_url[128];      /* OpenAI 兼容 base_url，不带 /chat/completions */
    char llm_key[96];
    char llm_model[48];
    char tts_url[128];      /* Ark unidirectional 端点 */
    char tts_key[96];
    char tts_resource[48];
    char tts_voice[48];
} device_config_t;

/* 校验 + 载入（不存在则写入默认值）。要求 nvs_flash 已初始化。 */
esp_err_t device_config_init(void);

/* 进程内唯一副本；返回 NULL 表示尚未初始化。
 * 写入只会发生在 device_config_save()/update_run_mode() 中，每次都是整块替换，
 * 需要一致性快照的调用方（云端会话启动时）请用 device_config_snapshot()。 */
const device_config_t *device_config_get(void);
void device_config_snapshot(device_config_t *out);

/* 整体保存：先校验再落盘，成功后更新内存副本。 */
esp_err_t device_config_save(const device_config_t *config);

/* 只翻运行模式，避免为了一个字节重写整块凭据。 */
esp_err_t device_config_update_run_mode(device_run_mode_t mode);

/* 云端三件套是否齐备（不含 persona）。 */
bool device_config_cloud_ready(void);

/* 配置指纹（FNV-1a 32 位，8 位十六进制文本）。
 * 只用于判断“设备上的凭据与控制台填的是不是同一份”，不可逆，也不泄露原文。
 * 算法与 PC 端 cloud_endpoint.fingerprint() 必须逐字节一致：字段顺序、
 * '='、'\x1f' 分隔符、vision 的 '0'/'1' 都不能单独改动。 */
uint32_t device_config_fingerprint(void);

/* 参数缺失时返回 false，只诊断不泄露内容。 */
bool device_config_cloud_missing(char *out, size_t capacity);

/* 局部更新：只处理出现的键，未出现的保持原值。
 * 支持 asr_url/asr_key/asr_model/llm_url/llm_key/llm_model/
 *      tts_url/tts_key/tts_resource/tts_voice/run_mode/vision。 */
esp_err_t device_config_parse_json(const char *json, size_t length, device_config_t *out);

/* 控制台展示用，key 一律脱敏为 "set"/"unset"。 */
esp_err_t device_config_json(char *out, size_t capacity);

esp_err_t device_config_persona_write(const char *text, size_t length);
/* 读不到返回 0；out 至少 capacity 字节，成功时写入 NUL 结尾的文本。 */
size_t device_config_persona_read(char *out, size_t capacity);
/* 已存人设字节数（不含结尾 NUL），用于状态上报。 */
size_t device_config_persona_bytes(void);

/* 串口 `cloud status` 输出，绝不打印凭据原文。 */
void device_config_report(void);
