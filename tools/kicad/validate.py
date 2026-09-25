# -*- coding: utf-8 -*-
"""Structural validation for generated schematics."""
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


def parse_sexp(text):
    i, n = 0, len(text)
    depth = 0
    maxd = 0
    while i < n:
        c = text[i]
        if c == "(":
            depth += 1
            maxd = max(maxd, depth)
            i += 1
        elif c == ")":
            depth -= 1
            if depth < 0:
                return False, f"extra ) at {i}"
            i += 1
        elif c == '"':
            i += 1
            while i < n and text[i] != '"':
                if text[i] == "\\":
                    i += 1
                i += 1
            if i >= n:
                return False, "unterminated string"
            i += 1
        else:
            i += 1
    if depth != 0:
        return False, f"unbalanced depth={depth}"
    return True, f"maxdepth={maxd}"


def main():
    root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
    ok_all = True
    for f in [
        "kicad/spheribot-main/spheribot-main.kicad_sch",
        "kicad/spheribot-driver/spheribot-driver.kicad_sch",
    ]:
        path = os.path.join(root, f)
        t = open(path, encoding="utf-8").read()
        ok, msg = parse_sexp(t)
        stats = (
            f"lib_id={t.count('(lib_id')} wires={t.count('(wire')} "
            f"labels={t.count('(label ')} nc={t.count('(no_connect')} bytes={len(t)}"
        )
        print(("OK  " if ok else "FAIL"), f, msg, stats)
        ok_all = ok_all and ok

    import design_main as M
    import design_driver as D

    pairs = [(i, M.NETMAP[("J3", str(i))], D.NETMAP[("J20", str(i))]) for i in range(1, 17)]
    allowed = {
        ("5V", "5V"), ("GND", "GND"),
        ("I2C_SCL", "I2C_SCL"), ("I2C_SDA", "I2C_SDA"),
        ("AMP_SD", "AMP_SD"), ("LED_K", "LED_K"),
    }
    mismatch = []
    for i, a, b in pairs:
        if a.startswith("NC_") and b.startswith("NC_"):
            continue
        if (a, b) not in allowed and not (i == 11 and b == "nFAULT" and a.startswith("NC_")):
            mismatch.append((i, a, b))
    print("connector J3/J20 mismatches:", mismatch if mismatch else "NONE")
    if mismatch:
        ok_all = False
    print("J3 :", [M.NETMAP[("J3", str(i))] for i in range(1, 17)])
    print("J20:", [D.NETMAP[("J20", str(i))] for i in range(1, 17)])

    # key net spot-checks (main)
    checks = [
        (M.NETMAP[("U2", "8")], "SWB"),
        (M.NETMAP[("U2", "5")], "FB_N"),
        (M.NETMAP[("U8", "3")], "3V3"),
        (M.NETMAP[("U8", "2")], "BAT"),
        (M.NETMAP[("U1", "38")], "TILT"),
        (M.NETMAP[("U1", "36")], "I2S_BCLK"),
        (M.NETMAP[("U1", "37")], "I2S_MCLK"),
        (M.NETMAP[("U1", "44" if False else "40")], "GND"),
        (M.NETMAP[("U2", "2")], "BAT"),
        (M.NETMAP[("U3", "3")], "5V"),
        (D.NETMAP[("U10", "10")], "5V"),
        (D.NETMAP[("U11", "6")], "SERVO1"),
        (D.NETMAP[("U12", "6")], "AIN1"),
        (D.NETMAP[("U10", "16")], "MA1"),
        (D.NETMAP[("U13", "5")], "3V3"),
        (D.NETMAP[("J23", "2")], "5V"),
    ]
    bad = [(got, exp) for got, exp in checks if got != exp]
    print("spot checks:", "ALL OK" if not bad else bad)
    if bad:
        ok_all = False

    # single-pin net guard (intentional singles are whitelisted)
    SINGLE_OK = {"SPARE48"}
    for board_mod, name in ((M, "main"), (D, "driver")):
        counts = {}
        for (r, p), net in board_mod.NETMAP.items():
            if net is None or (r, p) in set(map(tuple, board_mod.NC)):
                continue
            counts.setdefault(net, []).append(f"{r}.{p}")
        singles = [n for n, v in counts.items() if len(v) < 2 and n not in SINGLE_OK]
        print(f"{name} single-pin nets:", singles if singles else "NONE")
        if singles:
            ok_all = False

    sys.exit(0 if ok_all else 1)


if __name__ == "__main__":
    main()
