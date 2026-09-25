# -*- coding: utf-8 -*-
"""Symbol definitions for spheribot KiCad schematics.
pins: (number, name, side 'L'|'R', etype)  etype: I O B T P W U (input/output/bidirectional/tri/passive/power_in/power_out->W)
Coordinate convention (verified against KiCad demo): abs = instance + local, no Y flip.
Left pins: angle 0 (outward -X). Right pins: angle 180 (outward +X). Pitch 5.08.
"""
PITCH = 5.08
TIP = 2.54
LEN = 2.54

def box(ref_prefix, pins, name=None):
    return {"ref": ref_prefix, "pins": pins, "name": name or ref_prefix}

def _rc(n, start=1):
    return [(str(start + i), "", "L" if i % 2 == 0 else "R", "passive") for i in range(n)]

def _rc_named(pairs):
    # pairs: [(num, name)] split L/R alternating by index
    out = []
    for i, (num, nm) in enumerate(pairs):
        out.append((str(num), nm, "L" if i % 2 == 0 else "R", "passive"))
    return out

def dual(name, n, ref):
    return box(ref, [(str(i + 1), name + str(i + 1) if n > 2 else "", "L" if i % 2 == 0 else "R", "passive") for i in range(n)], name)

def r2():
    return box("R", [("1", "", "L", "passive"), ("2", "", "R", "passive")], "R")

def c2():
    return box("C", [("1", "", "L", "passive"), ("2", "", "R", "passive")], "C")

def led():
    return box("D", [("1", "A", "L", "passive"), ("2", "K", "R", "passive")], "LED")

def d2(name="D"):
    return box("D", [("1", "A", "L", "passive"), ("2", "K", "R", "passive")], name)

def tvs():
    return box("D", [("1", "A", "L", "passive"), ("2", "K", "R", "passive")], "TVS")

def l2():
    return box("L", [("1", "", "L", "passive"), ("2", "", "R", "passive")], "L")

def sw2():
    return box("SW", [("1", "A", "L", "passive"), ("2", "B", "R", "passive")], "SW_Push")

def q3(name):
    # SOT-23: 1 Base, 2 Emitter, 3 Collector
    return box("Q", [("1", "B", "L", "input"), ("2", "E", "L", "passive"), ("3", "C", "R", "passive")], name)

def hdr(n, names=None, ref="J"):
    pins = []
    for i in range(n):
        nm = names[i] if names else ""
        side = "L" if i < (n + 1) // 2 else "R"
        pins.append((str(i + 1), nm, side, "passive"))
    # sequential numbering: first half L, second half R — renumber positions by side groups
    L = [p for p in pins if p[2] == "L"]
    R = [p for p in pins if p[2] == "R"]
    return box(ref, L + R, f"HDR{n}")

def simple(ref, name, left, right, etype="passive"):
    pins = [(str(n), nm, "L", etype if not isinstance(etype, dict) else etype.get(n, "passive")) for n, nm in left]
    pins += [(str(n), nm, "R", etype if not isinstance(etype, dict) else etype.get(n, "passive")) for n, nm in right]
    return box(ref, pins, name)

