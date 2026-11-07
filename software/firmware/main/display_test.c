#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <stdlib.h>

#include "driver/spi_master.h"
#include "esp_err.h"
#include "esp_attr.h"
#include "esp_heap_caps.h"
#include "esp_lcd_gc9a01.h"
#include "esp_lcd_panel_io.h"
#include "esp_lcd_panel_ops.h"
#include "esp_lcd_panel_dev.h"
#include "esp_lcd_panel_commands.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "freertos/task.h"

#include "hardware_config.h"
#include "display_test.h"
#include "eye_face.h"
#include "esp_timer.h"

#define DISPLAY_STRIP_LINES 8
#define DISPLAY_TRANSFER_TIMEOUT_MS 500
#define DISPLAY_SPI_QUEUE_DEPTH 1

/*
 * The register sequence below is adapted from Adafruit_GC9A01A.cpp.
 * See LICENSE_ADAFRUIT_GC9A01A.txt for the complete source header attribution
 * and license notice. Source: https://github.com/adafruit/Adafruit_GC9A01A
 * MADCTL and COLMOD are adjusted to match the configured BGR, RGB565 setup.
 */
static const uint8_t s_compat_init_commands[] = {
    0xEF, 0,
    0xEB, 1, 0x14,
    0xFE, 0,
    0xEF, 0,
    0xEB, 1, 0x14,
    0x84, 1, 0x40,
    0x85, 1, 0xFF,
    0x86, 1, 0xFF,
    0x87, 1, 0xFF,
    0x88, 1, 0x0A,
    0x89, 1, 0x21,
    0x8A, 1, 0x00,
    0x8B, 1, 0x80,
    0x8C, 1, 0x01,
    0x8D, 1, 0x01,
    0x8E, 1, 0xFF,
    0x8F, 1, 0xFF,
    0xB6, 2, 0x00, 0x00,
    LCD_CMD_MADCTL, 1, (DISPLAY_COLOR_ORDER_BGR ? 0x08 : 0x00), /* Base RGB/BGR order; mirror is set through panel API. */
    LCD_CMD_COLMOD, 1, 0x55, /* Match managed driver RGB565 (16 bpp) */
    0x90, 4, 0x08, 0x08, 0x08, 0x08,
    0xBD, 1, 0x06,
    0xBC, 1, 0x00,
    0xFF, 3, 0x60, 0x01, 0x04,
    0xC3, 1, 0x13,
    0xC4, 1, 0x13,
    0xC9, 1, 0x22,
    0xBE, 1, 0x11,
    0xE1, 2, 0x10, 0x0E,
    0xDF, 3, 0x21, 0x0C, 0x02,
    0xF0, 6, 0x45, 0x09, 0x08, 0x08, 0x26, 0x2A,
    0xF1, 6, 0x43, 0x70, 0x72, 0x36, 0x37, 0x6F,
    0xF2, 6, 0x45, 0x09, 0x08, 0x08, 0x26, 0x2A,
    0xF3, 6, 0x43, 0x70, 0x72, 0x36, 0x37, 0x6F,
    0xED, 2, 0x1B, 0x0B,
    0xAE, 1, 0x77,
    0xCD, 1, 0x63,
    0xE8, 1, 0x34,
    0x62, 12, 0x18, 0x0D, 0x71, 0xED, 0x70, 0x70, 0x18, 0x0F, 0x71, 0xEF, 0x70, 0x70,
    0x63, 12, 0x18, 0x11, 0x71, 0xF1, 0x70, 0x70, 0x18, 0x13, 0x71, 0xF3, 0x70, 0x70,
    0x64, 7, 0x28, 0x29, 0xF1, 0x01, 0xF1, 0x00, 0x07,
    0x66, 10, 0x3C, 0x00, 0xCD, 0x67, 0x45, 0x45, 0x10, 0x00, 0x00, 0x00,
    0x67, 10, 0x00, 0x3C, 0x00, 0x00, 0x00, 0x01, 0x54, 0x10, 0x32, 0x98,
    0x74, 7, 0x10, 0x85, 0x80, 0x00, 0x00, 0x4E, 0x00,
    0x98, 2, 0x3E, 0x07,
    0x35, 0,
    LCD_CMD_INVON, 0,
    LCD_CMD_SLPOUT, 0x80,
    LCD_CMD_DISPON, 0x80,
    0x00,
};

typedef enum {
    DISPLAY_NOT_INITIALIZED,
    DISPLAY_READY,
    DISPLAY_UNAVAILABLE,
} display_state_t;

