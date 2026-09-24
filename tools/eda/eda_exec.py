#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Execute a JS file against the EasyEDA bridge. Usage: eda_exec.py script.js"""
import json
import sys
import urllib.request

BRIDGE = "http://127.0.0.1:49620"


def main():
    if len(sys.argv) < 2:
        print("usage: eda_exec.py script.js")
        sys.exit(2)
    code = open(sys.argv[1], encoding="utf-8").read().strip()
    # Bridge expects the function BODY only (wrapped as async function(eda){...} internally).
    if code.startswith("async function"):
        start = code.find("{")
        end = code.rfind("}")
        if start != -1 and end > start:
            code = code[start + 1 : end]
    payload = json.dumps({"code": code}).encode("utf-8")
    req = urllib.request.Request(
        BRIDGE + "/execute",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        resp = urllib.request.urlopen(req, timeout=120)
    except Exception as e:
        print("EXEC_ERROR:", e)
        if hasattr(e, "read"):
            print(e.read().decode("utf-8", "replace"))
        sys.exit(1)
    body = json.loads(resp.read().decode("utf-8"))
    out_path = sys.argv[2] if len(sys.argv) > 2 else None
    if out_path:
        with open(out_path, "w", encoding="utf-8") as f:
            json.dump(body, f, ensure_ascii=False, indent=1)
        print("OK ->", out_path)
    else:
        print(json.dumps(body, ensure_ascii=False, indent=1)[:20000])
    if body.get("error") or body.get("type") == "error":
        sys.exit(1)


if __name__ == "__main__":
    main()