# ---- concrete parts ----
SYMBOLS = {
    "R": r2(),
    "C": c2(),
    "LED": led(),
    "TVS": tvs(),
    "D": d2(),
    "SCHOTTKY": d2("SS34"),
    "L": l2(),
    "SW": sw2(),
    "Q_NPN": q3("MMBT3904"),
    "Q_PNP": q3("MMBT3906"),

    # ESP32-S3-WROOM-1 : physical pins 1..41 (datasheet v1.8)
    "ESP32_S3_WROOM_1": box("U", [
        # left column (power/IO low)
        ("1", "GND", "L", "power_in"), ("2", "3V3", "L", "power_in"), ("3", "EN", "L", "input"),
        ("4", "IO4", "L", "bidirectional"), ("5", "IO5", "L", "bidirectional"),
        ("6", "IO6", "L", "bidirectional"), ("7", "IO7", "L", "bidirectional"),
        ("8", "IO15", "L", "bidirectional"), ("9", "IO16", "L", "bidirectional"),
        ("10", "IO17", "L", "bidirectional"), ("11", "IO18", "L", "bidirectional"),
        ("12", "IO8", "L", "bidirectional"), ("13", "IO19", "L", "bidirectional"),
        ("14", "IO20", "L", "bidirectional"), ("15", "IO3", "L", "bidirectional"),
        ("16", "IO46", "L", "bidirectional"), ("17", "IO9", "L", "bidirectional"),
        ("18", "IO10", "L", "bidirectional"), ("19", "IO11", "L", "bidirectional"),
        ("20", "IO12", "L", "bidirectional"),
        # right column
        ("21", "IO13", "R", "bidirectional"), ("22", "IO14", "R", "bidirectional"),
        ("23", "IO21", "R", "bidirectional"), ("24", "IO47", "R", "bidirectional"),
        ("25", "IO48", "R", "bidirectional"), ("26", "IO45", "R", "bidirectional"),
        ("27", "IO0", "R", "bidirectional"), ("28", "IO35", "R", "bidirectional"),
        ("29", "IO36", "R", "bidirectional"), ("30", "IO37", "R", "bidirectional"),
        ("31", "IO38", "R", "bidirectional"), ("32", "IO39", "R", "bidirectional"),
        ("33", "IO40", "R", "bidirectional"), ("34", "IO41", "R", "bidirectional"),
        ("35", "IO42", "R", "bidirectional"), ("36", "IO44", "R", "bidirectional"),
        ("37", "IO43", "R", "bidirectional"), ("38", "IO2", "R", "bidirectional"),
        ("39", "IO1", "R", "bidirectional"), ("40", "GND", "R", "power_in"),
        ("41", "EPAD", "R", "power_in"),
    ], "ESP32-S3-WROOM-1-N16R8"),

    # BQ24075 RGY QFN-16 (+EPAD) — pin numbers verified from datasheet text
    "BQ24075": box("U", [
        ("1", "TS", "L", "input"), ("2", "BAT", "L", "passive"), ("3", "BAT", "L", "passive"),
        ("4", "CE", "L", "input"), ("5", "EN2", "L", "input"), ("6", "EN1", "L", "input"),
        ("7", "PGOOD", "R", "open_collector"), ("8", "GND", "R", "power_in"),
        ("9", "CHG", "R", "open_collector"), ("10", "OUT", "R", "power_out"),
        ("11", "OUT", "R", "power_out"), ("12", "ILIM", "R", "passive"),
        ("13", "IN", "R", "power_in"), ("14", "TMR", "R", "passive"),
        ("15", "SYSOFF", "R", "input"), ("16", "ISET", "R", "passive"),
        ("17", "EPAD", "R", "power_in"),
    ], "BQ24075"),

    # TPS562201 SOT-23-6 — verified: 1 GND 2 SW 3 VIN 4 VFB 5 EN 6 VBST
    "TPS562201": box("U", [
        ("1", "GND", "L", "power_in"), ("2", "SW", "L", "passive"), ("3", "VIN", "L", "power_in"),
        ("4", "VFB", "R", "input"), ("5", "EN", "R", "input"), ("6", "VBST", "R", "passive"),
    ], "TPS562201"),

    # AP2112K-3.3 SOT-23-5 — verified: 1 VIN 2 GND 3 EN 4 NC 5 VOUT
    "AP2112K": box("U", [
        ("1", "VIN", "L", "power_in"), ("2", "GND", "L", "power_in"), ("3", "EN", "L", "input"),
        ("4", "NC", "R", "passive"), ("5", "VOUT", "R", "power_out"),
    ], "AP2112K-3.3"),

    # ES8311 QFN-20 + EPAD — datasheet verified
    "ES8311": box("U", [
        ("1", "CCLK", "L", "input"), ("2", "MCLK", "L", "input"), ("3", "PVDD", "L", "power_in"),
        ("4", "DVDD", "L", "power_in"), ("5", "DGND", "L", "power_in"), ("6", "SCLK", "L", "input"),
        ("7", "ASDOUT", "L", "output"), ("8", "LRCK", "L", "input"), ("9", "DSDIN", "L", "input"),
        ("10", "AGND", "L", "power_in"), ("11", "AVDD", "L", "power_in"),
        ("12", "OUTP", "R", "output"), ("13", "OUTN", "R", "output"),
        ("14", "DACVREF", "R", "passive"), ("15", "ADCVREF", "R", "passive"),
        ("16", "VMID", "R", "passive"), ("17", "MIC1N", "R", "input"),
        ("18", "MIC1P", "R", "input"), ("19", "CDATA", "R", "bidirectional"),
        ("20", "CE", "R", "input"), ("21", "EPAD", "R", "power_in"),
    ], "ES8311"),

    # PAM8302A MSOP-8 — KiCad official lib verified
    "PAM8302A": box("U", [
        ("1", "~SD", "L", "input"), ("2", "NC", "L", "passive"), ("3", "IN+", "L", "input"),
        ("4", "IN-", "L", "input"),
        ("5", "OUT+", "R", "output"), ("6", "VDD", "R", "power_in"),
        ("7", "GND", "R", "power_in"), ("8", "OUT-", "R", "output"),
    ], "PAM8302A"),

    # MAX17048 TDFN-8 — datasheet verified
    "MAX17048": box("U", [
        ("1", "CTG", "L", "power_in"), ("2", "CELL", "L", "passive"), ("3", "VDD", "L", "power_in"),
        ("4", "GND", "L", "power_in"),
        ("5", "ALRT", "R", "open_collector"), ("6", "QSTRT", "R", "input"),
        ("7", "SCL", "R", "input"), ("8", "SDA", "R", "bidirectional"),
    ], "MAX17048"),

    # USBLC6-2SC6 SOT-23-6
    "USBLC6": box("U", [
        ("1", "IO1", "L", "bidirectional"), ("2", "GND", "L", "power_in"), ("3", "IO2", "L", "bidirectional"),
        ("4", "IO3", "R", "bidirectional"), ("5", "VBUS", "R", "power_in"), ("6", "IO4", "R", "bidirectional"),
    ], "USBLC6-2SC6"),

    # PCA9685 TSSOP-28 — KiCad official Driver_LED verified: no RES, no V+
    "PCA9685": box("U", [
        ("1", "A0", "L", "input"), ("2", "A1", "L", "input"), ("3", "A2", "L", "input"),
        ("4", "A3", "L", "input"), ("5", "A4", "L", "input"),
        ("6", "LED0", "L", "output"), ("7", "LED1", "L", "output"), ("8", "LED2", "L", "output"),
        ("9", "LED3", "L", "output"), ("10", "LED4", "L", "output"), ("11", "LED5", "L", "output"),
        ("12", "LED6", "L", "output"), ("13", "LED7", "L", "output"),
        ("14", "VSS", "L", "power_in"),
        ("15", "LED8", "R", "output"), ("16", "LED9", "R", "output"), ("17", "LED10", "R", "output"),
        ("18", "LED11", "R", "output"), ("19", "LED12", "R", "output"), ("20", "LED13", "R", "output"),
        ("21", "LED14", "R", "output"), ("22", "LED15", "R", "output"),
        ("23", "~OE", "R", "input"), ("24", "A5", "R", "input"), ("25", "EXTCLK", "R", "input"),
        ("26", "SCL", "R", "input"), ("27", "SDA", "R", "bidirectional"), ("28", "VDD", "R", "power_in"),
    ], "PCA9685"),

    # DRV8833 HTSSOP-16 (PWP) + EPAD — datasheet verified: GND=11
    "DRV8833": box("U", [
        ("1", "AISEN", "L", "passive"), ("2", "AOUT2", "L", "output"), ("3", "BOUT2", "L", "output"),
        ("4", "BISEN", "L", "passive"), ("5", "BOUT1", "L", "output"), ("6", "nFAULT", "L", "open_collector"),
        ("7", "BIN1", "L", "input"), ("8", "BIN2", "L", "input"),
        ("9", "VCP", "R", "passive"), ("10", "VM", "R", "power_in"), ("11", "GND", "R", "power_in"),
        ("12", "VINT", "R", "passive"), ("13", "AIN2", "R", "input"), ("14", "AIN1", "R", "input"),
        ("15", "nSLEEP", "R", "input"), ("16", "AOUT1", "R", "output"), ("17", "EPAD", "R", "power_in"),
    ], "DRV8833"),

    # MT3608 SOT-23-6 — datasheet: 1 SW 2 GND 3 FB 4 EN 5 IN 6 NC
    "MT3608": box("U", [
        ("1", "SW", "L", "passive"), ("2", "GND", "L", "power_in"), ("3", "FB", "L", "input"),
        ("4", "EN", "R", "input"), ("5", "IN", "R", "power_in"), ("6", "NC", "R", "passive"),
    ], "MT3608"),

    # TPS54331 SO-8 PowerPAD — datasheet Table 5-1 verified
    "TPS54331": box("U", [
        ("1", "BOOT", "L", "passive"), ("2", "VIN", "L", "power_in"),
        ("3", "EN", "L", "input"), ("4", "SS", "L", "passive"),
        ("5", "VFB", "R", "input"), ("6", "COMP", "R", "passive"),
        ("7", "GND", "R", "power_in"), ("8", "PH", "R", "passive"),
        ("9", "EPAD", "R", "power_in"),
    ], "TPS54331"),

    # AMS1117/LM1117 SOT-223 — datasheet Table 6-1 verified: 1 GND, 2 VOUT(+TAB), 3 VIN
    "AMS1117": box("U", [
        ("1", "GND", "L", "power_in"), ("3", "VIN", "L", "power_in"),
        ("2", "VOUT", "R", "power_out"),
    ], "AMS1117-3.3"),

    # Electret mic 2-wire
    "MIC": box("MK", [("1", "OUT", "L", "input"), ("2", "GND", "R", "power_in")], "Electret"),

    # USB-C 16pin (USB2.0) — nets assigned per design; footprint part-specific (README note)
    "USB_C_16": box("J", [
        ("1", "GND", "L", "power_in"), ("2", "GND", "L", "power_in"), ("3", "GND", "L", "power_in"),
        ("4", "GND", "L", "power_in"), ("5", "VBUS", "L", "power_in"), ("6", "VBUS", "L", "power_in"),
        ("7", "VBUS", "L", "power_in"), ("8", "VBUS", "L", "power_in"),
        ("9", "CC1", "R", "passive"), ("10", "CC2", "R", "passive"),
        ("11", "DP1", "R", "bidirectional"), ("12", "DM1", "R", "bidirectional"),
        ("13", "DP2", "R", "bidirectional"), ("14", "DM2", "R", "bidirectional"),
        ("15", "SBU1", "R", "passive"), ("16", "SBU2", "R", "passive"),
    ], "USB_C_16P"),

    "HDR_8": hdr(8, ["1", "2", "3", "4", "5", "6", "7", "8"]),
    "HDR_10": hdr(10, [str(i + 1) for i in range(10)]),
    "HDR_16": hdr(16, [str(i + 1) for i in range(16)]),
    "HDR_2": hdr(2, ["1", "2"]),
    "HDR_3": hdr(3, ["1", "2", "3"]),
}

