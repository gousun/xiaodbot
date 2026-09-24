# Spheribot 元器件清单表

共 **125** 个位号（主板 77 + 子板 48）。明细按位号排列，汇总按值合并供采购点料。
阻容默认 0603（0.15Ω 采样电阻为 1206；大 bulk 见封装列）。淘宝关键词见 plan/hardware-schematic.md 采购审查表。

### 主板 spheribot-main 明细

| 位号 | 型号/值 | 封装 | 所属模块 | 器件 |
|---|---|---|---|---|
| C1 | 10uF | C_0603 | 1. Type-C 输入与充电 | C |
| C2 | 4.7uF | C_0603 | 1. Type-C 输入与充电 | C |
| C3 | 10uF | C_0805 | 1. Type-C 输入与充电 | C |
| C5 | 10uF | C_0805 | 1. Type-C 输入与充电 | C |
| C6 | 0.1uF | C_0603 | 1. Type-C 输入与充电 | C |
| C7 | 0.1uF | C_0603 | 2. 3V3 降压电源 | C |
| C8 | 10uF | C_0603 | 2. 3V3 降压电源 | C |
| C9 | 22uF | C_0805 | 2. 3V3 降压电源 | C |
| C10 | 1uF | C_0603 | 3. 主控最小系统 | C |
| C11 | 10uF | C_0603 | 3. 主控最小系统 | C |
| C12 | 0.1uF | C_0603 | 3. 主控最小系统 | C |
| C13 | 1uF | C_0603 | 4. 音频 | C |
| C14 | 1uF | C_0603 | 4. 音频 | C |
| C15 | 1uF | C_0603 | 4. 音频 | C |
| C16 | 1uF | C_0603 | 4. 音频 | C |
| C17 | 1uF | C_0603 | 4. 音频 | C |
| C18 | 1uF | C_0603 | 4. 音频 | C |
| C19 | 1uF | C_0603 | 4. 音频 | C |
| C20 | 1uF | C_0603 | 4. 音频 | C |
| C21 | 1uF | C_0603 | 4. 音频 | C |
| C22 | 1uF | C_0603 | 4. 音频 | C |
| C23 | 0.1uF | C_0603 | 4. 音频 | C |
| C24 | 0.1uF | C_0603 | 4. 音频 | C |
| C25 | 0.1uF | C_0603 | 4. 音频 | C |
| C26 | 10uF | C_0603 | 4. 音频 | C |
| C27 | 0.1uF | C_0603 | 4. 音频 | C |
| C28 | 0.1uF | C_0603 | 3. 主控最小系统 | C |
| C30 | 1uF | C_0603 | 5. 显示 GC9A01 | C |
| C31 | 0.1uF | C_0603 | 7. 电量计与人机状态 | C |
| D1 | PESD5V0 | D_SMA | 1. Type-C 输入与充电 | TVS |
| J1 | USB-C | USB_C_Receptacle_HRO_TYPE-C-31-M-12 | 1. Type-C 输入与充电 | USB_C_16P |
| J2 | BATTERY | PinHeader_1x02_P2.54mm_Vertical | 1. Type-C 输入与充电 | HDR2 |
| J3 | BOARD_LINK | PinHeader_2x16_P2.54mm_Vertical | 8. 板间连接 | HDR16 |
| J4 | GC9A01 | PinHeader_2x08_P2.54mm_Vertical | 5. 显示 GC9A01 | HDR8 |
| J5 | OV5640 | PinHeader_2x16_P2.54mm_Vertical | 6. 摄像头 OV5640 | HDR16 |
| J6 | SPK | PinHeader_1x02_P2.54mm_Vertical | 4. 音频 | HDR2 |
| L2 | 2.2uH | L_4x4mm | 2. 3V3 降压电源 | L |
| LED1 | GREEN | LED_0603 | 7. 电量计与人机状态 | LED |
| MK1 | ELECTRET | TerminalBlock_bornier-2_P5.08mm | 4. 音频 | Electret |
| Q1 | MMBT3904 | SOT-23 | 5. 显示 GC9A01 | MMBT3904 |
| Q2 | MMBT3906 | SOT-23 | 4. 音频 | MMBT3906 |
| R1 | 1.8k 1% | R_0603 | 1. Type-C 输入与充电 | R |
| R2 | 3.3k | R_0603 | 1. Type-C 输入与充电 | R |
| R3 | 10k | R_0603 | 1. Type-C 输入与充电 | R |
| R4 | 10k | R_0603 | 1. Type-C 输入与充电 | R |
| R5 | 10k | R_0603 | 1. Type-C 输入与充电 | R |
| R6 | 10k | R_0603 | 1. Type-C 输入与充电 | R |
| R7 | 10k | R_0603 | 1. Type-C 输入与充电 | R |
| R8 | 10k | R_0603 | 1. Type-C 输入与充电 | R |
| R9 | 4.7k | R_0603 | 7. 电量计与人机状态 | R |
| R10 | 4.7k | R_0603 | 7. 电量计与人机状态 | R |
| R11 | 10k | R_0603 | 7. 电量计与人机状态 | R |
| R12 | 10k | R_0603 | 3. 主控最小系统 | R |
| R13 | 10k | R_0603 | 3. 主控最小系统 | R |
| R14 | 22 | R_0603 | 3. 主控最小系统 | R |
| R15 | 22 | R_0603 | 3. 主控最小系统 | R |
| R16 | 5.1k | R_0603 | 1. Type-C 输入与充电 | R |
| R17 | 5.1k | R_0603 | 1. Type-C 输入与充电 | R |
| R18 | 1k | R_0603 | 5. 显示 GC9A01 | R |
| R19 | 10k | R_0603 | 6. 摄像头 OV5640 | R |
| R20 | 100k | R_0603 | 4. 音频 | R |
| R21 | 10k | R_0603 | 4. 音频 | R |
| R22 | 10k | R_0603 | 5. 显示 GC9A01 | R |
| R51 | 470 | R_0603 | 7. 电量计与人机状态 | R |
| R52 | 2.2k | R_0603 | 4. 音频 | R |
| R53 | 33.2k 1% | R_0603 | 2. 3V3 降压电源 | R |
| R54 | 10k 1% | R_0603 | 2. 3V3 降压电源 | R |
| SW1 | TILT | SW_SPST_TL3342 | 7. 电量计与人机状态 | SW_Push |
| SW2 | RESET | SW_SPST_TL3342 | 3. 主控最小系统 | SW_Push |
| SW3 | BOOT | SW_SPST_TL3342 | 3. 主控最小系统 | SW_Push |
| U1 | ESP32-S3-WROOM-1-N8R8 | ESP32-S3-WROOM-1 | 3. 主控最小系统 | ESP32-S3-WROOM-1-N8R8 |
| U2 | BQ24075 | QFN-16-1EP_3x3mm_P0.5mm_EP1.7x1.7mm | 1. Type-C 输入与充电 | BQ24075 |
| U3 | TPS562201 | SOT-23-6 | 2. 3V3 降压电源 | TPS562201 |
| U4 | ES8311 | QFN-20-1EP_3x3mm_P0.5mm_EP1.7x1.7mm | 4. 音频 | ES8311 |
| U5 | PAM8302A | MSOP-8_3x3mm_P0.65mm | 4. 音频 | PAM8302A |
| U7 | USBLC6-2SC6 | SOT-23-6 | 1. Type-C 输入与充电 | USBLC6-2SC6 |
| U8 | MAX17048 | WDFN-8-1EP_2x3mm_P0.5mm_EP0.4x1.6mm | 7. 电量计与人机状态 | MAX17048 |

