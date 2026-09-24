# -*- coding: utf-8 -*-
"""Main board design: parts placement + netlist.
NETMAP[(ref, pin)] = net name. NC = explicitly unconnected pins.
Placement blocks: ref lists in row-major order at (x0, y0), step in mm.
"""

BLOCKS = [
    # name, x0, y0, stepx, [refs]
    ("usb", 30, 45, 55, ["J1", "U7", "R16", "R17", "D1", "C1", "C2"]),
    ("charger", 30, 130, 50, ["U2", "R3", "R4", "R5", "R6", "R1", "R2", "R7", "R8", "C5", "C6", "C3", "J2"]),
    ("buck", 30, 215, 50, ["U3", "L2", "R53", "R54", "C7", "C8", "C9"]),
    ("mcu", 30, 310, 45, ["U1", "SW2", "SW3", "R12", "C10", "R13"]),
    ("audio", 420, 45, 50, ["U4", "C13", "C14", "C15", "C16", "C17", "MK1", "R52", "C18", "C19", "C20", "C21", "C22", "C23", "C24", "C25"]),
    ("amp", 420, 180, 50, ["U5", "R20", "R21", "Q2", "J6", "C26", "C27"]),
    ("misc", 420, 280, 50, ["U8", "R9", "R10", "Q1", "R18", "LED1", "R51", "R19", "R11", "C31", "SW1"]),
    ("io", 420, 390, 50, ["J3", "J4", "J5", "R22", "C30", "C11", "C12", "C28"]),
]

# fmt: off
PARTS = {
    # ref: (symbol, value, footprint_override_or_None)
    "J1":  ("USB_C_16", "USB-C", None),
    "U7":  ("USBLC6", "USBLC6-2SC6", None),
    "R16": ("R", "5.1k", None), "R17": ("R", "5.1k", None),
    "D1":  ("TVS", "PESD5V0", None),
    "C1":  ("C", "10uF", None), "C2": ("C", "4.7uF", None),

    "U2":  ("BQ24075", "BQ24075", None),
    "R1":  ("R", "1.8k 1%", None), "R2": ("R", "3.3k", None),
    "R3":  ("R", "10k", None), "R4": ("R", "10k", None), "R5": ("R", "10k", None),
    "R6":  ("R", "10k", None), "R7": ("R", "10k", None), "R8": ("R", "10k", None),
    "C5":  ("C", "10uF", "Capacitor_SMD:C_0805_2012Metric"),
    "C6":  ("C", "0.1uF", None),
    "C3":  ("C", "10uF", "Capacitor_SMD:C_0805_2012Metric"),
    "J2":  ("HDR_2", "BATTERY", None),

    "U3":  ("TPS562201", "TPS562201", None),
    "L2":  ("L", "2.2uH", None),
    "R53": ("R", "33.2k 1%", None), "R54": ("R", "10k 1%", None),
    "C7":  ("C", "0.1uF", None),
    "C8":  ("C", "10uF", None),
    "C9":  ("C", "22uF", "Capacitor_SMD:C_0805_2012Metric"),

    "U1":  ("ESP32_S3_WROOM_1", "ESP32-S3-WROOM-1-N8R8", None),
    "SW2": ("SW", "RESET", None), "SW3": ("SW", "BOOT", None),
    "R12": ("R", "10k", None), "C10": ("C", "1uF", None), "R13": ("R", "10k", None),

    "U4":  ("ES8311", "ES8311", None),
    "C13": ("C", "1uF", None), "C14": ("C", "1uF", None), "C15": ("C", "1uF", None),
    "C16": ("C", "1uF", None), "C17": ("C", "1uF", None),
    "MK1": ("MIC", "ELECTRET", None), "R52": ("R", "2.2k", None),
    "C18": ("C", "1uF", None), "C19": ("C", "1uF", None),
    "C20": ("C", "1uF", None), "C21": ("C", "1uF", None), "C22": ("C", "1uF", None),
    "C23": ("C", "0.1uF", None), "C24": ("C", "0.1uF", None), "C25": ("C", "0.1uF", None),

    "U5":  ("PAM8302A", "PAM8302A", None),
    "R20": ("R", "100k", None), "R21": ("R", "10k", None),
    "Q2":  ("Q_PNP", "MMBT3906", None),
    "J6":  ("HDR_2", "SPK", None),
    "C26": ("C", "10uF", None), "C27": ("C", "0.1uF", None),

    "U8":  ("MAX17048", "MAX17048", None),
    "R9":  ("R", "4.7k", None), "R10": ("R", "4.7k", None),
    "Q1":  ("Q_NPN", "MMBT3904", None), "R18": ("R", "1k", None),
    "LED1":("LED", "GREEN", None), "R51": ("R", "470", None),
    "R19": ("R", "10k", None), "R11": ("R", "10k", None),
    "C31": ("C", "0.1uF", None), "SW1": ("SW", "TILT", None),

    "J3":  ("HDR_16", "BOARD_LINK", None),
    "J4":  ("HDR_8", "GC9A01", None),
    "J5":  ("HDR_16", "OV5640", None),
    "R22": ("R", "10k", None), "C30": ("C", "1uF", None),
    "C11": ("C", "10uF", None), "C12": ("C", "0.1uF", None),
    "C28": ("C", "0.1uF", None),
}
# fmt: on