static display_state_t s_state = DISPLAY_NOT_INITIALIZED;
static esp_lcd_panel_io_handle_t s_panel_io;
static esp_lcd_panel_handle_t s_panel;
static SemaphoreHandle_t s_color_done;
static SemaphoreHandle_t s_display_api_mutex;
static uint8_t *s_strip;
static bool s_spi_bus_initialized;
static bool s_dma_in_flight;
static bool s_compat_init_applied;
static bool s_eye_background_ready;
static int64_t s_eye_diagnostic_until_us;
static portMUX_TYPE s_eye_mux = portMUX_INITIALIZER_UNLOCKED;
static unsigned s_eye_expression;
static unsigned s_ble_pin;
static bool s_ble_pin_visible;
static int64_t s_eye_until_us;
static esp_err_t draw_eye_frame(unsigned expression, bool listening, bool speaking);

static const char *s_active_profile = "configured";
static int s_active_invert = DISPLAY_INVERT_COLOR;
static int s_active_mirror_x = DISPLAY_MIRROR_X;
static int s_active_mirror_y = DISPLAY_MIRROR_Y;

extern bool diagnostics_cancelled(void);

static esp_err_t apply_compat_init(void);

static void mark_initialization_unavailable(void)
{
    s_state = DISPLAY_UNAVAILABLE;
    s_compat_init_applied = false;
    s_active_profile = "unknown";
    s_active_invert = -1;
    s_active_mirror_x = -1;
    s_active_mirror_y = -1;
}

static const char *state_name(display_state_t state)
{
    switch (state) {
    case DISPLAY_READY: return "ready";
    case DISPLAY_UNAVAILABLE: return "unavailable";
    default: return "not_initialized";
    }
}

static bool IRAM_ATTR color_transfer_done(esp_lcd_panel_io_handle_t io,
                                          esp_lcd_panel_io_event_data_t *event,
                                          void *user_ctx)
{
    (void)io;
    (void)event;
    (void)user_ctx;
    BaseType_t higher_priority_task_woken = pdFALSE;
    if (s_color_done != NULL) {
        xSemaphoreGiveFromISR(s_color_done, &higher_priority_task_woken);
    }
    return higher_priority_task_woken == pdTRUE;
}

static void cleanup_initialization(void)
{
    if (s_panel != NULL) {
        (void)esp_lcd_panel_del(s_panel);
        s_panel = NULL;
    }
    if (s_panel_io != NULL) {
        (void)esp_lcd_panel_io_del(s_panel_io);
        s_panel_io = NULL;
    }
    if (s_spi_bus_initialized) {
        (void)spi_bus_free(SPI2_HOST);
        s_spi_bus_initialized = false;
    }
    free(s_strip);
    s_strip = NULL;
    if (s_color_done != NULL) {
        vSemaphoreDelete(s_color_done);
        s_color_done = NULL;
    }
}

