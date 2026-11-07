"""Isolated six-joint UI fixture. Uses a fresh temporary DB and no provider calls."""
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

sandbox = tempfile.TemporaryDirectory(prefix="spheribot-ui-six-joint-")
store = MemoryStore(str(Path(sandbox.name) / "memory.db"))


def action_for(text):
    if text == "右转头":
        samples = [90, 60]
    elif text == "摇头":
        samples = [90, 135, 45, 90]
    elif text == "取消归中":
        samples = [90, 135]
    elif text == "旧帧缺yaw":
        return {"name": "legacy", "duration_ms": 250, "keyframes": [
            {"t": 0, "joints": {"head_lift": 90}},
            {"t": 250, "joints": {"head_lift": 110}},
        ]}, 0.3
    else:
        samples = [90, 130]
    duration = 5000 if text == "取消归中" else 700
    step = duration / (len(samples) - 1)
    return {"name": text, "label": text, "duration_ms": duration, "keyframes": [
        {"t": int(index * step), "joints": {"head_yaw": angle, "head_lift": 90}}
        for index, angle in enumerate(samples)
    ]}, duration / 1000 + 0.15


class Pipe:
    def process(self, text, *, emit=None, cancel_event=None, **kwargs):
        emit("reply.delta", {"text": "收到，我在模拟头部动作。"})
        emit("action.pending", {})

        def background():
            action, wait_s = action_for(text)
            emit("action.ready", {"action": action, "status": "ready"})
            if cancel_event is not None and cancel_event.wait(wait_s):
                return
            time.sleep(wait_s)
            emit("action.complete", {"status": "completed", "action_status": "completed"})

        self.runtime.submit_background(background)
        return ProcessResult(text, False, None, None, "收到，我在模拟头部动作。", None,
                             used_agent=True, need_agent=True,
                             package={"action_pending": True},
                             metrics={"first_token_ms": 1, "reply_ms": 1, "total_ms": 1})

    def package_for_device(self, **kwargs):
        return {"text": kwargs.get("text", ""), "action": None}

    def stats(self):
        return {**store.stats(), "processed": 0}

    def maybe_run_idle(self, now=None):
        return None


class Agent:
    def organize(self, trigger="idle"):
        return {"summary": "six-joint UI fixture", "changes": []}


pipe = Pipe()
runtime = AppRuntime(pipe)
pipe.runtime = runtime
cfg = {"llm": {"model": "fake", "api_key": "placeholder"}, "agent": {"model": "fake"},
       "ui": {"auto_shutdown_on_close": False}}
config_path = Path(sandbox.name) / "settings.json"
config_path.write_text(json.dumps(cfg), encoding="utf-8")
server = make_server("127.0.0.1", 7867, {
    "pipeline": pipe, "runtime": runtime, "store": store, "agent": Agent(),
    "config": cfg, "config_path": str(config_path),
    "laya_health": {"ok": False, "ready": False},
    "builtins": action_model.builtin_actions(), "auto_shutdown_on_close": False,
})
print("UI six-joint QA listening on 127.0.0.1:7867", flush=True)
try:
    server.serve_forever()
finally:
    server.server_close()
    runtime.close()
    store.close()
    sandbox.cleanup()
