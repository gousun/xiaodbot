import json, urllib.request, urllib.error
cfg = json.load(open(r"E:\PROJECTS\spheribot\xiaozhitemp\pc\config.json", encoding="utf-8"))
llm = cfg["llm"]
key = llm["api_key"]; base = llm["base_url"].rstrip("/")
cands = ["deepseek-v4-1-flash", "deepseek-v4-flash", "deepseek-v4.1-flash", "deepseek-v3-1-250821"]
for m in cands:
    body = json.dumps({"model": m, "messages": [{"role":"user","content":"hi"}], "max_tokens": 1}).encode()
    req = urllib.request.Request(base + "/chat/completions", data=body, headers={"Authorization":"Bearer "+key, "Content-Type":"application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            d = json.loads(r.read().decode())
            print(m, "-> OK", d.get("model"), (d.get("choices") or [{}])[0].get("message",{}).get("content","")[:20])
    except urllib.error.HTTPError as e:
        msg = e.read().decode("utf-8","replace")[:220]
        print(m, "-> HTTP", e.code, msg)
    except Exception as e:
        print(m, "-> ERR", type(e).__name__, str(e)[:150])