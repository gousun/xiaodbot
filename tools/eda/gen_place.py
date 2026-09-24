# -*- coding: utf-8 -*-
"""Generate EasyEDA placement chunk scripts from KiCad design data + devmap."""
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.abspath(os.path.join(HERE, "..", "kicad")))

R_KEY = {
    "1.8k 1%": "R1K8", "3.3k": "R3K3", "10k": "R10K", "5.1k": "R5K1",
    "4.7k": "R4K7", "22": "R22", "22R": "R22", "1k": "R1K", "470": "R470",
    "2.2k": "R2K2", "100k": "R100K", "33.2k 1%": "R33K2", "73.2k 1%": "R73K2",
    "0.15 1%": "RSENSE_1206", "10.2k 1%": "R10K", "3.09k 1%": "R3K3",
}
C_KEY = {
    "0.1uF": "C100N", "1uF": "C1U", "2.2uF": "C2U2", "4.7uF": "C4U7",
    "10uF": "C10U", "22uF": "C22U", "100uF": "C100U", "0.01uF": "C10N",
}
SYM_KEY = {
    "USB_C_16": "USBC", "BQ24075": "BQ24075", "TPS562201": "TPS562201",
    "AP2112K": "AP2112", "ESP32_S3_WROOM_1": "MCU", "ES8311": "ES8311",
    "PAM8302A": "PAM8302", "MAX17048": "MAX17048", "USBLC6": "USBLC6",
    "PCA9685": "PCA9685", "DRV8833": "DRV8833", "MT3608": "MT3608",
    "MIC": "MIC", "LED": "LED", "Q_NPN": "MMBT3904", "Q_PNP": "MMBT3906",
    "SCHOTTKY": "SS34", "SW": "SW_BTN",
}


def key_for(ref, sym, val, fpo):
    if sym == "R":
        return R_KEY.get(val, "R10K")
    if sym == "C":
        k = C_KEY.get(val, "C100N")
        if val == "10uF" and fpo and "0805" in fpo:
            return "C10U_0805"
        return k
    if sym == "TVS":
        return "TVS_MOT" if ref in ("D3", "D4") else "TVS_USB"
    if sym == "L":
        return "L2_BUCK" if ref == "L2" else "L1_BOOST"
    if sym == "HDR_2":
        return "BAT_PH2" if ref in ("J2", "J6") else "MOTOR_PH2"
    if sym == "HDR_3":
        return "SERVO_PH3"
    if sym == "HDR_8":
        return "HDR1x8"
    if sym == "HDR_16":
        return "HDR2x8"
    return SYM_KEY.get(sym, "R10K")


def build_items(mod):
    pos = {}
    for name, x0, y0, step, refs in mod.BLOCKS:
        for i, r in enumerate(refs):
            pos[r] = (x0 + i * step, y0)
    items = []
    for r, (sym, val, fpo) in mod.PARTS.items():
        x, y = pos[r]
        items.append({
            "r": r,
            "v": val if sym != "SW" or r != "SW1" else "SW-520D",
            "k": key_for(r, sym, val, fpo),
            "x": round(x * 3.937),
            "y": round((520 - y) * 3.937),
        })
    return items


TPL = """const DEV={dev};
const ITEMS={items};
const out=[];
for (const it of ITEMS) {{
  const d=DEV[it.k];
  if (!d) {{ out.push({{ref:it.r,error:'no dev '+it.k}}); continue; }}
  try {{
    const c=await eda.sch_PrimitiveComponent.create({{libraryUuid:d.libraryUuid,uuid:d.uuid}},it.x,it.y,'',0,false,true,true);
    if (!c) {{ out.push({{ref:it.r,error:'create null'}}); continue; }}
    const id=c.getState_PrimitiveId();
    try {{ await eda.sch_PrimitiveComponent.modify(id,{{designator:it.r,name:it.v}}); }} catch(e) {{}}
    const pins=await c.getAllPins();
    const plist=[];
    for (const p of (pins||[])) {{
      let n,x,y;
      try {{ n=p.getState_PinNumber(); }} catch(e) {{ n='?'; }}
      try {{ x=(typeof p.getState_X==='function')?p.getState_X():(typeof p.getState_PinX==='function'?p.getState_PinX():null); }} catch(e) {{ x=null; }}
      try {{ y=(typeof p.getState_Y==='function')?p.getState_Y():(typeof p.getState_PinY==='function'?p.getState_PinY():null); }} catch(e) {{ y=null; }}
      plist.push({{n:String(n),x:x,y:y}});
    }}
    out.push({{ref:it.r,id:id,k:it.k,pins:plist}});
  }} catch(e) {{ out.push({{ref:it.r,error:String(e).slice(0,120)}}); }}
}}
return out;"""


def emit(name, items, devmap):
    used = sorted({it["k"] for it in items})
    dev = {k: devmap[k] for k in used if k in devmap}
    for it in items:
        if it["k"] not in dev:
            print("WARN missing devmap", it["r"], it["k"])
    chunks = [items[i:i + 8] for i in range(0, len(items), 8)]
    fnames = []
    for i, ch in enumerate(chunks):
        js = TPL.format(dev=json.dumps(dev, ensure_ascii=False), items=json.dumps(ch, ensure_ascii=False))
        fn = os.path.join(HERE, f"place_{name}_{i:02d}.js")
        open(fn, "w", encoding="utf-8").write(js)
        fnames.append(fn)
    return fnames


def main():
    import design_main as M
    import design_driver as D
    devmap = json.load(open(os.path.join(HERE, "devmap.json"), encoding="utf-8"))
    mi = build_items(M)
    di = build_items(D)
    json.dump({"main": mi, "driver": di}, open(os.path.join(HERE, "place_items.json"), "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print("main items", len(mi), "driver items", len(di))
    f1 = emit("main", mi, devmap)
    f2 = emit("driver", di, devmap)
    print("chunks:", len(f1) + len(f2))


if __name__ == "__main__":
    main()
