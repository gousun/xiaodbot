# -*- coding: utf-8 -*-
"""Generate wire+netlabel chunk scripts for a board from design netmap + pin coords."""
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.abspath(os.path.join(HERE, "..", "kicad")))

TPL = """const ITEMS={items};
const out=[]; let ok=0, err=0;
for (const it of ITEMS) {{
  try {{
    const w = await eda.sch_PrimitiveWire.create([it.x1,it.y1,it.x2,it.y2], it.net, '#008800', 3);
    if (w) {{ ok++; }} else {{ err++; out.push({{ref:it.ref,pin:it.pin,e:'wire null'}}); }}
  }} catch(e) {{ err++; out.push({{ref:it.ref,pin:it.pin,e:String(e).slice(0,80)}}); }}
}}
return {{ok:ok, err:err, fails:out.slice(0,10)}};"""

# UCB11L69P16 USB-C symbol uses standard Type-C A/B pin names.
PIN_ALIAS = {
    ("J1", "1"): "A1", ("J1", "2"): "A12", ("J1", "3"): "B1", ("J1", "4"): "B12",
    ("J1", "5"): "A4", ("J1", "6"): "A9", ("J1", "7"): "B4", ("J1", "8"): "B9",
    ("J1", "9"): "A5", ("J1", "10"): "B5", ("J1", "11"): "A6", ("J1", "12"): "A7",
    ("J1", "13"): "B6", ("J1", "14"): "B7", ("J1", "15"): "A8", ("J1", "16"): "B8",
}


def build(board):
    if board == "main":
        import design_main as mod
    else:
        import design_driver as mod
    pins = json.load(open(os.path.join(HERE, f"pins_{board}.json"), encoding="utf-8"))
    nc = set(map(tuple, mod.NC))
    items = []
    missing = []
    for (ref, pin), net in mod.NETMAP.items():
        if (ref, pin) in nc or net is None:
            continue
        info = pins.get(ref)
        if not info:
            missing.append((ref, pin, "no comp"))
            continue
        pin_name = PIN_ALIAS.get((ref, str(pin)), str(pin))
        p = next((q for q in info["pins"] if q["n"] == pin_name), None)
        if not p or p["x"] is None:
            missing.append((ref, pin, "no pin " + pin_name))
            continue
        px, py = p["x"], p["y"]
        cx, cy = info.get("cx", 0) or 0, info.get("cy", 0) or 0
        # fixed 25-unit stub: outside the pin body, inside free space (legacy
        # labels sit at 30+ and 120 — avoid those rings)
        dx = 25 if px >= cx else -25
        items.append({"ref": ref, "pin": pin, "net": net, "x1": px, "y1": py, "x2": px + dx, "y2": py})
    if missing:
        print("MISSING", len(missing), missing[:12])
    # USB-C shield pin (library pin "1") -> GND
    if board == "main":
        j1 = pins.get("J1") or {}
        for q in j1.get("pins") or []:
            if q["n"] == "1" and q.get("x") is not None:
                cx, cy = j1.get("cx", 0), j1.get("cy", 0)
                dx = 120 if q["x"] >= cx else -120
                items.append({"ref": "J1", "pin": "SH", "net": "GND",
                              "x1": q["x"], "y1": q["y"], "x2": q["x"] + dx, "y2": q["y"]})
                break
    chunks = [items[i:i + 40] for i in range(0, len(items), 40)]
    names = []
    for i, ch in enumerate(chunks):
        fn = os.path.join(HERE, f"wire_{board}_{i:02d}.js")
        open(fn, "w", encoding="utf-8").write(TPL.format(items=json.dumps(ch, ensure_ascii=False)))
        names.append(fn)
    json.dump(items, open(os.path.join(HERE, f"wire_items_{board}.json"), "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    return len(items), len(names), missing


def add_centers(board):
    p = os.path.join(HERE, f"pins_{board}.json")
    data = json.load(open(p, encoding="utf-8"))
    for ref, info in data.items():
        ps = [q for q in info.get("pins") or [] if q.get("x") is not None]
        if ps:
            info["cx"] = sum(q["x"] for q in ps) / len(ps)
            info["cy"] = sum(q["y"] for q in ps) / len(ps)
    json.dump(data, open(p, "w", encoding="utf-8"), ensure_ascii=False, indent=1)


if __name__ == "__main__":
    board = sys.argv[1] if len(sys.argv) > 1 else "main"
    add_centers(board)
    n, c, m = build(board)
    print(board, "net-entries", n, "chunks", c, "missing", len(m))