static esp_err_t initialize_display(void)
{
    if (s_state == DISPLAY_READY) {
#if DISPLAY_USE_COMPAT_INIT
        if (!s_compat_init_applied) {
            return apply_compat_init();
        }
#endif
        return ESP_OK;
    }
    if (s_state == DISPLAY_UNAVAILABLE) {
        return ESP_ERR_INVALID_STATE;
    }

    s_color_done = xSemaphoreCreateBinary();
    if (s_color_done == NULL) {
        mark_initialization_unavailable();
        return ESP_ERR_NO_MEM;
    }
    s_strip = heap_caps_malloc(DISPLAY_H_RES * DISPLAY_STRIP_LINES * sizeof(uint16_t),
                               MALLOC_CAP_DMA | MALLOC_CAP_INTERNAL);
    if (s_strip == NULL) {
        cleanup_initialization();
        mark_initialization_unavailable();
        return ESP_ERR_NO_MEM;
    }

    const spi_bus_config_t bus_config = {
        .sclk_io_num = DISPLAY_SCK_GPIO,
        .mosi_io_num = DISPLAY_MOSI_GPIO,
        .miso_io_num = GPIO_NUM_NC,
        .quadwp_io_num = GPIO_NUM_NC,
        .quadhd_io_num = GPIO_NUM_NC,
        .max_transfer_sz = DISPLAY_H_RES * DISPLAY_STRIP_LINES * sizeof(uint16_t),
    };
    esp_err_t err = spi_bus_initialize(SPI2_HOST, &bus_config, SPI_DMA_CH_AUTO);
    if (err != ESP_OK) {
        cleanup_initialization();
        mark_initialization_unavailable();
        return err;
    }
    s_spi_bus_initialized = true;

    const esp_lcd_panel_io_spi_config_t io_config = {
        .dc_gpio_num = DISPLAY_DC_GPIO,
        .cs_gpio_num = DISPLAY_CS_GPIO,
        .spi_mode = 0,
        .pclk_hz = DISPLAY_SPI_CLOCK_HZ,
        .trans_queue_depth = DISPLAY_SPI_QUEUE_DEPTH,
        .on_color_trans_done = color_transfer_done,
        .user_ctx = NULL,
        .lcd_cmd_bits = 8,
        .lcd_param_bits = 8,
        .flags.lsb_first = 0,
    };
    err = esp_lcd_new_panel_io_spi((esp_lcd_spi_bus_handle_t)SPI2_HOST, &io_config, &s_panel_io);
    if (err != ESP_OK) {
        cleanup_initialization();
        mark_initialization_unavailable();
        return err;
    }

    const esp_lcd_panel_dev_config_t panel_config = {
        .rgb_ele_order = DISPLAY_COLOR_ORDER_BGR ? LCD_RGB_ELEMENT_ORDER_BGR : LCD_RGB_ELEMENT_ORDER_RGB,
        .data_endian = LCD_RGB_DATA_ENDIAN_BIG,
        .bits_per_pixel = 16,
        .reset_gpio_num = DISPLAY_RST_GPIO,
        .vendor_config = NULL,
    };
    err = esp_lcd_new_panel_gc9a01(s_panel_io, &panel_config, &s_panel);
    if (err == ESP_OK) err = esp_lcd_panel_reset(s_panel);
    if (err == ESP_OK) err = esp_lcd_panel_init(s_panel);
    if (err == ESP_OK) err = esp_lcd_panel_invert_color(s_panel, DISPLAY_INVERT_COLOR);
    if (err == ESP_OK) err = esp_lcd_panel_disp_on_off(s_panel, true);
    if (err == ESP_OK) err = esp_lcd_panel_mirror(s_panel, DISPLAY_MIRROR_X, DISPLAY_MIRROR_Y);
    if (err != ESP_OK) {
        cleanup_initialization();
        mark_initialization_unavailable();
        return err;
    }

    s_state = DISPLAY_READY;
    s_active_profile = "managed";
    s_active_invert = DISPLAY_INVERT_COLOR;
    s_active_mirror_x = DISPLAY_MIRROR_X;
    s_active_mirror_y = DISPLAY_MIRROR_Y;
    printf("DISPLAY_INIT API_OK SPI2 mode=0 clock=%lu RGB565 endian=MSB; visual confirmation required\n",
           (unsigned long)DISPLAY_SPI_CLOCK_HZ);
#if DISPLAY_USE_COMPAT_INIT
    err = apply_compat_init();
    if (err != ESP_OK) return err;
#endif
    return ESP_OK;
}

static esp_err_t wait_for_color_transfer(void)
{
    const TickType_t started = xTaskGetTickCount();
    const TickType_t timeout = pdMS_TO_TICKS(DISPLAY_TRANSFER_TIMEOUT_MS);
    while ((xTaskGetTickCount() - started) < timeout) {
        if (xSemaphoreTake(s_color_done, pdMS_TO_TICKS(10)) == pdTRUE) {
            s_dma_in_flight = false;
            return diagnostics_cancelled() ? ESP_ERR_INVALID_STATE : ESP_OK;
        }
        if (diagnostics_cancelled()) {
            /* Keep waiting: a submitted DMA buffer cannot be reused until completion. */
        }
    }

    s_state = DISPLAY_UNAVAILABLE;
    printf("DISPLAY_ERROR color transfer timeout; DMA resources retained\n");
    return ESP_ERR_TIMEOUT;
}

static void set_strip_pixel(size_t index, uint16_t color)
{
    s_strip[index * 2] = (uint8_t)(color >> 8);
    s_strip[index * 2 + 1] = (uint8_t)color;
}

static esp_err_t draw_strip(int y, unsigned lines)
{
    s_eye_background_ready = false;
    s_eye_diagnostic_until_us = esp_timer_get_time() + 2000000;

    if (diagnostics_cancelled()) {
        return ESP_ERR_INVALID_STATE;
    }
    (void)xSemaphoreTake(s_color_done, 0);
    s_dma_in_flight = true;
    esp_err_t err = esp_lcd_panel_draw_bitmap(s_panel, 0, y, DISPLAY_H_RES, y + lines, s_strip);
    if (err != ESP_OK) {
        s_state = DISPLAY_UNAVAILABLE;
        printf("DISPLAY_ERROR draw_bitmap=%s dma_state=unknown; display marked unavailable\n", esp_err_to_name(err));
        return err;
    }
    return wait_for_color_transfer();
}