### 主板 spheribot-main 按值汇总（采购/点料）

| 器件 | 型号/值 | 封装 | 数量 | 位号 |
|---|---|---|---|---|
| BQ24075 | BQ24075 | QFN-16-1EP_3x3mm_P0.5mm_EP1.7x1.7mm | 1 | U2 |
| C | 0.1uF | C_0603 | 9 | C6, C7, C12, C23, C24, C25, C27, C28, C31 |
| C | 10uF | C_0603 | 4 | C1, C8, C11, C26 |
| C | 10uF | C_0805 | 2 | C3, C5 |
| C | 1uF | C_0603 | 12 | C10, C13, C14, C15, C16, C17, C18, C19, C20, C21, C22, C30 |
| C | 22uF | C_0805 | 1 | C9 |
| C | 4.7uF | C_0603 | 1 | C2 |
| ES8311 | ES8311 | QFN-20-1EP_3x3mm_P0.5mm_EP1.7x1.7mm | 1 | U4 |
| ESP32-S3-WROOM-1-N8R8 | ESP32-S3-WROOM-1-N8R8 | ESP32-S3-WROOM-1 | 1 | U1 |
| Electret | ELECTRET | TerminalBlock_bornier-2_P5.08mm | 1 | MK1 |
| HDR16 | BOARD_LINK | PinHeader_2x16_P2.54mm_Vertical | 1 | J3 |
| HDR16 | OV5640 | PinHeader_2x16_P2.54mm_Vertical | 1 | J5 |
| HDR2 | BATTERY | PinHeader_1x02_P2.54mm_Vertical | 1 | J2 |
| HDR2 | SPK | PinHeader_1x02_P2.54mm_Vertical | 1 | J6 |
| HDR8 | GC9A01 | PinHeader_2x08_P2.54mm_Vertical | 1 | J4 |
| L | 2.2uH | L_4x4mm | 1 | L2 |
| LED | GREEN | LED_0603 | 1 | LED1 |
| MAX17048 | MAX17048 | WDFN-8-1EP_2x3mm_P0.5mm_EP0.4x1.6mm | 1 | U8 |
| MMBT3904 | MMBT3904 | SOT-23 | 1 | Q1 |
| MMBT3906 | MMBT3906 | SOT-23 | 1 | Q2 |
| PAM8302A | PAM8302A | MSOP-8_3x3mm_P0.65mm | 1 | U5 |
| R | 1.8k 1% | R_0603 | 1 | R1 |
| R | 100k | R_0603 | 1 | R20 |
| R | 10k | R_0603 | 12 | R3, R4, R5, R6, R7, R8, R11, R12, R13, R19, R21, R22 |
| R | 10k 1% | R_0603 | 1 | R54 |
| R | 1k | R_0603 | 1 | R18 |
| R | 2.2k | R_0603 | 1 | R52 |
| R | 22 | R_0603 | 2 | R14, R15 |
| R | 3.3k | R_0603 | 1 | R2 |
| R | 33.2k 1% | R_0603 | 1 | R53 |
| R | 4.7k | R_0603 | 2 | R9, R10 |
| R | 470 | R_0603 | 1 | R51 |
| R | 5.1k | R_0603 | 2 | R16, R17 |
| SW_Push | BOOT | SW_SPST_TL3342 | 1 | SW3 |
| SW_Push | RESET | SW_SPST_TL3342 | 1 | SW2 |
| SW_Push | TILT | SW_SPST_TL3342 | 1 | SW1 |
| TPS562201 | TPS562201 | SOT-23-6 | 1 | U3 |
| TVS | PESD5V0 | D_SMA | 1 | D1 |
| USBLC6-2SC6 | USBLC6-2SC6 | SOT-23-6 | 1 | U7 |
| USB_C_16P | USB-C | USB_C_Receptacle_HRO_TYPE-C-31-M-12 | 1 | J1 |

