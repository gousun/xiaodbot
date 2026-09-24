# -*- coding: utf-8 -*-
"""Generate plan/pin-connections.md from design netlists + symbol pin names."""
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

NC_HINT = "（NC 不接）"


def pin_display(ref, num, symname):
    if ref == "J1":
        return J1_ALIAS.get(str(num), str(num))
    for n, nm, side, et in SYMBOLS[symname]["pins"]:
        if n == str(num):
            return f"{num} {nm}" if nm else str(num)
    return str(num)


def board_md(mod, title):
    out = [f"## {title}", ""]
    nets = {}
    nc = set(map(tuple, mod.NC))
    # sort refs: ICs/modules first-ish by ref prefix then number
    def refkey(r):
        pref = "".join(c for c in r if not c.isdigit())
        num = int("".join(c for c in r if c.isdigit()) or 0)
        return (pref, num)
    for ref in sorted(mod.PARTS, key=refkey):
        sym, val, fpo = mod.PARTS[ref]
        symname = sym
        s = SYMBOLS[symname]
        out.append(f"### {ref} — {s['name']}（值：{val}）")
        out.append("")
        out.append("| 引脚 | 引脚名 | 连接到（网络） |")
        out.append("|---|---|---|")
        for num, nm, side, et in s["pins"]:
            key = (ref, str(num))
            if key in nc:
                net = NC_HINT
            else:
                net = mod.NETMAP.get(key)
                if net is None:
                    net = "?? 未定义"
                else:
                    nets.setdefault(net, []).append(f"{ref}.{pin_display(ref, num, symname)}")
            disp = pin_display(ref, num, symname)
            # split number and name for table
            parts = disp.split(" ", 1)
            pnum = parts[0]
            pname = parts[1] if len(parts) > 1 else ""
            out.append(f"| {pnum} | {pname} | {net} |")
        out.append("")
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
        "# Spheribot 元器件引脚连接表（手工绘制用）",
        "",
        "来源：plan/hardware-schematic.md 网表（与 tools/kicad/design_*.py 一致）。",
        "网络相同 = 电气连接；同名网络标签互连。J1 为 Type-C 库符号（A/B 行编号）。",
        "",
        board_md(M, "一、主板 spheribot-main"),
        board_md(D, "二、驱动子板 spheribot-driver"),
    ]
    path = os.path.abspath(os.path.join(HERE, "..", "..", "plan", "pin-connections.md"))
    open(path, "w", encoding="utf-8").write("\n".join(md))
    print("written", path)


if __name__ == "__main__":
    main()