static esp_err_t fill_color(uint16_t color)
{
    for (int y = 0; y < DISPLAY_V_RES; y += DISPLAY_STRIP_LINES) {
        if (diagnostics_cancelled()) return ESP_ERR_INVALID_STATE;
        for (size_t i = 0; i < DISPLAY_H_RES * DISPLAY_STRIP_LINES; ++i) {
            set_strip_pixel(i, color);
        }
        esp_err_t err = draw_strip(y, DISPLAY_STRIP_LINES);
        if (err != ESP_OK) return err;
    }
    return ESP_OK;
}

static uint16_t bar_color(int x)
{
    static const uint16_t colors[] = {0xF800, 0x07E0, 0x001F, 0xFFFF, 0xFFE0, 0x07FF};
    return colors[x / (DISPLAY_H_RES / 6)];
}

static uint8_t glyph_row(char ch, int row)
{
    static const uint8_t digits[10][7] = {
        {14,17,19,21,25,17,14}, {4,12,4,4,4,4,14}, {14,17,1,2,4,8,31},
        {30,1,1,14,1,1,30}, {2,6,10,18,31,2,2}, {31,16,16,30,1,17,14},
        {6,8,16,30,17,17,14}, {31,1,2,4,8,8,8}, {14,17,17,14,17,17,14},
        {14,17,17,15,1,2,12},
    };
    static const struct { char ch; uint8_t rows[7]; } letters[] = {
        {'A',{14,17,17,31,17,17,17}}, {'B',{30,17,17,30,17,17,30}},
        {'C',{14,17,16,16,16,17,14}}, {'D',{30,17,17,17,17,17,30}},
        {'E',{31,16,16,30,16,16,31}}, {'H',{17,17,17,31,17,17,17}},
        {'F',{31,16,16,30,16,16,16}}, {'I',{14,4,4,4,4,4,14}},
        {'K',{17,18,20,24,20,18,17}}, {'L',{16,16,16,16,16,16,31}},
        {'G',{14,17,16,23,17,17,15}}, {'M',{17,27,21,21,17,17,17}},
        {'N',{17,25,25,21,19,19,17}}, {'O',{14,17,17,17,17,17,14}},
        {'P',{30,17,17,30,16,16,16}}, {'R',{30,17,17,30,20,18,17}},
        {'S',{15,16,16,14,1,1,30}},
        {'T',{31,4,4,4,4,4,4}}, {'U',{17,17,17,17,17,17,14}},
        {'V',{17,17,17,17,17,10,4}}, {'W',{17,17,17,21,21,21,10}},
        {'X',{17,17,10,4,10,17,17}},
    };
    if (ch == '.') return row == 6 ? 4 : 0;
    if (ch == ':') return (row == 2 || row == 5) ? 4 : 0;
    if (ch == '-') return row == 3 ? 14 : 0;
    if (ch >= '0' && ch <= '9') return digits[ch - '0'][row];
    for (size_t i = 0; i < sizeof(letters) / sizeof(letters[0]); ++i) {
        if (letters[i].ch == ch) return letters[i].rows[row];
    }
    return 0;
}

static bool text_pixel(const char *text, int left, int top, int x, int y)
{
    if (y < top || y >= top + 14) return false;
    int raw_offset = x - left;
    if (raw_offset < 0) return false;
    int offset = raw_offset / 2;
    int char_index = offset / 6;
    int column = offset % 6;
    for (int i = 0; text[i] != '\0'; ++i) {
        if (i == char_index && column < 5) {
            return (glyph_row(text[i], (y - top) / 2) & (1U << (4 - column))) != 0;
        }
    }
    return false;
}

static uint16_t final_pixel(int x, int y)
{
    const int dx = x - 119;
    const int dy = y - 119;
    const int distance2 = dx * dx + dy * dy;
    uint16_t color = distance2 >= 108 * 108 && distance2 <= 112 * 112 ? 0x07FF : 0x0841;

    if ((x == 119 && y >= 105 && y <= 133) || (y == 119 && x >= 105 && x <= 133)) color = 0x7BEF;
    if (text_pixel("SPHERIBOT", 66, 43, x, y) || text_pixel("UP", 108, 70, x, y) ||
        text_pixel("240X240", 78, 158, x, y)) color = 0xFFFF;
    if ((y >= 87 && y <= 100 && abs(x - 119) <= (100 - y)) ||
        (x >= 117 && x <= 121 && y >= 92 && y <= 107)) color = 0x07E0;
    return color;
}

