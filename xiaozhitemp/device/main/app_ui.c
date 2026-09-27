#include <string.h>
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "oled.h"
#include "app_ui.h"

#define UI_COLS 16

static SemaphoreHandle_t s_lock;
static char s_status[17];
static char s_net[17];
static char s_user[17];
static char s_reply[17];

static void ui_line(uint8_t line, const char *text)
{
    char buf[UI_COLS + 1];
    size_t n = strlen(text);
    if (n > UI_COLS) n = UI_COLS;
    memcpy(buf, text, n);
    memset(buf + n, ' ', UI_COLS - n);
    buf[UI_COLS] = '\0';
    OLED_ShowString(line, 1, buf);
}

void app_ui_init(void)
{
    s_lock = xSemaphoreCreateMutex();
    OLED_Init();
    OLED_Clear();
    strlcpy(s_status, "BOOT", sizeof(s_status));
    strlcpy(s_net, "-", sizeof(s_net));
    s_user[0] = '\0';
    s_reply[0] = '\0';
    ui_line(1, s_status);
    ui_line(2, s_net);
    ui_line(3, s_user);
    ui_line(4, s_reply);
}

static void set_line(char *dst, size_t dst_sz, uint8_t line, const char *text)
{
    xSemaphoreTake(s_lock, portMAX_DELAY);
    strlcpy(dst, text ? text : "", dst_sz);
    ui_line(line, dst);
    xSemaphoreGive(s_lock);
}

void app_ui_set_status(const char *status)   { set_line(s_status, sizeof(s_status), 1, status); }
void app_ui_set_net(const char *line)        { set_line(s_net, sizeof(s_net), 2, line); }
void app_ui_set_user_text(const char *text)  { set_line(s_user, sizeof(s_user), 3, text); }
void app_ui_set_reply_text(const char *text) { set_line(s_reply, sizeof(s_reply), 4, text); }