GND, V3, VBUS, SYS, BAT, S5 = "GND", "3V3", "VBUS", "SYS", "BAT", "5V"

NETMAP = {
    # --- USB / Type-C ---
    ("J1", "1"): GND, ("J1", "2"): GND, ("J1", "3"): GND, ("J1", "4"): GND,
    ("J1", "5"): VBUS, ("J1", "6"): VBUS, ("J1", "7"): VBUS, ("J1", "8"): VBUS,
    ("J1", "9"): "CC1", ("J1", "10"): "CC2",
    ("J1", "11"): "USBDP_A", ("J1", "13"): "USBDP_A",
    ("J1", "12"): "USBDM_A", ("J1", "14"): "USBDM_A",
    ("R16", "1"): "CC1", ("R16", "2"): GND,
    ("R17", "1"): "CC2", ("R17", "2"): GND,
    ("U7", "1"): "USBDP_A", ("U7", "2"): GND, ("U7", "3"): "USBDM_A",
    ("U7", "4"): "USBDM_B", ("U7", "5"): VBUS, ("U7", "6"): "USBDP_B",
    ("D1", "1"): VBUS, ("D1", "2"): GND,
    ("C1", "1"): VBUS, ("C1", "2"): GND,
    ("C2", "1"): VBUS, ("C2", "2"): GND,

    # --- BQ24075 charger ---
    ("U2", "1"): "TS_N", ("U2", "2"): BAT, ("U2", "3"): BAT, ("U2", "4"): "CE_N",
    ("U2", "5"): "EN2_N", ("U2", "6"): "EN1_N",
    ("U2", "7"): "PGOOD", ("U2", "8"): GND, ("U2", "9"): "CHG",
    ("U2", "10"): SYS, ("U2", "11"): SYS, ("U2", "12"): "ILIM_N",
    ("U2", "13"): VBUS, ("U2", "14"): "TMR_N", ("U2", "15"): GND,
    ("U2", "16"): "ISET_N", ("U2", "17"): GND,
    ("R1", "1"): "ISET_N", ("R1", "2"): GND,
    ("R2", "1"): "ILIM_N", ("R2", "2"): GND,
    ("R3", "1"): "EN1_N", ("R3", "2"): V3,
    ("R4", "1"): "EN2_N", ("R4", "2"): GND,
    ("R5", "1"): "CE_N", ("R5", "2"): GND,
    ("R6", "1"): "TS_N", ("R6", "2"): GND,
    ("R7", "1"): "PGOOD", ("R7", "2"): V3,
    ("R8", "1"): "CHG", ("R8", "2"): V3,
    ("C5", "1"): SYS, ("C5", "2"): GND,
    ("C6", "1"): SYS, ("C6", "2"): GND,
    ("C3", "1"): BAT, ("C3", "2"): GND,
    ("J2", "1"): BAT, ("J2", "2"): GND,

    # --- buck 3V3 ---
    ("U3", "1"): GND, ("U3", "2"): "SWB", ("U3", "3"): SYS,
    ("U3", "4"): "FB_N", ("U3", "5"): SYS, ("U3", "6"): "BST_N",
    ("L2", "1"): "SWB", ("L2", "2"): V3,
    ("R53", "1"): V3, ("R53", "2"): "FB_N",
    ("R54", "1"): "FB_N", ("R54", "2"): GND,
    ("C7", "1"): "BST_N", ("C7", "2"): "SWB",
    ("C8", "1"): SYS, ("C8", "2"): GND,
    ("C9", "1"): V3, ("C9", "2"): GND,

    # --- ESP32-S3 module ---
    ("U1", "1"): GND, ("U1", "2"): V3, ("U1", "3"): "EN",
    ("U1", "4"): "CAM_D0", ("U1", "5"): "CAM_D1", ("U1", "6"): "CAM_D2",
    ("U1", "7"): "CAM_D3", ("U1", "8"): "CAM_D4", ("U1", "9"): "CAM_D5",
    ("U1", "10"): "CAM_D6", ("U1", "11"): "CAM_D7", ("U1", "12"): "CAM_PCLK",
    ("U1", "13"): "MOD_DM", ("U1", "14"): "MOD_DP",
    ("U1", "15"): "CHG",  # GPIO3 / module pin15
    ("U1", "16"): None,   # IO46 strapping NC -> use NC set
    ("U1", "17"): "CAM_HREF", ("U1", "18"): "CAM_VSYNC", ("U1", "19"): "CAM_PWDN",
    ("U1", "20"): "LCD_SCK", ("U1", "21"): "LCD_MOSI", ("U1", "22"): "LCD_CS",
    ("U1", "23"): "LCD_DC", ("U1", "24"): "LCD_BL",
    ("U1", "25"): "SPARE48",
    ("U1", "26"): None,
    ("U1", "27"): "BOOT",
    ("U1", "28"): None, ("U1", "29"): None, ("U1", "30"): None,
    ("U1", "31"): "I2S_LRCK", ("U1", "32"): "I2C_SCL", ("U1", "33"): "I2C_SDA",
    ("U1", "34"): "I2S_DSDIN", ("U1", "35"): "I2S_ASDOUT",
    ("U1", "36"): "I2S_BCLK", ("U1", "37"): "I2S_MCLK",
    ("U1", "38"): "TILT", ("U1", "39"): "PGOOD",
    ("U1", "40"): GND, ("U1", "41"): GND,
    ("SW2", "1"): "EN", ("SW2", "2"): GND,
    ("SW3", "1"): "BOOT", ("SW3", "2"): GND,
    ("R12", "1"): "EN", ("R12", "2"): V3,
    ("C10", "1"): "EN", ("C10", "2"): GND,
    ("R13", "1"): "BOOT", ("R13", "2"): V3,

    # USB series R into module: R between USBDP_B/MOD and USBDM_B/MOD
    # (inserted as discrete parts)
    # NOTE: R14/R15 series resistors (22R) — added below in parts as R14/R15 via blocks? they live in mcu block:
    # (declared in PARTS? added here if present)

    # --- ES8311 audio ---
    ("U4", "1"): "I2C_SCL", ("U4", "2"): "I2S_MCLK", ("U4", "3"): V3, ("U4", "4"): V3,
    ("U4", "5"): GND, ("U4", "6"): "I2S_BCLK", ("U4", "7"): "I2S_ASDOUT",
    ("U4", "8"): "I2S_LRCK", ("U4", "9"): "I2S_DSDIN",
    ("U4", "10"): GND, ("U4", "11"): V3,
    ("U4", "12"): "OP1", ("U4", "13"): "ON1",
    ("U4", "14"): "CVREF", ("U4", "15"): "CAREF", ("U4", "16"): "VMID",
    ("U4", "17"): "MIC_N", ("U4", "18"): "MIC_P",
    ("U4", "19"): "I2C_SDA", ("U4", "20"): GND, ("U4", "21"): GND,
    ("C13", "1"): "CVREF", ("C13", "2"): GND,
    ("C14", "1"): "CAREF", ("C14", "2"): GND,
    ("C15", "1"): "VMID", ("C15", "2"): GND,
    ("C16", "1"): "OP1", ("C16", "2"): "AMP_INP",
    ("C17", "1"): "ON1", ("C17", "2"): "AMP_INN",
    ("MK1", "1"): "MIC_BIAS", ("MK1", "2"): GND,
    ("R52", "1"): "MIC_BIAS", ("R52", "2"): V3,
    ("C18", "1"): "MIC_BIAS", ("C18", "2"): "MIC_P",
    ("C19", "1"): "MIC_N", ("C19", "2"): GND,
    ("C20", "1"): V3, ("C20", "2"): GND, ("C21", "1"): V3, ("C21", "2"): GND,
    ("C22", "1"): V3, ("C22", "2"): GND, ("C23", "1"): V3, ("C23", "2"): GND,
    ("C24", "1"): V3, ("C24", "2"): GND, ("C25", "1"): V3, ("C25", "2"): GND,

    # --- amp ---
    ("U5", "1"): "SD_PIN", ("U5", "2"): "NC_U5_2",
    ("U5", "3"): "AMP_INP", ("U5", "4"): "AMP_INN",
    ("U5", "5"): "SPK_A", ("U5", "6"): S5, ("U5", "7"): GND, ("U5", "8"): "SPK_B",
    ("R20", "1"): "SD_PIN", ("R20", "2"): GND,
    ("R21", "1"): "AMP_SD", ("R21", "2"): V3,
    ("Q2", "1"): "AMP_SD", ("Q2", "2"): V3, ("Q2", "3"): "SD_PIN",
    ("J6", "1"): "SPK_A", ("J6", "2"): "SPK_B",
    ("C26", "1"): S5, ("C26", "2"): GND, ("C27", "1"): S5, ("C27", "2"): GND,

    # --- MAX17048 + I2C pulls ---
    ("U8", "1"): GND, ("U8", "2"): "NC_U8_2", ("U8", "3"): BAT, ("U8", "4"): GND,
    ("U8", "5"): "NC_U8_5", ("U8", "6"): GND,
    ("U8", "7"): "I2C_SCL", ("U8", "8"): "I2C_SDA",
    ("R9", "1"): "I2C_SCL", ("R9", "2"): V3,
    ("R10", "1"): "I2C_SDA", ("R10", "2"): V3,

    # --- backlight / status / tilt ---
    ("Q1", "1"): "BL_DRV", ("Q1", "2"): GND, ("Q1", "3"): "BLK",
    ("R18", "1"): "LCD_BL", ("R18", "2"): "BL_DRV",
    ("LED1", "1"): "LED_A", ("LED1", "2"): "LED_K",
    ("R51", "1"): V3, ("R51", "2"): "LED_A",
    ("R19", "1"): "CAM_PWDN", ("R19", "2"): GND,
    ("R11", "1"): "TILT", ("R11", "2"): V3,
    ("C31", "1"): "TILT", ("C31", "2"): GND,
    ("SW1", "1"): "TILT", ("SW1", "2"): GND,

    # --- board link J3 (2x8 per S2.6) ---
    ("J3", "1"): SYS, ("J3", "2"): GND, ("J3", "3"): SYS, ("J3", "4"): GND,
    ("J3", "5"): S5, ("J3", "6"): GND,
    ("J3", "7"): "I2C_SCL", ("J3", "8"): GND,
    ("J3", "9"): "I2C_SDA", ("J3", "10"): GND,
    ("J3", "11"): "NC_J3_11", ("J3", "12"): "NC_J3_12",
    ("J3", "13"): "AMP_SD", ("J3", "14"): "LED_K",
    ("J3", "15"): "NC_J3_15", ("J3", "16"): "NC_J3_16",

    # --- display header J4 (1x8) ---
    ("J4", "1"): V3, ("J4", "2"): GND,
    ("J4", "3"): "LCD_SCK", ("J4", "4"): "LCD_MOSI", ("J4", "5"): "LCD_RES",
    ("J4", "6"): "LCD_DC", ("J4", "7"): "LCD_CS", ("J4", "8"): "BLK",
    ("R22", "1"): V3, ("R22", "2"): "LCD_RES",
    ("C30", "1"): "LCD_RES", ("C30", "2"): GND,

    # --- camera header J5 (2x8 = 16 per S2.5) ---
    ("J5", "1"): "CAM_D0", ("J5", "2"): "CAM_D1", ("J5", "3"): "CAM_D2",
    ("J5", "4"): "CAM_D3", ("J5", "5"): "CAM_D4", ("J5", "6"): "CAM_D5",
    ("J5", "7"): "CAM_D6", ("J5", "8"): "CAM_D7",
    ("J5", "9"): "CAM_PCLK", ("J5", "10"): "CAM_HREF", ("J5", "11"): "CAM_VSYNC",
    ("J5", "12"): "CAM_PWDN",
    ("J5", "13"): "I2C_SDA", ("J5", "14"): "I2C_SCL",
    ("J5", "15"): V3, ("J5", "16"): GND,

    # bulk decoupling
    ("C11", "1"): V3, ("C11", "2"): GND,
    ("C12", "1"): V3, ("C12", "2"): GND,
    ("C28", "1"): V3, ("C28", "2"): GND,
}

