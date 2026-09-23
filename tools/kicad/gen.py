# -*- coding: utf-8 -*-
"""Emit KiCad 8 .kicad_sch (+ .kicad_pro + report) from design modules.
Usage: python gen.py   (run from tools/kicad/)
"""
import json
import os
import sys
import uuid as _uuid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from symbols import SYMBOLS, FP_DEFAULT, PITCH, TIP, LEN  # noqa: E402

SHEET = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(SHEET, "..", ".."))
LIB = "spheribot"


def u():
    return str(_uuid.uuid4())


def fp_for(sym, override):
    if override:
        return override
    return FP_DEFAULT.get(sym, "")


def geometry(symname):
    """Return (bw, h, left_pins, right_pins) preserving pin number order per side."""
    s = SYMBOLS[symname]
    L = [p for p in s["pins"] if p[2] == "L"]
    R = [p for p in s["pins"] if p[2] == "R"]
    names = [p[1] for p in s["pins"]] + [s["name"]]
    bw = max(36.0, max(len(n) for n in names) * 1.6 + 14)
    n = max(len(L), len(R), 1)
    h = n * PITCH + 8
    return bw, h, L, R


def pin_local(bw, h, side, idx, count):
    y = -(count - 1) * PITCH / 2 + idx * PITCH
    if side == "L":
        return (-bw / 2 - TIP, y, 0, -1.0)  # x, y, angle, outward_x
    return (bw / 2 + TIP, y, 180, 1.0)


def esc(s):
    return s.replace("\\", "\\\\").replace('"', '\\"')


def validate(PARTS, BLOCKS, NETMAP, NC, tag):
    errs = []
    placed = []
    for name, x0, y0, step, refs in BLOCKS:
        for i, r in enumerate(refs):
            if r not in PARTS:
                errs.append(f"{tag}: block {name} refs unknown part {r}")
                continue
            placed.append(r)
            if placed.count(r) > 1:
                errs.append(f"{tag}: {r} placed twice")
    for r in PARTS:
        if r not in placed:
            errs.append(f"{tag}: {r} not placed in any block")
    nc = set(NC)
    for (r, p), net in NETMAP.items():
        if r not in PARTS:
            errs.append(f"{tag}: NETMAP unknown ref {r}")
            continue
        if (r, p) in nc:
            continue
        sym = PARTS[r][0]
        pnums = [pp[0] for pp in SYMBOLS[sym]["pins"]]
        if p not in pnums:
            errs.append(f"{tag}: {r} pin {p} not in symbol {sym}")
        if net is None:
            errs.append(f"{tag}: {r}.{p} net is None (use NC set)")
    for (r, p) in nc:
        if r not in PARTS:
            errs.append(f"{tag}: NC unknown ref {r}")
    # full coverage
    for r, (sym, _v, _f) in PARTS.items():
        pnums = [pp[0] for pp in SYMBOLS[sym]["pins"]]
        for p in pnums:
            if (r, p) in nc:
                continue
            if (r, p) not in NETMAP:
                errs.append(f"{tag}: MISSING net for {r}.{p}")
    for (r, p) in list(NETMAP):
        if (r, p) in nc:
            continue
    return errs


