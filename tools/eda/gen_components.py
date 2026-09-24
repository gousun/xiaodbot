# -*- coding: utf-8 -*-
"""Generate plan/components.md — full component tables (per-ref + aggregated)."""
import os
import sys
from collections import OrderedDict

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.abspath(os.path.join(HERE, "..", "kicad")))
sys.path.insert(0, HERE)
from symbols import SYMBOLS, FP_DEFAULT  # noqa: E402
from gen_pinlist import MAIN_MODULES, DRIVER_MODULES  # noqa: E402


def module_map(modules):
    m = {}
    for name, refs in modules:
        short = name.split("（")[0]
        for r in refs:
            m[r] = short
    return m


def fp_for(ref, sym, val, fpo):
    raw = fpo or FP_DEFAULT.get(sym, "")
    fp = raw.split(":")[-1] if raw else ""
    if not fp:
        fp = "0603" if sym in ("R", "C") else "—"
    if sym == "R" and "0.15" in val:
        return "R1206"
    # shorten verbose KiCad footprint names
    for a, b in (
        ("Capacitor_SMD:", ""), ("Resistor_SMD:", ""), ("Package_DFN_QFN:", ""),
        ("Package_TO_SOT_SMD:", ""), ("Package_SO:", ""), ("Diode_SMD:", ""),
        ("LED_SMD:", ""), ("Connector_PinHeader_2.54mm:", ""),
        ("Inductor_SMD:", ""), ("RF_Module:", ""), ("Button_Switch_SMD:", ""),
        ("_1608Metric", ""), ("_2012Metric", ""), ("_3216Metric", ""),
        ("_1EP", "+EP"), ("TerminalBlock:", ""),
    ):
        fp = fp.replace(a, b)
    if len(fp) > 44:
        fp = fp[:41] + "…"
    return fp


def board_tables(mod, title, modules):
    mmap = module_map(modules)
    rows = []
    for ref in sorted(mod.PARTS, key=lambda r: ("".join(c for c in r if not c.isdigit()), int("".join(c for c in r if c.isdigit()) or 0))):
        sym, val, fpo = mod.PARTS[ref]
        rows.append((ref, val, fp_for(ref, sym, val, fpo), mmap.get(ref, "—"), SYMBOLS[sym]["name"]))
    lines = [f"### {title} 明细", "", "| 位号 | 型号/值 | 封装 | 所属模块 | 器件 |", "|---|---|---|---|---|"]
    for r in rows:
        lines.append(f"| {r[0]} | {r[1]} | {r[2]} | {r[3]} | {r[4]} |")
    lines.append("")
    # aggregated
    agg = OrderedDict()
    for ref, val, fp, mod_, sname in rows:
        key = (sname, val, fp)
        agg.setdefault(key, []).append(ref)
    lines.append(f"### {title} 按值汇总（采购/点料）")
    lines.append("")
    lines.append("| 器件 | 型号/值 | 封装 | 数量 | 位号 |")
    lines.append("|---|---|---|---|---|")
    for (sname, val, fp), refs in sorted(agg.items(), key=lambda kv: (kv[0][0], kv[0][1])):
        lines.append(f"| {sname} | {val} | {fp} | {len(refs)} | {', '.join(refs)} |")
    lines.append("")
    return "\n".join(lines), len(rows)


def main():
    import design_main as M
    import design_driver as D
    ntext, n1 = board_tables(M, "主板 spheribot-main", MAIN_MODULES)
    dtext, n2 = board_tables(D, "驱动子板 spheribot-driver", DRIVER_MODULES)
    md = [
        "# Spheribot 元器件清单表",
        "",
        f"共 **{n1 + n2}** 个位号（主板 {n1} + 子板 {n2}）。明细按位号排列，汇总按值合并供采购点料。",
        "阻容默认 0603（0.15Ω 采样电阻为 1206；大 bulk 见封装列）。淘宝关键词见 plan/hardware-schematic.md 采购审查表。",
        "",
        ntext,
        dtext,
    ]
    path = os.path.abspath(os.path.join(HERE, "..", "..", "plan", "components.md"))
    open(path, "w", encoding="utf-8").write("\n".join(md))
    print("written", path, "main", n1, "driver", n2)


if __name__ == "__main__":
    main()
