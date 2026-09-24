# -*- coding: utf-8 -*-
"""Generate plan/pin-connections.md grouped by functional module."""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.abspath(os.path.join(HERE, "..", "kicad")))
from symbols import SYMBOLS  # noqa: E402

J1_ALIAS = {
    "1": "A1(GND)", "2": "A12(GND)", "3": "B1(GND)", "4": "B12(GND)",
    "5": "A4(VBUS)", "6": "A9(VBUS)", "7": "B4(VBUS)", "8": "B9(VBUS)",
    "9": "A5(CC1)", "10": "B5(CC2)", "11": "A6(DP1)", "12": "A7(DM1)",
    "13": "B6(DP2)", "14": "B7(DM2)", "15": "A8(SBU1)", "16": "B8(SBU2)",
    "S": "外壳/SHIELD",
}

MAIN_MODULES = [
    ("1. Type-C 输入与充电（含电池座）",
     ["J1", "U7", "R16", "R17", "D1", "C1", "C2",
      "U2", "R1", "R2", "R3", "R4", "R5", "R6", "R7", "R8",
      "C5", "C6", "C3", "J2"]),
    ("2. 3V3 降压电源（TPS562201 DCDC）",
     ["U3", "L2", "R53", "R54", "C7", "C8", "C9"]),
    ("3. 主控最小系统（ESP32-S3 + USB + 复位/下载）",
     ["U1", "SW2", "SW3", "R12", "C10", "R13", "R14", "R15", "C11", "C12", "C28"]),
    ("4. 音频（ES8311 + 驻极体麦 + PAM8302 功放）",
     ["U4", "C13", "C14", "C15", "C16", "C17",
      "MK1", "R52", "C18", "C19", "C20", "C21", "C22", "C23", "C24", "C25",
      "U5", "R20", "R21", "Q2", "J6", "C26", "C27"]),
    ("5. 显示 GC9A01（含背光驱动与复位 RC）",
     ["J4", "R22", "C30", "Q1", "R18"]),
    ("6. 摄像头 OV5640（含 PWDN 下拉）",
     ["J5", "R19"]),
    ("7. 电量计与人机状态（MAX17048 / I2C上拉 / LED / 倾倒开关）",
     ["U8", "R9", "R10", "LED1", "R51", "SW1", "R11", "C31"]),
    ("8. 板间连接（至驱动子板）",
     ["J3"]),
]

DRIVER_MODULES = [
    ("1. 板间连接与本地 3V3 电源",
     ["J20", "U13", "C40", "C41", "C42", "C57", "C58"]),
    ("2. PWM 扩展（PCA9685×2：舵机50Hz + 电机20kHz）",
     ["U11", "U12", "R46", "R47", "R48"]),
    ("3. 电机驱动（DRV8833 + 采样电阻 + 端子）",
     ["U10", "R32", "R33", "C50", "C51", "C52", "R49",
      "C53", "C54", "D3", "D4", "J21", "J22",
      "R38", "R39", "R40", "R41"]),
    ("4. 5V 升压（MT3608 舵机/功放电源）",
     ["U14", "L1", "D2", "R30", "R31", "C55", "C56"]),
    ("5. 舵机输出（4 路信号上拉+串阻+座子）",
     ["J23", "J24", "J25", "J26",
      "R34", "R35", "R36", "R37", "R42", "R43", "R44", "R45"]),
]

NC_HINT = "（NC 不接）"


def pin_display(ref, num, symname):
    if ref == "J1":
        return J1_ALIAS.get(str(num), str(num))
    for n, nm, side, et in SYMBOLS[symname]["pins"]:
        if n == str(num):
            return f"{num} {nm}" if nm else str(num)
    return str(num)


def comp_block(mod, ref, nets, nc):
    sym, val, fpo = mod.PARTS[ref]
    s = SYMBOLS[sym]
    lines = [f"#### {ref} — {s['name']}（值：{val}）", "",
             "| 引脚 | 引脚名 | 连接到（网络） |", "|---|---|---|"]
    for num, nm, side, et in s["pins"]:
        key = (ref, str(num))
        if key in nc:
            net = NC_HINT
        else:
            net = mod.NETMAP.get(key)
            if net is None:
                net = "?? 未定义"
            else:
                nets.setdefault(net, []).append(f"{ref}.{pin_display(ref, num, sym)}")
        disp = pin_display(ref, num, sym)
        parts = disp.split(" ", 1)
        pnum = parts[0]
        pname = parts[1] if len(parts) > 1 else ""
        lines.append(f"| {pnum} | {pname} | {net} |")
    lines.append("")
    return "\n".join(lines)


def board_md(mod, title, modules):
    nc = set(map(tuple, mod.NC))
    nets = {}
    seen = set()
    out = [f"## {title}", ""]
    for mname, refs in modules:
        out.append(f"### {mname}")
        out.append("")
        for r in refs:
            if r not in mod.PARTS:
                out.append(f"> 缺失位号 {r}")
                continue
            if r in seen:
                out.append(f"> 重复位号 {r}")
                continue
            seen.add(r)
            out.append(comp_block(mod, r, nets, nc))
        # module summary: passives list
        plist = [r for r in refs if r in mod.PARTS and SYMBOLS[mod.PARTS[r][0]]["ref"] in ("R", "C", "L", "D", "LED")]
        if plist:
            vals = ", ".join(f"{r}={mod.PARTS[r][1]}" for r in plist)
            out.append(f"**本模块阻容/小件速查**：{vals}")
            out.append("")
    leftover = [r for r in mod.PARTS if r not in seen]
    if leftover:
        out.append("### 未归类")
        out.append("")
        for r in leftover:
            out.append(comp_block(mod, r, nets, nc))
    out.append(f"### {title} — 网络索引（画网络标签用）")
    out.append("")
    out.append("| 网络 | 连接的引脚 |")
    out.append("|---|---|")
    for net in sorted(nets):
        out.append(f"| {net} | {', '.join(sorted(nets[net]))} |")
    out.append("")
    return "\n".join(out)


def main():
    import design_main as M
    import design_driver as D
    md = [
        "# Spheribot 元器件引脚连接表（按模块分组 · 手工绘制用）",
        "",
        "来源：plan/hardware-schematic.md 网表。同名网络标签 = 电气连接；阻容已归入所属模块小节，节末附本模块阻容速查。",
        "J1 为 Type-C 库符号（A/B 行编号）。",
        "",
        board_md(M, "一、主板 spheribot-main", MAIN_MODULES),
        board_md(D, "二、驱动子板 spheribot-driver", DRIVER_MODULES),
    ]
    path = os.path.abspath(os.path.join(HERE, "..", "..", "plan", "pin-connections.md"))
    open(path, "w", encoding="utf-8").write("\n".join(md))
    print("written", path)


if __name__ == "__main__":
    main()
