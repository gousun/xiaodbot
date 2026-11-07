"""Isolated fake runtime for the browser action-refusal QA; listens only on localhost:7866."""
import json
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import action_model
from app_runtime import AppRuntime
from memory_store import MemoryStore
from pipeline import ProcessResult
from ui_server import make_server

sandbox = tempfile.TemporaryDirectory(prefix="spheribot-ui-refusal-")
store = MemoryStore(str(Path(sandbox.name) / "memory.db"))

class Pipe:
    def process(self, text, *, emit=None, cancel_event=None, **kwargs):
        emit("reply.delta", {"text": "我检查了动作条件。"})
        emit("action.pending", {})
        def background():
            emit("action.plan", {"status": "planning", "intent": text, "action_plan": {"source": "mock"}})
            if text == "迟到取消":
                time.sleep(1.0)
                emit("action.ready", {"action": None, "status": "refused", "reason": "迟到的拒绝"})
                emit("action.complete", {"status": "refused", "reason": "迟到的拒绝"})
                return
            if text == "拒绝后恢复":
                emit("action.ready", {"action": None, "status": "refused", "reason": "旧拒绝提示"})
                emit("action.complete", {"status": "refused", "reason": "旧拒绝提示"})
                time.sleep(0.35)
                emit("action.ready", {"action": {"name": "wave", "duration_ms": 160, "keyframes": [{"t": 0, "joints": {"right_arm_lift": 90}}, {"t": 160, "joints": {"right_arm_lift": 100}}]}, "status": "ready"})
                emit("action.complete", {"status": "completed"})
                return
            if text == "失败":
                emit("action.plan", {"status": "failed", "reason": "安全校验失败", "intent": text})
                emit("action.ready", {"action": None, "status": "failed", "reason": "安全校验失败"})
                emit("action.complete", {"status": "failed", "error": "safety_rejected", "reason": "安全校验失败"})
                return
            if text == "含糊":
                emit("action.plan", {"status": "ambiguous", "reason": "请说明方向", "intent": text})
                emit("action.complete", {"status": "ambiguous", "reason": "请说明方向"})
                return
            emit("action.ready", {"action": None, "status": "refused", "reason": "安全策略未允许此动作"})
            emit("action.complete", {"status": "refused", "reason": "安全策略未允许此动作"})
        self.runtime.submit_background(background)
        metrics = {"first_token_ms": 1, "reply_ms": 1, "total_ms": 1}
        if text == "含糊":
            metrics.update({"action_plan": {"status": "ambiguous", "reason": "请说明方向", "intent": text}})
        return ProcessResult(text, False, None, None, "我检查了动作条件。", None,
                             used_agent=True, need_agent=True,
                             package={"action_pending": True},
                             metrics=metrics)

    def package_for_device(self, **kwargs):
        return {"text": kwargs.get("text", ""), "action": None}
    def stats(self):
        return {**store.stats(), "processed": 0}
    def maybe_run_idle(self, now=None):
        return None

class Agent:
    def organize(self, trigger="idle"):
        return {"summary": "QA", "changes": []}

pipe = Pipe()
runtime = AppRuntime(pipe)
cfg = {"llm": {"model": "fake", "api_key": "placeholder"}, "agent": {"model": "fake"}, "ui": {"auto_shutdown_on_close": False}}
config_path = Path(sandbox.name) / "settings.json"
config_path.write_text(json.dumps(cfg), encoding="utf-8")
server = make_server("127.0.0.1", 7866, {"pipeline": pipe, "runtime": runtime, "store": store, "agent": Agent(), "config": cfg, "config_path": str(config_path), "laya_health": {"ok": False, "ready": False}, "builtins": action_model.builtin_actions(), "auto_shutdown_on_close": False})
print("UI refusal QA listening on 127.0.0.1:7866", flush=True)
try:
    server.serve_forever()
finally:
    server.server_close()
    runtime.close()
    store.close()
    sandbox.cleanup()