static esp_err_t draw_final_screen(void)
{
    for (int y = 0; y < DISPLAY_V_RES; y += DISPLAY_STRIP_LINES) {
        if (diagnostics_cancelled()) return ESP_ERR_INVALID_STATE;
        for (int row = 0; row < DISPLAY_STRIP_LINES; ++row) {
            for (int x = 0; x < DISPLAY_H_RES; ++x) {
                set_strip_pixel(row * DISPLAY_H_RES + x, final_pixel(x, y + row));
            }
        }
        esp_err_t err = draw_strip(y, DISPLAY_STRIP_LINES);
        if (err != ESP_OK) return err;
    }
    printf("DISPLAY_FINAL API_OK; visually verify panel contents\n");
    return ESP_OK;
}

static esp_err_t delay_cancellable(unsigned milliseconds)
{
    for (unsigned elapsed = 0; elapsed < milliseconds; elapsed += 20) {
        if (diagnostics_cancelled()) return ESP_ERR_INVALID_STATE;
        vTaskDelay(pdMS_TO_TICKS(20));
    }
    return ESP_OK;
}

esp_err_t display_test_run(void)
{
    esp_err_t err = initialize_display();
    if (err != ESP_OK) {
        printf("DISPLAY_TEST unavailable error=%s\n", esp_err_to_name(err));
        return err;
    }

    static const uint16_t colors[] = {0xF800, 0x07E0, 0x001F, 0xFFFF, 0x0000};
    static const char *names[] = {"red", "green", "blue", "white", "black"};
    for (size_t i = 0; i < sizeof(colors) / sizeof(colors[0]); ++i) {
        if (diagnostics_cancelled()) return ESP_ERR_INVALID_STATE;
        err = fill_color(colors[i]);
        if (err != ESP_OK) return err;
        printf("DISPLAY_PATTERN color=%s SPI_API_OK; visual confirmation required\n", names[i]);
        err = delay_cancellable(400);
        if (err != ESP_OK) return err;
    }

    for (int y = 0; y < DISPLAY_V_RES; y += DISPLAY_STRIP_LINES) {
        if (diagnostics_cancelled()) return ESP_ERR_INVALID_STATE;
        for (int row = 0; row < DISPLAY_STRIP_LINES; ++row) {
            for (int x = 0; x < DISPLAY_H_RES; ++x) {
                set_strip_pixel(row * DISPLAY_H_RES + x, bar_color(x));
            }
        }
        err = draw_strip(y, DISPLAY_STRIP_LINES);
        if (err != ESP_OK) return err;
    }
    printf("DISPLAY_PATTERN color_bars SPI_API_OK; visual confirmation required\n");
    err = delay_cancellable(500);
    return err == ESP_OK ? draw_final_screen() : err;
}

esp_err_t display_test_boot(void)
{
    esp_err_t err = initialize_display();
    if (err == ESP_OK) {
        err = draw_eye_frame(EYE_NEUTRAL, false, false);
    }
    if (err == ESP_OK) {
        printf("DISPLAY_BOOT SPI_API_OK; final image sent, inspect panel visually\n");
    } else {
        printf("DISPLAY_BOOT status=ERROR error=%s\n", esp_err_to_name(err));
    }
    return err;
}

esp_err_t display_test_clear(void)
{
    esp_err_t err = initialize_display();
    if (err != ESP_OK) return err;
    err = fill_color(0x0000);
    if (err == ESP_OK) printf("DISPLAY_CLEAR SPI_API_OK; black pixels sent, backlight is not controlled\n");
    return err;
}

esp_err_t display_test_white(void)
{
    esp_err_t err = initialize_display();
    if (err != ESP_OK) return err;
    err = fill_color(0xFFFF);
    if (err == ESP_OK) printf("DISPLAY_WHITE SPI_API_OK; white pixels sent, inspect panel visually\n");
    return err;
}

static esp_err_t compat_send_command(uint8_t command, const uint8_t *params, size_t count)
{
    esp_err_t err = esp_lcd_panel_io_tx_param(s_panel_io, command, params, count);
    printf("DISPLAY_COMPAT_CMD cmd=0x%02X rc=%s\n", command, esp_err_to_name(err));
    return err;
}

