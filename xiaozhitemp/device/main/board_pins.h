#pragma once

/* 引脚单点定义（S2.2）。反接/无效电平时只改本文件。 */

/* OLED SSD1306 I2C (I2C_NUM_0, addr 0x3C) */
#define PIN_OLED_SDA        10
#define PIN_OLED_SCL        9

/* ES8311 I2C (I2C_NUM_1, addr 0x18)
   按模块丝印反标映射：丝印"scl"脚(接GPIO16)实为 SDA，丝印"sck"脚(接GPIO17)实为 SCL。
   实测两种方向均无应答（I2C 扫描总线无设备、命令挂死）→ 接线/供电问题，待硬件确认。
   若接线确认后无应答，交换这两行再烧录。 */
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