# 22R USB series — not in BLOCKS yet: append
BLOCKS.append(("usbr", 30, 400, 45, ["R14", "R15"]))
PARTS["R14"] = ("R", "22", None)
PARTS["R15"] = ("R", "22", None)
NETMAP[("R14", "1")] = "USBDP_B"
NETMAP[("R14", "2")] = "MOD_DP"
NETMAP[("R15", "1")] = "USBDM_B"
NETMAP[("R15", "2")] = "MOD_DM"

NC = {
    ("U1", "16"), ("U1", "26"), ("U1", "28"), ("U1", "29"), ("U1", "30"),
    ("U2", "14"),
    ("U5", "2"),
    ("U8", "2"), ("U8", "5"),
    ("J1", "15"), ("J1", "16"),
    ("J3", "11"), ("J3", "12"), ("J3", "15"), ("J3", "16"),
    ("U1", "25"),  # SPARE48 intentionally unused -> also listed NC? keep net SPARE48 but single-pin; mark NC instead
}
# spare pin: single-pin net is fine for visibility; remove from NC if we want label
NC.discard(("U1", "25"))

# fix: pin16 U1 IO46 and others handled. MOD nets: R14 pin2 -> U1 pin14? NO:
# U1.14 (IO20/D+) must equal MOD_DP net, U1.13 (IO19/D-) = MOD_DM — already in map above.
# Verify mapping: R14.2=MOD_DP and U1.14=MOD_DP need same net — U1.14 currently "MOD_DP"? set below:
NETMAP[("U1", "14")] = "MOD_DP"
NETMAP[("U1", "13")] = "MOD_DM"
