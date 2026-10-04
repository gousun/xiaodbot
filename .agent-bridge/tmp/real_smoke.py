import json, os, sys, tempfile, time
sys.path.insert(0, r"E:\PROJECTS\spheribot\xiaozhitemp\pc")
os.chdir(r"E:\PROJECTS\spheribot\xiaozhitemp\pc")
cfg = json.load(open("config.json", encoding="utf-8"))
from llm_reply import ReplyGenerator
from agent_brain import AgentBrain
from memory_store import MemoryStore

print("=== 1) plain LLM reply (thinking must be disabled) ===")
gen = ReplyGenerator(config=cfg)
mem = {"title": "打招呼", "keywords": "你好,嗨", "reply_text": "你好呀，我是小 S", "notes": "用户喜欢被叫小 S"}
t = time.time()
try:
    text = gen.generate_sync("你好", mem)
    print("REPLY_OK", round(time.time()-t, 2), "s:", text[:120])
except Exception as e:
    print("REPLY_FAIL", type(e).__name__, str(e)[:300])

print("=== 2) agent handle_miss (thinking enabled + tools) ===")
tmp = tempfile.mkdtemp()
store = MemoryStore(os.path.join(tmp, "m.db"))
brain = AgentBrain(store, config=cfg)
t = time.time()
try:
    res = brain.handle_miss("跟我挥挥手打个招呼")
    print("AGENT_OK", round(time.time()-t, 2), "s")
    print("  reply:", str(res.get("reply_text"))[:120])
    act = res.get("action")
    print("  action:", (act or {}).get("name"), "| kf:", len((act or {}).get("keyframes") or []))
    print("  memory_id:", res.get("memory_id"), "| steps:", res.get("steps"), "| exhausted:", res.get("steps_exhausted"))
    print("  stats:", store.stats())
except Exception as e:
    import traceback; print("AGENT_FAIL", type(e).__name__, str(e)[:400])
store.close()
print("REAL-SMOKE-DONE")