"""Agent 提速基准（0031 C）：固定任务集 × 参数矩阵，输出耗时/步数/成功率表格。

用法（在 software/pc 目录下）：

    python bench_agent.py                        # 全矩阵，每个组合跑 3 轮
    python bench_agent.py --reps 1 --tasks greet,remember

用 config.json 的 llm 凭证真调 DeepSeek；记忆库用临时目录、跑完即删，
不污染真实 memory.db。凭证缺失或网络不可用时打印清晰错误后退出。

任务（同一批、可复现）：
  greet     打招呼（你好呀）
  spin      动作请求（转个圈）
  remember  建记忆类（记住我喜欢吃苹果）
  organize  组织类（对预置 5 条记忆跑 organize）

参数矩阵：thinking ∈ {disabled, enabled} × max_steps ∈ {4, 6} ×
model ∈ {deepseek-flash, deepseek-v4-pro}。末尾给出最快且成功率 100% 的推荐组合。
"""
from __future__ import annotations

import argparse
import json
import shutil
import statistics
import sys
import tempfile
import time

import action_model
from agent_brain import AgentBrain, AgentLLMClient, AgentLLMError
from memory_store import MemoryStore

TEXT_TASKS: dict[str, str] = {
    "greet": "你好呀",
    "spin": "转个圈",
    "remember": "记住我喜欢吃苹果",
}
ORGANIZE_TASK = "organize"
MODELS = ("deepseek-flash", "deepseek-v4-pro")
THINKING_MODES = ("disabled", "enabled")
MAX_STEPS_CHOICES = (4, 6)