FP_DEFAULT = {
    "R": "Resistor_SMD:R_0603_1608Metric",
    "C": "Capacitor_SMD:C_0603_1608Metric",
    "LED": "LED_SMD:LED_0603_1608Metric",
    "TVS": "Diode_SMD:D_SMA",
    "D": "Diode_SMD:D_SOD-323",
    "SCHOTTKY": "Diode_SMD:D_SMA",
    "L": "Inductor_SMD:L_4x4mm",
    "SW": "Button_Switch_SMD:SW_SPST_TL3342",
    "Q_NPN": "Package_TO_SOT_SMD:SOT-23",
    "Q_PNP": "Package_TO_SOT_SMD:SOT-23",
    "ESP32_S3_WROOM_1": "RF_Module:ESP32-S3-WROOM-1",  # value overridden per design (N16R8)
    "BQ24075": "Package_DFN_QFN:QFN-16-1EP_3x3mm_P0.5mm_EP1.7x1.7mm",
    "TPS562201": "Package_TO_SOT_SMD:SOT-23-6",
    "AP2112K": "Package_TO_SOT_SMD:SOT-23-5",
    "ES8311": "Package_DFN_QFN:QFN-20-1EP_3x3mm_P0.5mm_EP1.7x1.7mm",
    "PAM8302A": "Package_SO:MSOP-8_3x3mm_P0.65mm",
    "MAX17048": "Package_DFN_QFN:WDFN-8-1EP_2x3mm_P0.5mm_EP0.4x1.6mm",
    "USBLC6": "Package_TO_SOT_SMD:SOT-23-6",
    "PCA9685": "Package_SO:TSSOP-28_4.4x9.7mm_P0.65mm",
    "DRV8833": "Package_SO:HTSSOP-16-1EP_4.4x5mm_P0.65mm_EP2.4x5mm",
    "TPS54331": "SO-8 PowerPAD (DDA)",
    "AMS1117": "SOT-223-3 Tab=VOUT",
    "MT3608": "Package_TO_SOT_SMD:SOT-23-6",
    "MIC": "TerminalBlock:TerminalBlock_bornier-2_P5.08mm",
    "USB_C_16": "Connector_USB:USB_C_Receptacle_HRO_TYPE-C-31-M-12",
    "HDR_8": "Connector_PinHeader_2.54mm:PinHeader_1x08_P2.54mm_Vertical",
    "HDR_10": "Connector_PinHeader_2.54mm:PinHeader_1x10_P2.54mm_Vertical",
    "HDR_16": "Connector_PinHeader_2.54mm:PinHeader_2x08_P2.54mm_Vertical",
    "HDR_2": "Connector_PinHeader_2.54mm:PinHeader_1x02_P2.54mm_Vertical",
    "HDR_3": "Connector_PinHeader_2.54mm:PinHeader_1x03_P2.54mm_Vertical",
}