static esp_err_t apply_compat_init(void)
{
    if (s_panel_io == NULL || s_state != DISPLAY_READY) return ESP_ERR_INVALID_STATE;
    if (s_dma_in_flight) {
        esp_err_t err = wait_for_color_transfer();
        if (err != ESP_OK) return err;
    }
    if (diagnostics_cancelled()) return ESP_ERR_INVALID_STATE;

    esp_err_t err = compat_send_command(LCD_CMD_SWRESET, NULL, 0);
    if (err != ESP_OK) {
        s_state = DISPLAY_UNAVAILABLE;
        s_compat_init_applied = false;
        s_active_profile = "unknown";
        s_active_invert = -1;
        s_active_mirror_x = -1;
        s_active_mirror_y = -1;
        printf("DISPLAY_COMPAT_INIT status=ERROR reset_transfer_uncertain=1\n");
        return err;
    }
    s_active_profile = "compat_init";
    s_active_invert = -1;
    s_compat_init_applied = false;
    err = delay_cancellable(150);
    for (size_t pos = 0; err == ESP_OK && pos < sizeof(s_compat_init_commands);) {
        if (diagnostics_cancelled()) {
            err = ESP_ERR_INVALID_STATE;
            break;
        }
        const uint8_t command = s_compat_init_commands[pos++];
        if (command == 0) break;
        const uint8_t flags = s_compat_init_commands[pos++];
        const size_t count = flags & 0x7F;
        if (pos + count > sizeof(s_compat_init_commands)) {
            err = ESP_ERR_INVALID_SIZE;
            break;
        }
        err = compat_send_command(command, &s_compat_init_commands[pos], count);
        pos += count;
        if (err == ESP_OK && (flags & 0x80)) err = delay_cancellable(150);
    }
    if (err != ESP_OK) {
        printf("DISPLAY_COMPAT_INIT status=ERROR error=%s\n", esp_err_to_name(err));
        s_state = DISPLAY_UNAVAILABLE;
        s_active_profile = "unknown";
        s_active_invert = -1;
        s_active_mirror_x = -1;
        s_active_mirror_y = -1;
        return err;
    }

    err = esp_lcd_panel_mirror(s_panel, DISPLAY_MIRROR_X, DISPLAY_MIRROR_Y);
    printf("DISPLAY_COMPAT_MIRROR x=%d y=%d rc=%s\n",
           DISPLAY_MIRROR_X, DISPLAY_MIRROR_Y, esp_err_to_name(err));
    if (err != ESP_OK) {
        mark_initialization_unavailable();
        return err;
    }

    s_compat_init_applied = true;
    s_active_profile = "compat";
    s_active_invert = 1; /* INVON is part of the compat sequence. */
    s_active_mirror_x = DISPLAY_MIRROR_X;
    s_active_mirror_y = DISPLAY_MIRROR_Y;
    printf("DISPLAY_COMPAT_INIT status=API_OK profile=compat invert=1 mirror_x=%d mirror_y=%d\n",
           s_active_mirror_x, s_active_mirror_y);
    return ESP_OK;
}

esp_err_t display_test_compat(void)
{
    esp_err_t err = initialize_display();
    if (err != ESP_OK) return err;
    err = apply_compat_init();
    if (err != ESP_OK) return err;

    static const uint16_t colors[] = {0xF800, 0x07E0, 0x001F, 0xFFFF};
    static const char *names[] = {"red", "green", "blue", "white"};
    for (size_t i = 0; i < sizeof(colors) / sizeof(colors[0]); ++i) {
        err = fill_color(colors[i]);
        printf("DISPLAY_COMPAT_PATTERN color=%s rc=%s visual_check_required=1\n",
               names[i], esp_err_to_name(err));
        if (err != ESP_OK) return err;
        err = delay_cancellable(800);
        if (err != ESP_OK) return err;
    }
    printf("DISPLAY_COMPAT_DONE API_OK final=white; visual confirmation required\n");
    return ESP_OK;
}