### 驱动子板 spheribot-driver 明细

| 位号 | 型号/值 | 封装 | 所属模块 | 器件 |
|---|---|---|---|---|
| C40 | 1uF | C_0603 | 1. 板间连接与本地 3V3 电源 | C |
| C41 | 1uF | C_0603 | 1. 板间连接与本地 3V3 电源 | C |
| C42 | 10uF | C_0603 | 1. 板间连接与本地 3V3 电源 | C |
| C50 | 0.01uF | C_0603 | 3. 电机驱动 | C |
| C51 | 2.2uF | C_0603 | 3. 电机驱动 | C |
| C52 | 10uF | C_0603 | 3. 电机驱动 | C |
| C53 | 0.1uF | C_0603 | 3. 电机驱动 | C |
| C54 | 0.1uF | C_0603 | 3. 电机驱动 | C |
| C55 | 22uF | C_0805 | 4. 5V 升压 | C |
| C56 | 22uF | C_0805 | 4. 5V 升压 | C |
| C57 | 100uF | C_1206 | 1. 板间连接与本地 3V3 电源 | C |
| C58 | 100uF | C_1206 | 1. 板间连接与本地 3V3 电源 | C |
| D2 | SS34 | D_SMA | 4. 5V 升压 | SS34 |
| D3 | P6KE6V8 | D_SMA | 3. 电机驱动 | TVS |
| D4 | P6KE6V8 | D_SMA | 3. 电机驱动 | TVS |
| J20 | BOARD_LINK | PinHeader_2x16_P2.54mm_Vertical | 1. 板间连接与本地 3V3 电源 | HDR16 |
| J21 | MOTOR_L | PinHeader_1x02_P2.54mm_Vertical | 3. 电机驱动 | HDR2 |
| J22 | MOTOR_R | PinHeader_1x02_P2.54mm_Vertical | 3. 电机驱动 | HDR2 |
| J23 | SERVO1 | PinHeader_1x03_P2.54mm_Vertical | 5. 舵机输出 | HDR3 |
| J24 | SERVO2 | PinHeader_1x03_P2.54mm_Vertical | 5. 舵机输出 | HDR3 |
| J25 | SERVO3 | PinHeader_1x03_P2.54mm_Vertical | 5. 舵机输出 | HDR3 |
| J26 | SERVO4 | PinHeader_1x03_P2.54mm_Vertical | 5. 舵机输出 | HDR3 |
| L1 | 6.8uH | L_4x4mm | 4. 5V 升压 | L |
| R30 | 73.2k 1% | R_0603 | 4. 5V 升压 | R |
| R31 | 10k 1% | R_0603 | 4. 5V 升压 | R |
| R32 | 0.15 1% | R1206 | 3. 电机驱动 | R |
| R33 | 0.15 1% | R1206 | 3. 电机驱动 | R |
| R34 | 10k | R_0603 | 5. 舵机输出 | R |
| R35 | 10k | R_0603 | 5. 舵机输出 | R |
| R36 | 10k | R_0603 | 5. 舵机输出 | R |
| R37 | 10k | R_0603 | 5. 舵机输出 | R |
| R38 | 10k | R_0603 | 3. 电机驱动 | R |
| R39 | 10k | R_0603 | 3. 电机驱动 | R |
| R40 | 10k | R_0603 | 3. 电机驱动 | R |
| R41 | 10k | R_0603 | 3. 电机驱动 | R |
| R42 | 1k | R_0603 | 5. 舵机输出 | R |
| R43 | 1k | R_0603 | 5. 舵机输出 | R |
| R44 | 1k | R_0603 | 5. 舵机输出 | R |
| R45 | 1k | R_0603 | 5. 舵机输出 | R |
| R46 | 10k | R_0603 | 2. PWM 扩展 | R |
| R47 | 10k | R_0603 | 2. PWM 扩展 | R |
| R48 | 10k | R_0603 | 2. PWM 扩展 | R |
| R49 | 10k | R_0603 | 3. 电机驱动 | R |
| U10 | DRV8833 | HTSSOP-16-1EP_4.4x5mm_P0.65mm_EP2.4x5mm | 3. 电机驱动 | DRV8833 |
| U11 | PCA9685_U_SV | TSSOP-28_4.4x9.7mm_P0.65mm | 2. PWM 扩展 | PCA9685 |
| U12 | PCA9685_U_MOT | TSSOP-28_4.4x9.7mm_P0.65mm | 2. PWM 扩展 | PCA9685 |
| U13 | AP2112K-3.3 | SOT-23-5 | 1. 板间连接与本地 3V3 电源 | AP2112K-3.3 |
| U14 | MT3608 | SOT-23-6 | 4. 5V 升压 | MT3608 |

