#pragma once

void app_ui_init(void);
void app_ui_set_status(const char *status);   /* 行0：IDLE/LISTEN/THINK/SPEAK/... */
void app_ui_set_net(const char *line);        /* 行1：WiFi/WS 状态与 IP */
void app_ui_set_user_text(const char *text);  /* 行2 */
void app_ui_set_reply_text(const char *text); /* 行3 */
