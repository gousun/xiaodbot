# -*- coding: utf-8 -*-
"""Compare expected vs on-canvas nets for a board."""
import collections
import json
import sys

board = sys.argv[1] if len(sys.argv) > 1 else "driver"
ok = err = 0
for i in range(12):
    try:
        r = json.load(open(f"tools/eda/wire_{board}_{i:02d}.json", encoding="utf-8")).get("result") or {}
    except FileNotFoundError:
        continue
    ok += r.get("ok", 0)
    err += r.get("err", 0)
exp = collections.Counter(it["net"] for it in json.load(open(f"tools/eda/wire_items_{board}.json", encoding="utf-8")))
act = json.load(open(f"tools/eda/{board}_nets5.json", encoding="utf-8"))["result"]
if board == "main":
    act = json.load(open("tools/eda/main_nets_final.json", encoding="utf-8")) if False else act
act_l = {k.lower(): v for k, v in act.items()}
missing = [orig for orig in exp if orig.lower() not in act_l]
print("created:", ok, "failed:", err)
print("nets on canvas:", len(act), "expected:", len(exp), "missing:", missing)
print("key nets:", {k: act.get(k) for k in ["I2C_SDA", "I2C_SCL", "AMP_SD", "LED_K", "GND", "VSYS", "5V", "nFAULT", "NFAULT"]})
