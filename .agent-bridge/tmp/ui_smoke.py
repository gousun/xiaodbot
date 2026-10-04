import json, sys, threading, urllib.request, tempfile, os
sys.path.insert(0, r"E:\PROJECTS\spheribot\xiaozhitemp\pc")
import ui_server
from memory_store import MemoryStore
import action_model

class FakePipe:
    def process(self, text, **kw):
        return {"input_text": text, "hit": True, "route_path": "greeting/hello", "memory_id": 1,
                "reply_text": "你好呀", "action": action_model.builtin_actions()["wave"],
                "used_agent": False, "need_agent": False, "fallback_used": False,
                "package": {"type": "reply.package", "proto": 1, "text": "你好呀"},
                "trace": [{"level": 1, "choice": "greeting", "p1": 0.9, "pass": True}],
                "route_reason": "ok", "latency_ms": 12}
    def record_satisfaction(self, mid, ok, feedback=""):
        return {"ok": True, "regenerated": False, "memory_id": mid}
    def maybe_run_idle(self, now=None):
        return None
    def stats(self):
        return {"processed": 1, "last_idle_ts": None}

class FakeAgent:
    def organize(self, trigger="idle"):
        return {"summary": "nothing to do", "changes": [], "trigger": trigger}

tmp = tempfile.TemporaryDirectory()
store = MemoryStore(os.path.join(tmp.name, "m.db"))
store.ensure_path(["greeting", "hello"], description="shuo ni hao")
mid = store.create_memory("greeting/hello", "wenhao", reply_text="ni hao ya")
ctx = {"pipeline": FakePipe(), "store": store, "agent": FakeAgent(), "builtins": None, "laya_health": {"ok": True}}
srv = ui_server.make_server("127.0.0.1", 0, ctx)
port = srv.server_address[1]
threading.Thread(target=srv.serve_forever, daemon=True).start()
base = "http://127.0.0.1:%d" % port

def get(path, data=None, method=None):
    req = urllib.request.Request(base + path, data=(json.dumps(data).encode() if data is not None else None),
                                 headers={"Content-Type": "application/json"}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")

st, body = get("/")
print("GET / ->", st, "html_len", len(body), "has_240", ("240" in body))
st, body = get("/api/state")
print("GET /api/state ->", st, body[:220])
st, body = get("/api/memory/tree")
print("GET /api/memory/tree ->", st, body[:200])
st, body = get("/api/action/builtins")
print("GET /api/action/builtins ->", st, "count", len(json.loads(body).get("builtins", json.loads(body))) if body.startswith("{") else "?")
st, body = get("/api/input", {"text": "ni hao"}, "POST")
print("POST /api/input ->", st, body[:200])
st, body = get("/../config.json")
print("traversal /../config.json ->", st)
srv.shutdown(); srv.server_close()
tmp.cleanup()
print("SMOKE-DONE")