### 驱动子板 spheribot-driver 按值汇总（采购/点料）

| 器件 | 型号/值 | 封装 | 数量 | 位号 |
|---|---|---|---|---|
| AP2112K-3.3 | AP2112K-3.3 | SOT-23-5 | 1 | U13 |
| C | 0.01uF | C_0603 | 1 | C50 |
| C | 0.1uF | C_0603 | 2 | C53, C54 |
| C | 100uF | C_1206 | 2 | C57, C58 |
| C | 10uF | C_0603 | 2 | C42, C52 |
| C | 1uF | C_0603 | 2 | C40, C41 |
| C | 2.2uF | C_0603 | 1 | C51 |
| C | 22uF | C_0805 | 2 | C55, C56 |
| DRV8833 | DRV8833 | HTSSOP-16-1EP_4.4x5mm_P0.65mm_EP2.4x5mm | 1 | U10 |
| HDR16 | BOARD_LINK | PinHeader_2x16_P2.54mm_Vertical | 1 | J20 |
| HDR2 | MOTOR_L | PinHeader_1x02_P2.54mm_Vertical | 1 | J21 |
| HDR2 | MOTOR_R | PinHeader_1x02_P2.54mm_Vertical | 1 | J22 |
| HDR3 | SERVO1 | PinHeader_1x03_P2.54mm_Vertical | 1 | J23 |
| HDR3 | SERVO2 | PinHeader_1x03_P2.54mm_Vertical | 1 | J24 |
| HDR3 | SERVO3 | PinHeader_1x03_P2.54mm_Vertical | 1 | J25 |
| HDR3 | SERVO4 | PinHeader_1x03_P2.54mm_Vertical | 1 | J26 |
| L | 6.8uH | L_4x4mm | 1 | L1 |
| MT3608 | MT3608 | SOT-23-6 | 1 | U14 |
| PCA9685 | PCA9685_U_MOT | TSSOP-28_4.4x9.7mm_P0.65mm | 1 | U12 |
| PCA9685 | PCA9685_U_SV | TSSOP-28_4.4x9.7mm_P0.65mm | 1 | U11 |
| R | 0.15 1% | R1206 | 2 | R32, R33 |
| R | 10k | R_0603 | 12 | R34, R35, R36, R37, R38, R39, R40, R41, R46, R47, R48, R49 |
| R | 10k 1% | R_0603 | 1 | R31 |
| R | 1k | R_0603 | 4 | R42, R43, R44, R45 |
| R | 73.2k 1% | R_0603 | 1 | R30 |
| SS34 | SS34 | D_SMA | 1 | D2 |
| TVS | P6KE6V8 | D_SMA | 2 | D3, D4 |
