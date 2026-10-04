import json, sys, threading, urllib.request, urllib.error, tempfile, os, dataclasses
sys.path.insert(0, r"E:\PROJECTS\spheribot\xiaozhitemp\pc")
import ui_server, action_model
from memory_store import MemoryStore

class FakePipe:
    def process(self, text, **kw):
        return {"input_text": text, "hit": True, "reply_text": "你好呀",
                "action": action_model.builtin_actions()["wave"], "used_agent": False,
                "package": {"type": "reply.package", "proto": 1}, "trace": [], "latency_ms": 5}
    def record_satisfaction(self, mid, ok, feedback=""): return {"ok": True, "regenerated": False, "memory_id": mid}
    def maybe_run_idle(self, now=None): return None
    def stats(self): return {"processed": 1}
class FakeAgent:
    def organize(self, trigger="idle"): return {"summary": "ok", "changes": [], "trigger": trigger}

tmp = tempfile.TemporaryDirectory()
store = MemoryStore(os.path.join(tmp.name, "m.db"))
ctx = {"pipeline": FakePipe(), "store": store, "agent": FakeAgent(), "laya_health": {"ok": True}}
srv = ui_server.make_server("127.0.0.1", 0, ctx)
port = srv.server_address[1]
threading.Thread(target=srv.serve_forever, daemon=True).start()
base = "http://127.0.0.1:%d" % port
def call(path, data=None):
    req = urllib.request.Request(base+path, data=(json.dumps(data).encode() if data is not None else None),
                                 headers={"Content-Type":"application/json"})
    try:
        with urllib.request.urlopen(req, timeout=5) as r: return r.status, r.read().decode("utf-8","replace")
    except urllib.error.HTTPError as e: return e.code, e.read().decode("utf-8","replace")
st, b = call("/api/input", {"text": "ni hao"}); print("POST /api/input ->", st, b[:140])
st, b = call("/api/action/builtins"); d = json.loads(b); k = d.get("builtins", d); print("builtins ->", st, "count", len(k))
st, b = call("/api/agent/organize", {}); print("POST /api/agent/organize ->", st, b[:120])
st, b = call("/api/input", {"text": ""}); print("POST /api/input empty ->", st, b[:100])
srv.shutdown(); srv.server_close(); store.close(); tmp.cleanup()
print("SMOKE2-DONE")