def emit(project, paper, PARTS, BLOCKS, NETMAP, NC, out_sch, out_pro):
    errs = validate(PARTS, BLOCKS, NETMAP, NC, project)
    if errs:
        print("VALIDATION FAILED:")
        for e in errs:
            print(" -", e)
        sys.exit(1)

    # positions
    pos = {}
    for name, x0, y0, step, refs in BLOCKS:
        for i, r in enumerate(refs):
            pos[r] = (x0 + i * step, y0)

    used_syms = sorted({PARTS[r][0] for r in PARTS})
    root_uuid = u()
    o = []
    o.append('(kicad_sch')
    o.append('\t(version 20231120)')
    o.append('\t(generator "eeschema")')
    o.append('\t(generator_version "8.0")')
    o.append(f'\t(uuid "{root_uuid}")')
    o.append(f'\t(paper "{paper}")')

    # lib_symbols
    o.append('\t(lib_symbols')
    for symname in used_syms:
        s = SYMBOLS[symname]
        bw, h, L, R = geometry(symname)
        lid = f'{LIB}:{symname}'
        o.append(f'\t\t(symbol "{lid}"')
        o.append('\t\t\t(pin_names')
        o.append('\t\t\t\t(offset 1.016)')
        o.append('\t\t\t)')
        o.append('\t\t\t(exclude_from_sim no)')
        o.append('\t\t\t(in_bom yes)')
        o.append('\t\t\t(on_board yes)')
        o.append(f'\t\t\t(property "Reference" "{s["ref"]}"')
        o.append('\t\t\t\t(at 0 0 0)')
        o.append('\t\t\t\t(effects (font (size 1.27 1.27)))')
        o.append('\t\t\t)')
        o.append(f'\t\t\t(property "Value" "{esc(s["name"])}"')
        o.append(f'\t\t\t\t(at 0 {h/2 + 2.54:.2f} 0)')
        o.append('\t\t\t\t(effects (font (size 1.27 1.27)))')
        o.append('\t\t\t)')
        o.append(f'\t\t\t(property "Footprint" ""')
        o.append('\t\t\t\t(at 0 0 0)')
        o.append('\t\t\t\t(effects (font (size 1.27 1.27)) hide yes)')
        o.append('\t\t\t)')
        o.append(f'\t\t\t(symbol "{symname}_0_1"')
        o.append(f'\t\t\t\t(rectangle (start {-bw/2:.2f} {-h/2:.2f}) (end {bw/2:.2f} {h/2:.2f})')
        o.append('\t\t\t\t\t(stroke (width 0.254) (type default))')
        o.append('\t\t\t\t\t(fill (type background))')
        o.append('\t\t\t\t)')
        o.append('\t\t\t)')
        o.append(f'\t\t\t(symbol "{symname}_1_1"')
        for grp, side in ((L, "L"), (R, "R")):
            for i, (num, nm, sd, et) in enumerate(grp):
                px, py, ang, _ox = pin_local(bw, h, side, i, len(grp))
                nm_s = nm if nm else "~"
                o.append(f'\t\t\t\t(pin {et} line')
                o.append(f'\t\t\t\t\t(at {px:.2f} {py:.2f} {ang})')
                o.append(f'\t\t\t\t\t(length {LEN})')
                o.append(f'\t\t\t\t\t(name "{esc(nm_s)}"')
                o.append('\t\t\t\t\t\t(effects (font (size 1.27 1.27)))')
                o.append('\t\t\t\t\t)')
                o.append(f'\t\t\t\t\t(number "{esc(num)}"')
                o.append('\t\t\t\t\t\t(effects (font (size 1.27 1.27)))')
                o.append('\t\t\t\t\t)')
                o.append('\t\t\t\t)')
        o.append('\t\t\t)')
        o.append('\t\t)')
    o.append('\t)')

    # instances + wires + labels + no_connects
    wires = []
    labels = []
    ncs = []
    nets = {}

    for r, (sym, val, fpo) in sorted(PARTS.items()):
        s = SYMBOLS[sym]
        bw, h, L, R = geometry(sym)
        X, Y = pos[r]
        o.append('\t(symbol')
        o.append(f'\t\t(lib_id "{LIB}:{sym}")')
        o.append(f'\t\t(at {X:.2f} {Y:.2f} 0)')
        o.append('\t\t(unit 1)')
        o.append('\t\t(exclude_from_sim no)')
        o.append('\t\t(in_bom yes)')
        o.append('\t\t(on_board yes)')
        o.append('\t\t(dnp no)')
        o.append(f'\t\t(uuid "{u()}")')
        o.append(f'\t\t(property "Reference" "{r}"')
        o.append(f'\t\t\t(at {X:.2f} {Y - h/2 - 3.81:.2f} 0)')
        o.append('\t\t\t(effects (font (size 1.524 1.524)))')
        o.append('\t\t)')
        o.append(f'\t\t(property "Value" "{esc(val)}"')
        o.append(f'\t\t\t(at {X:.2f} {Y + h/2 + 3.81:.2f} 0)')
        o.append('\t\t\t(effects (font (size 1.27 1.27)))')
        o.append('\t\t)')
        fp = fp_for(sym, fpo)
        o.append(f'\t\t(property "Footprint" "{esc(fp)}"')
        o.append(f'\t\t\t(at {X:.2f} {Y:.2f} 0)')
        o.append('\t\t\t(effects (font (size 1.27 1.27)) hide yes)')
        o.append('\t\t)')
        o.append(f'\t\t(property "Datasheet" ""')
        o.append(f'\t\t\t(at {X:.2f} {Y:.2f} 0)')
        o.append('\t\t\t(effects (font (size 1.27 1.27)) hide yes)')
        o.append('\t\t)')
        for num, nm, sd, et in s["pins"]:
            o.append(f'\t\t(pin "{esc(num)}"')
            o.append(f'\t\t\t(uuid "{u()}")')
            o.append('\t\t)')
        o.append('\t\t(instances')
        o.append(f'\t\t\t(project "{project}"')
        o.append(f'\t\t\t\t(path "/{root_uuid}"')
        o.append(f'\t\t\t\t\t(reference "{r}")')
        o.append('\t\t\t\t\t(unit 1)')
        o.append('\t\t\t\t)')
        o.append('\t\t\t)')
        o.append('\t\t)')
        o.append('\t)')

        # connectivity
        for grp, side in ((L, "L"), (R, "R")):
            for i, (num, nm, sd, et) in enumerate(grp):
                px, py, ang, ox = pin_local(bw, h, side, i, len(grp))
                tx, ty = X + px, Y + py
                if (r, num) in NC:
                    ncs.append((tx, ty))
                    continue
                net = NETMAP.get((r, num))
                if net is None:
                    raise SystemExit(f"internal: no net {r}.{num}")
                ex = tx + ox * 5.08
                wires.append(((tx, ty), (ex, ty)))
                lang = 0 if ox > 0 else 180
                just = "left" if ox > 0 else "right"
                labels.append((net, ex, ty, lang, just))
                nets.setdefault(net, []).append(f"{r}.{num}")

    for a, b in wires:
        o.append('\t(wire')
        o.append(f'\t\t(pts (xy {a[0]:.2f} {a[1]:.2f}) (xy {b[0]:.2f} {b[1]:.2f}))')
        o.append('\t\t(stroke (width 0) (type default))')
        o.append(f'\t\t(uuid "{u()}")')
        o.append('\t)')
    for net, x, y, lang, just in labels:
        o.append(f'\t(label "{esc(net)}"')
        o.append(f'\t\t(at {x:.2f} {y:.2f} {lang})')
        o.append('\t\t(effects')
        o.append('\t\t\t(font (size 1.016 1.016))')
        o.append(f'\t\t\t(justify {just})')
        o.append('\t\t)')
        o.append(f'\t\t(uuid "{u()}")')
        o.append('\t)')
    for x, y in ncs:
        o.append('\t(no_connect')
        o.append(f'\t\t(at {x:.2f} {y:.2f})')
        o.append(f'\t\t(uuid "{u()}")')
        o.append('\t)')

    o.append('\t(sheet_instances')
    o.append('\t\t(path "/"')
    o.append('\t\t\t(page "1")')
    o.append('\t\t)')
    o.append('\t)')
    o.append(')')

    os.makedirs(os.path.dirname(out_sch), exist_ok=True)
    with open(out_sch, "w", encoding="utf-8") as f:
        f.write("\n".join(o) + "\n")

    pro = {
        "board": {"design_settings": {}, "layer_presets": [], "viewports": []},
        "boards": [],
        "libraries": {"pinned_footprint_libs": [], "pinned_symbol_libs": []},
        "meta": {"filename": os.path.basename(out_pro), "version": 1},
        "net_settings": {"classes": [{"name": "Default"}]},
        "pcbnew": {"page_layout_descr_file": ""},
        "schematic": {
            "legacy_lib_dir": "",
            "legacy_lib_list": [],
            "meta": {"version": 1},
            "net_format_name": "",
            "spice_current_sheet_as_root": False,
            "spice_external_command": "spice \"%I\"",
            "spice_model_current_sheet_as_root": True,
            "spice_save_all_currents": False,
            "spice_save_all_dissipations": False,
            "spice_save_all_voltages": False,
        },
        "sheets": [[root_uuid, "Root"]],
        "text_variables": {},
    }
    with open(out_pro, "w", encoding="utf-8") as f:
        json.dump(pro, f, indent=2)

    # report
    lines = [f"# {project} netlist report", f"parts={len(PARTS)} nets={len(nets)} nc={len(NC)}", ""]
    for net in sorted(nets):
        lines.append(f"{net}: {', '.join(sorted(nets[net]))}")
    singles = [n for n, v in nets.items() if len(v) == 1]
    if singles:
        lines.append("")
        lines.append("single-pin nets: " + ", ".join(sorted(singles)))
    return "\n".join(lines) + "\n", len(PARTS), len(nets)


def main():
    import design_main as M
    import design_driver as D

    rep1, p1, n1 = emit(
        "spheribot-main", "A1", M.PARTS, M.BLOCKS, M.NETMAP, M.NC,
        os.path.join(ROOT, "kicad", "spheribot-main", "spheribot-main.kicad_sch"),
        os.path.join(ROOT, "kicad", "spheribot-main", "spheribot-main.kicad_pro"),
    )
    open(os.path.join(ROOT, "kicad", "spheribot-main", "netlist_report.txt"), "w", encoding="utf-8").write(rep1)
    rep2, p2, n2 = emit(
        "spheribot-driver", "A1", D.PARTS, D.BLOCKS, D.NETMAP, D.NC,
        os.path.join(ROOT, "kicad", "spheribot-driver", "spheribot-driver.kicad_sch"),
        os.path.join(ROOT, "kicad", "spheribot-driver", "spheribot-driver.kicad_pro"),
    )
    open(os.path.join(ROOT, "kicad", "spheribot-driver", "netlist_report.txt"), "w", encoding="utf-8").write(rep2)
    print(f"OK main: {p1} parts, {n1} nets")
    print(f"OK driver: {p2} parts, {n2} nets")


if __name__ == "__main__":
    main()
