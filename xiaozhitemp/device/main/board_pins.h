#pragma once

/* 引脚单点定义（S2.2）。反接/无效电平时只改本文件。 */

/* OLED SSD1306 I2C (I2C_NUM_0, addr 0x3C) */
#define PIN_OLED_SDA        10
#define PIN_OLED_SCL        9

/* ES8311 I2C (I2C_NUM_1, addr 0x18)
   模块丝印"scl"实为 SDA(16)，丝印"sck"实为 SCL(17)。
   若芯片无响应，交换 PIN_ES8311_SDA / PIN_ES8311_SCL 再烧录。 */
#define PIN_ES8311_SDA      16
#define PIN_ES8311_SCL      17

/* I2S (I2S_NUM_0)，16 kHz / 16-bit / 单声道 */
#define PIN_I2S_MCLK        15
#define PIN_I2S_BCLK        7
#define PIN_I2S_WS          5
#define PIN_I2S_D0          4   /* ESP→codec：DAC 数据 (DSDIN) */
#define PIN_I2S_D1          6   /* codec→ESP：ADC 数据 (DOUT) */

/* 对话按键 */
#define PIN_BUTTON          11
#define BUTTON_ACTIVE_LOW   1   /* 按下接地=1；若硬件为高有效改为 0 */