esp_err_t display_test_info(void)
{
    esp_err_t err = initialize_display();
    if (err != ESP_OK) return err;

    for (int y = 0; y < DISPLAY_V_RES; y += DISPLAY_STRIP_LINES) {
        if (diagnostics_cancelled()) return ESP_ERR_INVALID_STATE;
        for (int row = 0; row < DISPLAY_STRIP_LINES; ++row) {
            const int py = y + row;
            for (int x = 0; x < DISPLAY_H_RES; ++x) {
                const int dx = x - 119;
                const int dy = py - 119;
                const int distance2 = dx * dx + dy * dy;
                uint16_t color = distance2 >= 108 * 108 && distance2 <= 112 * 112 ? 0x07FF : 0x0841;
                if (text_pixel("GC9A01", 84, 38, x, py) || text_pixel("240X240", 78, 57, x, py) ||
                    text_pixel("SPI2 MODE0", 60, 76, x, py) || text_pixel("SCK GPIO12", 60, 96, x, py) ||
                    text_pixel("MOSI GPIO13", 54, 116, x, py) || text_pixel("DC GPIO14", 66, 136, x, py)) {
                    color = 0xFFFF;
                }
                set_strip_pixel(row * DISPLAY_H_RES + x, color);
            }
        }
        err = draw_strip(y, DISPLAY_STRIP_LINES);
        if (err != ESP_OK) return err;
    }
    printf("DISPLAY_INFO controller=GC9A01 resolution=%ux%u SPI=SPI2_HOST mode=0 clock=%luHz SCK=GPIO%d MOSI=GPIO%d DC=GPIO%d CS=none RST=none MISO=none RGB_ORDER=%s profile=%s invert=%d mirror_x=%d mirror_y=%d\n",
           (unsigned)DISPLAY_H_RES, (unsigned)DISPLAY_V_RES, (unsigned long)DISPLAY_SPI_CLOCK_HZ,
           DISPLAY_SCK_GPIO, DISPLAY_MOSI_GPIO, DISPLAY_DC_GPIO,
           DISPLAY_COLOR_ORDER_BGR ? "BGR" : "RGB", s_active_profile, s_active_invert,
           s_active_mirror_x, s_active_mirror_y);
    printf("DISPLAY_INFO_PAGE SPI_API_OK; screen shows static module details; inspect visually\n");
    return ESP_OK;
}

void display_test_status(void)
{
    printf("DISPLAY_STATUS status=%s resolution=%ux%u SCK=GPIO%d MOSI=GPIO%d DC=GPIO%d CS=none RST=none MISO=none clock=%luHz RGB_ORDER=%s profile=%s invert=%d mirror_x=%d mirror_y=%d\n",
           state_name(s_state), (unsigned)DISPLAY_H_RES, (unsigned)DISPLAY_V_RES,
           DISPLAY_SCK_GPIO, DISPLAY_MOSI_GPIO, DISPLAY_DC_GPIO,
           (unsigned long)DISPLAY_SPI_CLOCK_HZ,
           DISPLAY_COLOR_ORDER_BGR ? "BGR" : "RGB", s_active_profile, s_active_invert,
           s_active_mirror_x, s_active_mirror_y);
}

esp_err_t display_test_lock_init(void)
{
    if (s_display_api_mutex != NULL) return ESP_OK;
    s_display_api_mutex = xSemaphoreCreateMutex();
    return s_display_api_mutex != NULL ? ESP_OK : ESP_ERR_NO_MEM;
}

esp_err_t display_test_lock(unsigned timeout_ms)
{
    if (s_display_api_mutex == NULL) return ESP_ERR_INVALID_STATE;
    return xSemaphoreTake(s_display_api_mutex, pdMS_TO_TICKS(timeout_ms)) == pdTRUE
               ? ESP_OK : ESP_ERR_TIMEOUT;
}

void display_test_unlock(void)
{
    if (s_display_api_mutex != NULL) (void)xSemaphoreGive(s_display_api_mutex);
}


/* Normal eyes do not inherit bench-diagnostic cancellation. Always wait for
 * submitted DMA before reusing the strip, including after a stop request. */
static esp_err_t draw_eye_transfer(int x, int y, unsigned width, unsigned lines)
{
    (void)xSemaphoreTake(s_color_done, 0);
    s_dma_in_flight = true;
    esp_err_t err = esp_lcd_panel_draw_bitmap(s_panel, x, y, x + width, y + lines, s_strip);
    if (err != ESP_OK) { s_state = DISPLAY_UNAVAILABLE; return err; }
    err = wait_for_color_transfer();
    return err == ESP_ERR_INVALID_STATE && !s_dma_in_flight ? ESP_OK : err;
}

void display_test_provisioning_pin(unsigned pin, bool visible)
{
    portENTER_CRITICAL(&s_eye_mux);
    s_ble_pin = pin % 1000000;
    s_ble_pin_visible = visible;
    portEXIT_CRITICAL(&s_eye_mux);
}