def read_config(path: str) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            cfg = json.load(fh)
    except (OSError, ValueError) as exc:
        print(f"[bench] 无法读取配置 {path}: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc
    return cfg if isinstance(cfg, dict) else {}


def seed_store(store: MemoryStore) -> None:
    """organize 任务的素材：5 条记忆（greeting 两条例似，供合并）。"""
    store.ensure_path("greeting", description="打招呼类")
    store.ensure_path("greeting/hello", description="说你好")
    store.ensure_path("motion", description="移动指令")
    store.ensure_path("motion/forward", description="向前走")
    store.ensure_path("chat", description="闲聊类")
    store.create_memory("greeting/hello", "问好", reply_text="你好呀", keywords="你好")
    store.create_memory("greeting/hello", "打个招呼", reply_text="你好呀，我在这")
    store.create_memory("motion/forward", "向前走", reply_text="好，我往前走", keywords="向前走")
    store.create_memory("chat", "闲聊一", reply_text="嗯嗯")
    store.create_memory("chat", "闲聊二", reply_text="好呀好呀")


def run_once(store: MemoryStore, task: str, text: str, *, model: str, thinking: str,
             max_steps: int, cfg: dict) -> dict:
    """跑一轮 agent；返回耗时/步数/成功率等指标（任何失败都折算成一次失败，不中断矩阵）。"""

    def factory(**kwargs):
        kwargs["model"] = model
        kwargs["thinking"] = thinking  # 矩阵覆盖 AgentBrain 强制的 enabled
        return AgentLLMClient(**kwargs)

    brain = AgentBrain(store, config=cfg, client_factory=factory, max_steps=max_steps)
    started = time.perf_counter()
    try:
        if task == ORGANIZE_TASK:
            result = brain.organize("idle")
        else:
            result = brain.handle_miss(text)
    except AgentLLMError as exc:
        return {"ok": False, "elapsed": time.perf_counter() - started, "steps": 0,
                "exhausted": False, "valid_action": None, "error": str(exc)[:120]}
    except Exception as exc:  # noqa: BLE001 - 基准不能因单轮异常中断
        return {"ok": False, "elapsed": time.perf_counter() - started, "steps": 0,
                "exhausted": False, "valid_action": None,
                "error": f"{type(exc).__name__}: {exc}"[:120]}
    elapsed = time.perf_counter() - started
    action = result.get("action")
    valid_action = (action_model.validate_action(action) == []) if isinstance(action, dict) else None
    return {
        "ok": bool(str(result.get("reply_text") or "").strip()),
        "elapsed": elapsed,
        "steps": int(result.get("steps") or 0),
        "exhausted": bool(result.get("steps_exhausted")),
        "valid_action": valid_action,
        "error": "",
    }


def aggregate(runs: list[dict]) -> dict:
    ok_runs = [r for r in runs if r["ok"]]
    action_runs = [r for r in runs if r["valid_action"] is not None]
    return {
        "avg_s": statistics.fmean(r["elapsed"] for r in runs),
        "avg_steps": statistics.fmean(r["steps"] for r in runs),
        "ok_rate": len(ok_runs) / len(runs),
        "exhausted": sum(1 for r in runs if r["exhausted"]),
        "action_ok": (
            f"{sum(1 for r in action_runs if r['valid_action'])}/{len(action_runs)}"
            if action_runs else "-"
        ),
        "errors": [r["error"] for r in runs if r["error"]][:1],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Agent 提速基准（真 DeepSeek、临时记忆库）")
    parser.add_argument("--reps", type=int, default=3, help="每个组合每任务跑几轮（默认 3）")
    parser.add_argument("--tasks", default="all",
                        help="逗号分隔：greet,spin,remember,organize 或 all")
    parser.add_argument("--config", default="config.json")
    args = parser.parse_args(argv)

    cfg = read_config(args.config)
    llm_cfg = cfg.get("llm") or {}
    if not llm_cfg.get("api_key"):
        print("[bench] config.json 缺少 llm.api_key（需要真 DeepSeek 凭证），无法跑基准。"
              "请先配置凭证再运行。", file=sys.stderr)
        return 2

    task_names = list(TEXT_TASKS) + [ORGANIZE_TASK]
    if args.tasks != "all":
        requested = [t.strip() for t in args.tasks.split(",") if t.strip()]
        unknown = [t for t in requested if t not in task_names]
        if unknown:
            print(f"[bench] 未知任务：{unknown}（可选 {task_names}）", file=sys.stderr)
            return 2
        task_names = requested

    rows: list[dict] = []
    for model in MODELS:
        for thinking in THINKING_MODES:
            for max_steps in MAX_STEPS_CHOICES:
                combo = f"{model} / {thinking} / steps={max_steps}"
                for task in task_names:
                    runs: list[dict] = []
                    for _ in range(max(1, args.reps)):
                        tmp = tempfile.mkdtemp(prefix="bench-agent-")
                        try:
                            store = MemoryStore(f"{tmp}/memory.db")
                            try:
                                if task == ORGANIZE_TASK:
                                    seed_store(store)
                                runs.append(run_once(
                                    store, task, TEXT_TASKS.get(task, ""),
                                    model=model, thinking=thinking,
                                    max_steps=max_steps, cfg=cfg,
                                ))
                            finally:
                                store.close()
                        finally:
                            shutil.rmtree(tmp, ignore_errors=True)
                    stats = aggregate(runs)
                    rows.append({"combo": combo, "model": model, "thinking": thinking,
                                 "max_steps": max_steps, "task": task, **stats})
                    error_note = f"  首个错误: {stats['errors'][0]}" if stats["errors"] else ""
                    print(f"{combo} | {task:9s} | avg {stats['avg_s']:6.2f}s | "
                          f"steps {stats['avg_steps']:4.1f} | ok {stats['ok_rate']:5.0%} | "
                          f"exhausted {stats['exhausted']}/{len(runs)} | "
                          f"action {stats['action_ok']}{error_note}")

    print("\n=== 汇总 ===")
    print(f"{'model':<16} {'thinking':<9} {'steps':<5} | {'avg_s':>6} {'ok%':>4} {'exhaust':>7}")
    qualified: list[dict] = []
    for model in MODELS:
        for thinking in THINKING_MODES:
            for max_steps in MAX_STEPS_CHOICES:
                combo_rows = [r for r in rows
                              if r["model"] == model and r["thinking"] == thinking
                              and r["max_steps"] == max_steps]
                if not combo_rows:
                    continue
                avg = statistics.fmean(r["avg_s"] for r in combo_rows)
                ok_rate = min(r["ok_rate"] for r in combo_rows)
                exhausted = sum(r["exhausted"] for r in combo_rows)
                print(f"{model:<16} {thinking:<9} {max_steps:<5} | {avg:6.2f} {ok_rate:4.0%} {exhausted:>7}")
                if ok_rate >= 1.0:
                    qualified.append({"model": model, "thinking": thinking,
                                      "max_steps": max_steps, "avg": avg})
    if qualified:
        best = min(qualified, key=lambda item: item["avg"])
        print(f"\n推荐组合：model={best['model']}, thinking={best['thinking']}, "
              f"max_steps={best['max_steps']}（成功率 100% 的组合中平均耗时最短：{best['avg']:.2f}s）")
    else:
        print("\n没有成功率 100% 的组合——检查凭证/网络后重跑，或查看各行首个错误。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