static uint16_t provision_pixel(const char *code,int x,int y)
{
    return text_pixel("BLE PAIR",72,92,x,y) || text_pixel(code,84,120,x,y) ? 0xFFFF : 0;
}

static esp_err_t draw_eye_frame(unsigned expression, bool listening, bool speaking)
{
    bool pin_visible;
    unsigned pin;
    portENTER_CRITICAL(&s_eye_mux);
    pin_visible=s_ble_pin_visible;
    pin=s_ble_pin;
    portEXIT_CRITICAL(&s_eye_mux);
    static bool prior_pin_visible;
    if (prior_pin_visible != pin_visible) { s_eye_background_ready=false; prior_pin_visible=pin_visible; }
    char pin_text[7];
    (void)snprintf(pin_text,sizeof(pin_text),"%06u",pin);

    if (!s_eye_background_ready) {
        memset(s_strip, 0, DISPLAY_H_RES * DISPLAY_STRIP_LINES * 2);
        for (int y = 0; y < DISPLAY_V_RES; y += DISPLAY_STRIP_LINES) {
            esp_err_t err = draw_eye_transfer(0, y, DISPLAY_H_RES, DISPLAY_STRIP_LINES);
            if (err != ESP_OK) return err;
        }
        s_eye_background_ready = true;
        s_eye_diagnostic_until_us = 0;
    }
    const uint32_t time_ms = (uint32_t)(esp_timer_get_time() / 1000);
    /* Red capture indicator is a separate small rectangle, cleared when off. */
    for (int y = 40; y < 56; y += DISPLAY_STRIP_LINES) {
        for (int row = 0; row < DISPLAY_STRIP_LINES; row++) for (int x = 40; x < 56; x++)
            set_strip_pixel(row * 16 + x - 40, (pin_visible ? provision_pixel(pin_text,x,y+row) : eye_face_pixel(expression, time_ms, listening, speaking, x, y + row)));
        esp_err_t err = draw_eye_transfer(40, y, 16, DISPLAY_STRIP_LINES);
        if (err != ESP_OK) return err;
    }
    /* Limit normal refresh to the eye band: 36 KiB, rather than full-frame DMA. */
    for (int y = 72; y < 168; y += DISPLAY_STRIP_LINES) {
        for (int row = 0; row < DISPLAY_STRIP_LINES; row++) for (int x = 24; x < 216; x++)
            set_strip_pixel(row * 192 + x - 24, (pin_visible ? provision_pixel(pin_text,x,y+row) : eye_face_pixel(expression, time_ms, listening, speaking, x, y + row)));
        esp_err_t err = draw_eye_transfer(24, y, 192, DISPLAY_STRIP_LINES);
        if (err != ESP_OK) return err;
    }
    return ESP_OK;
}

esp_err_t display_test_select_expression(unsigned expression, unsigned duration_ms)
{
    if (expression >= EYE_EXPRESSION_COUNT || duration_ms < 1000 || duration_ms > 60000)
        return ESP_ERR_INVALID_ARG;
    if (s_state != DISPLAY_READY) return ESP_ERR_NOT_SUPPORTED;
    portENTER_CRITICAL(&s_eye_mux);
    s_eye_expression = expression;
    s_eye_until_us = esp_timer_get_time() + (int64_t)duration_ms * 1000;
    portEXIT_CRITICAL(&s_eye_mux);
    return ESP_OK;
}

void display_test_reset_expression(void)
{
    portENTER_CRITICAL(&s_eye_mux);
    s_eye_expression = EYE_NEUTRAL;
    s_eye_until_us = 0;
    portEXIT_CRITICAL(&s_eye_mux);
}

void display_test_eyes_update(bool connected, bool manual_mode, bool capture_active, bool speaking)
{
    if (s_state != DISPLAY_READY || s_display_api_mutex == NULL ||
        xSemaphoreTake(s_display_api_mutex, 0) != pdTRUE) return;
    unsigned expression;
    portENTER_CRITICAL(&s_eye_mux);
    expression = connected && !manual_mode && esp_timer_get_time() < s_eye_until_us
                     ? s_eye_expression : EYE_NEUTRAL;
    portEXIT_CRITICAL(&s_eye_mux);
    if (esp_timer_get_time() >= s_eye_diagnostic_until_us)
        (void)draw_eye_frame(expression, capture_active, speaking);
    display_test_unlock();
}

