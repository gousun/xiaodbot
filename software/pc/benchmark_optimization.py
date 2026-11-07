#!/usr/bin/env python3
"""Isolated 300-turn benchmark harness for the desktop robot pipeline.

The API mode invokes the in-process AppRuntime and records its turn events.
It never starts the web server, Laya service, browser, or idle scheduler.
All writes go to a fresh database below --outdir; an optional seed database is
opened read-only and copied using SQLite's online backup API.

Examples:
  python benchmark_optimization.py --limit 3 --outdir /tmp/xiaoa-smoke
  python benchmark_optimization.py --mode recall-compare --outdir /tmp/xiaoa-recall
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import sqlite3
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


HERE = Path(__file__).resolve().parent
DEFAULT_CORPUS = HERE / ".agent-bridge-corpus300v2.jsonl"
DEFAULT_CONFIG = HERE / "config.json"
HASHED_SOURCES = ("pipeline.py", "app_runtime.py", "agent_brain.py", "action_policy.py",
                  "memory_store.py", "fact_recall.py", "llm_reply.py", "llm_cloud.py",
                  "laya_client.py", "benchmark_optimization.py")
TERMINAL = {"done", "error", "cancelled"}


def load_jsonl(path: Path) -> list[dict[str, Any]]:
    rows = []
    with path.open("r", encoding="utf-8") as stream:
        for line_number, line in enumerate(stream, 1):
            if not line.strip():
                continue
            value = json.loads(line)
            if not isinstance(value, dict) or not isinstance(value.get("text"), str):
                raise ValueError(f"语料第 {line_number} 行必须包含 text 字符串")
            rows.append(value)
    return rows


def load_ground_truth(path: Path | None, count: int) -> list[Any] | None:
    if path is None:
        return None
    values = []
    with path.open("r", encoding="utf-8") as stream:
        for line_number, line in enumerate(stream, 1):
            if not line.strip():
                continue
            row = json.loads(line)
            if not isinstance(row, dict):
                raise ValueError(f"ground truth 第 {line_number} 行必须是 JSON 对象")
            values.append(row.get("memory_id", row.get("expected_memory_id")))
    if len(values) != count:
        raise ValueError(f"ground truth 条数 {len(values)} 与语料条数 {count} 不一致")
    return values


def read_config(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as stream:
        cfg = json.load(stream)
    if not isinstance(cfg, dict):
        raise ValueError("配置文件顶层必须是 JSON 对象")
    return cfg


def build_run_metadata(args: argparse.Namespace, cfg: dict[str, Any]) -> dict[str, Any]:
    llm_cfg = cfg.get("llm") if isinstance(cfg.get("llm"), dict) else {}
    agent_cfg = cfg.get("agent") if isinstance(cfg.get("agent"), dict) else {}
    source_hashes = {}
    for name in HASHED_SOURCES:
        path = HERE / name
        if path.is_file():
            digest = hashlib.sha256()
            with path.open("rb") as source:
                for block in iter(lambda: source.read(1024 * 1024), b""):
                    digest.update(block)
            source_hashes[f"software/pc/{name}"] = digest.hexdigest()
    return {
        "mode": args.mode,
        "corpus": str(args.corpus),
        "config_path": str(args.config),
        "seed_db": str(args.seed_db) if args.seed_db else None,
        "limit": args.limit,
        "timeout_s": args.timeout,
        "started_at": datetime.now(timezone.utc).isoformat(),
        "python_version": sys.version.split()[0],
        "models": {
            "llm_model": llm_cfg.get("model"),
            "llm_thinking": llm_cfg.get("thinking"),
            "agent_model": agent_cfg.get("model"),
            "agent_thinking": agent_cfg.get("thinking"),
        },
        "source_sha256_at_start": source_hashes,
        "timing_scope": "生成文本及runtime事件接收时点；不代表ASR、TTS播放或录音端到端耗时。",
    }


def configured_db_path(cfg: dict[str, Any], config_path: Path) -> Path:
    raw = str((cfg.get("memory") or {}).get("db_path") or "memory.db")
    target = Path(raw).expanduser()
    return (config_path.parent / target).resolve() if not target.is_absolute() else target.resolve()


def make_isolated_db(outdir: Path, cfg: dict[str, Any], config_path: Path,
                     seed_path: Path | None) -> Path:
    """Create an output-only DB, optionally seeded from an explicitly safe copy."""
    outdir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S_%fZ")
    db_path = (outdir / f"benchmark_memory_{stamp}.sqlite3").resolve()
    real_db = configured_db_path(cfg, config_path)
    if db_path == real_db or db_path == config_path.resolve():
        raise RuntimeError("隔离数据库路径意外指向配置或原数据库，已中止")
    if seed_path is None:
        return db_path
    source = seed_path.expanduser().resolve()
    if source == real_db or source == config_path.resolve():
        raise ValueError("seed 数据库不能指向配置所用的真实 memory 数据库")
    if not source.is_file():
        raise FileNotFoundError(f"seed 数据库不存在：{source}")
    uri = source.as_uri() + "?mode=ro"
    with sqlite3.connect(uri, uri=True) as src, sqlite3.connect(str(db_path)) as dst:
        src.backup(dst)
    return db_path


def safe_event(event: dict[str, Any]) -> dict[str, Any]:
    # Event payloads are the benchmark subject (including text and results),
    # but configuration values such as API keys are never attached here.
    return event


def _record_action_event(row: dict[str, Any], kind: str, payload: Any) -> None:
    """Collect action/Agent outcome fields without interpreting free-form reasons."""
    if not isinstance(payload, dict):
        return
    rejected = payload.get("action_rejections")
    if isinstance(rejected, int) and not isinstance(rejected, bool) and rejected >= 0:
        row["action_rejections"] = max(int(row.get("action_rejections") or 0), rejected)
    elif isinstance(rejected, list):
        row["action_rejections"] = max(int(row.get("action_rejections") or 0), len(rejected))
        details = row.setdefault("action_rejection_details", [])
        seen = {json.dumps(item, ensure_ascii=False, sort_keys=True) for item in details}
        for item in rejected:
            serialized = json.dumps(item, ensure_ascii=False, sort_keys=True)
            if serialized not in seen:
                details.append(item)
                seen.add(serialized)
    if kind == "action.ready":
        if payload.get("action_status") is not None:
            row["action_status"] = str(payload["action_status"])
        if payload.get("agent_status") is not None:
            row["agent_status"] = str(payload["agent_status"])
        elif payload.get("status") is not None:
            row["agent_status"] = str(payload["status"])
        explicit_rejection = payload.get("action_rejection_reason")
        status = str(payload.get("action_status") or payload.get("agent_status") or payload.get("status") or "").lower()
        if explicit_rejection is not None:
            row["action_rejection_reason"] = str(explicit_rejection)
        elif payload.get("required_action_missing") or status in ("refused", "semantic_refused", "failed", "failed_missing"):
            if payload.get("reason") is not None:
                row["action_rejection_reason"] = str(payload["reason"])
        if payload.get("required_action_missing") is not None:
            row["required_action_missing"] = bool(payload["required_action_missing"])
        return
    if kind != "action.complete":
        return

    if payload.get("action_status") is not None:
        row["action_status"] = str(payload["action_status"])
    if payload.get("agent_status") is not None:
        row["agent_status"] = str(payload["agent_status"])
    elif payload.get("status") is not None:
        # `status` is the historical Agent status field. New action outcome
        # data uses the separate `action_status` key.
        row["agent_status"] = str(payload["status"])
    if payload.get("required_action_missing") is not None:
        row["required_action_missing"] = bool(payload["required_action_missing"])
    if payload.get("steps_exhausted") is not None:
        row["steps_exhausted"] = bool(payload["steps_exhausted"])
    if payload.get("agent_error") is not None:
        row["agent_error"] = str(payload["agent_error"])
    elif payload.get("error") is not None:
        row["agent_error"] = str(payload["error"])
    explicit_error_class = payload.get("agent_error_class", payload.get("error_class"))
    if explicit_error_class is not None:
        row["agent_error_class"] = str(explicit_error_class)
    elif row.get("agent_error"):
        row.setdefault("agent_error_class", "unclassified")
    explicit_rejection = payload.get("action_rejection_reason")
    status = str(payload.get("action_status") or payload.get("agent_status") or payload.get("status") or "").lower()
    if explicit_rejection is not None:
        row["action_rejection_reason"] = str(explicit_rejection)
    elif (payload.get("required_action_missing") or status in
          ("refused", "semantic_refused", "failed", "failed_missing") or
          int(row.get("action_rejections") or 0) > 0):
        if payload.get("reason") is not None:
            row["action_rejection_reason"] = str(payload["reason"])
    for key in ("agent_ms", "steps", "tool_failures", "tokens"):
        if payload.get(key) is not None:
            row.setdefault("agent_metrics", {})[key] = payload[key]


def summarize(rows: list[dict[str, Any]], metadata: dict[str, Any]) -> dict[str, Any]:
    statuses = Counter(str(row.get("status") or "unknown") for row in rows)
    categories = Counter(str(row.get("category") or "uncategorized") for row in rows)
    numeric_keys = ("queue_ms", "retrieval_ms", "first_token_ms", "first_sentence_ms", "reply_ms", "total_ms", "cancel_drain_ms", "agent_ms")
    latency = {}
    for key in numeric_keys:
        values = [float(row[key]) for row in rows if isinstance(row.get(key), (int, float)) and math.isfinite(row[key])]
        ordered = sorted(values)
        median = ((ordered[(len(ordered) - 1) // 2] + ordered[len(ordered) // 2]) / 2) if ordered else None
        def percentile(p: float) -> float | None:
            return ordered[min(len(ordered) - 1, math.ceil(p * len(ordered)) - 1)] if ordered else None
        latency[key] = {"count": len(values), "mean": round(sum(values) / len(values), 2) if values else None,
                        "median": round(median, 2) if median is not None else None,
                        "p50": round(percentile(0.50), 2) if percentile(0.50) is not None else None,
                        "p95": round(percentile(0.95), 2) if percentile(0.95) is not None else None,
                        "p99": round(percentile(0.99), 2) if percentile(0.99) is not None else None}
    reply_times = [float(r["reply_ms"]) for r in rows if isinstance(r.get("reply_ms"), (int, float))]
    timeout_elapsed = [float(r["timeout_elapsed_ms"]) for r in rows
                       if isinstance(r.get("timeout_elapsed_ms"), (int, float))]
    cancel_drain = [float(r["cancel_drain_ms"]) for r in rows
                    if isinstance(r.get("cancel_drain_ms"), (int, float))]
    token_total = 0
    token_unknown = 0
    provider_metric_keys = ("provider_attempts", "provider_successes", "provider_failures",
                            "provider_usage_known", "provider_usage_unknown",
                            "provider_local_failures")
    provider_metric_sums = {key: 0 for key in provider_metric_keys}
    provider_metric_fields: set[str] = set()
    provider_scopes_observed = 0
    provider_scopes_unobserved = 0
    hit_unknown = 0
    agent_statuses = Counter()
    action_statuses = Counter()
    action_outcomes = Counter()
    agent_error_classes = Counter()
    action_rejection_events = 0
    action_rejection_entries = 0
    for row in rows:
        reply_tokens = (row.get("tokens") or {}).get("total_tokens")
        result = row.get("result") or {}
        _agent_expected, background_agent = _agent_expectation(row)
        agent_tokens = (row.get("agent_tokens") or {}).get("total_tokens") if background_agent else None
        if isinstance(reply_tokens, (int, float)):
            token_total += int(reply_tokens)
        if isinstance(agent_tokens, (int, float)):
            token_total += int(agent_tokens)
        turn_token_unknown = reply_tokens is None or (background_agent and agent_tokens is None)
        usage_scopes = [row.get("tokens")]
        if background_agent:
            usage_scopes.append(row.get("agent_tokens"))
        for usage_scope in usage_scopes:
            if not isinstance(usage_scope, dict) or not any(key in usage_scope for key in provider_metric_keys):
                provider_scopes_unobserved += 1
                turn_token_unknown = True
                continue
            provider_scopes_observed += 1
            for key in provider_metric_keys:
                value = usage_scope.get(key)
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    provider_metric_sums[key] += int(value)
                    provider_metric_fields.add(key)
            unknown_usage = usage_scope.get("provider_usage_unknown")
            if isinstance(unknown_usage, (int, float)) and not isinstance(unknown_usage, bool) and unknown_usage > 0:
                turn_token_unknown = True
        if turn_token_unknown:
            token_unknown += 1
        if result.get("hit") not in (True, False):
            hit_unknown += 1
        agent_status = row.get("agent_status") or (row.get("agent_metrics") or {}).get("agent_status")
        if agent_status is not None:
            agent_statuses[str(agent_status)] += 1
        action_status = row.get("action_status")
        if action_status is None:
            action_status = (row.get("metrics") or {}).get("action_status")
        if action_status is not None:
            action_status = str(action_status)
            action_statuses[action_status] += 1
        normalized_agent_status = str(agent_status or "").lower()
        missing_required = bool(row.get("required_action_missing") or (row.get("metrics") or {}).get("required_action_missing"))
        if normalized_agent_status in ("refused", "semantic_refused"):
            # Agent semantic refusal is independent of missing-required diagnostics.
            action_outcomes["semantic_refused"] += 1
        if missing_required or action_status in ("failed", "failed_missing"):
            action_outcomes["failed_missing"] += 1
        elif normalized_agent_status not in ("refused", "semantic_refused") and action_status in ("refused", "semantic_refused"):
            # An explicit action-level refusal is semantic, not provider failure.
            action_outcomes["semantic_refused"] += 1
        elif action_status == "partial" or (bool(row.get("steps_exhausted") or (row.get("metrics") or {}).get("steps_exhausted")) and normalized_agent_status == "partial"):
            action_outcomes["partial"] += 1
        reported_error_class = row.get("agent_error_class") or (row.get("metrics") or {}).get("agent_error_class")
        explicit_class = reported_error_class
        if explicit_class is None and row.get("agent_error"):
            explicit_class = "unclassified"
        if explicit_class is not None:
            error_class = str(explicit_class)
            agent_error_classes[error_class] += 1
            normalized_error = error_class.lower()
            if normalized_error in ("http", "http_error", "http_exception"):
                action_outcomes["http_error"] += 1
            elif normalized_error in ("provider", "provider_error", "provider_exception"):
                action_outcomes["provider_error"] += 1
        if reported_error_class is None:
            normalized_error_status = str(agent_status or "").lower()
            if normalized_error_status in ("http_error", "http_exception"):
                action_outcomes["http_error"] += 1
            elif normalized_error_status in ("provider_error", "provider_exception"):
                action_outcomes["provider_error"] += 1
        action_rejections = row.get("action_rejections")
        if action_rejections is None:
            action_rejections = (row.get("metrics") or {}).get("action_rejections") or 0
        if isinstance(action_rejections, int) and not isinstance(action_rejections, bool):
            rejection_count = max(0, action_rejections)
        elif isinstance(action_rejections, list):
            rejection_count = len(action_rejections)
        else:
            rejection_count = 0
        action_rejection_entries += rejection_count
        if row.get("action_rejection_reason") or rejection_count:
            action_rejection_events += 1
    return {"metadata": metadata, "timing_scope": metadata.get("timing_scope"),
            "first_sentence_sources": dict(Counter(row.get("first_sentence_source", "unknown") for row in rows)),
            "rows": len(rows), "statuses": dict(statuses),
            "categories": dict(categories), "latency_ms": latency,
            "fallback_count": sum(bool(row.get("fallback_used")) for row in rows),
            "action_rejected_count": sum(bool(row.get("action_rejection_reason")) for row in rows),
            "action_rejections": {"turns": action_rejection_events, "entries": action_rejection_entries},
            "agent_statuses": dict(agent_statuses), "action_statuses": dict(action_statuses),
            "action_outcomes": dict(action_outcomes), "agent_error_classes": dict(agent_error_classes),
            "agent_errors": sum(bool(row.get("agent_error")) for row in rows),
            "agent_metrics_unknown": sum(row.get("agent_metrics_status") == "unavailable" for row in rows),
            "turn_errors": sum(row.get("status") in ("error", "timeout") for row in rows),
            "timeouts": {"count": sum(row.get("timeout") is True for row in rows),
                         "elapsed_to_cancel_ms_mean": round(sum(timeout_elapsed) / len(timeout_elapsed), 2) if timeout_elapsed else None,
                         "cancel_drain_ms_mean": round(sum(cancel_drain) / len(cancel_drain), 2) if cancel_drain else None},
            "completed_with_reply": sum(row.get("status") == "done" and bool(row.get("reply_text")) for row in rows),
            "hit_count": sum((row.get("result") or {}).get("hit") is True for row in rows),
            "miss_count": sum((row.get("result") or {}).get("hit") is False for row in rows),
            "hit_miss_unknown": hit_unknown,
            "reply_under_3s": {"count": sum(value < 3000 for value in reply_times), "measured": len(reply_times),
                               "ratio": round(sum(value < 3000 for value in reply_times) / len(reply_times), 4) if reply_times else None},
            "tokens": {"known_sum": token_total, "unknown_turns": token_unknown},
            "provider_metrics": {
                **{key: (provider_metric_sums[key] if key in provider_metric_fields else None)
                   for key in provider_metric_keys},
                "observed_scopes": provider_scopes_observed,
                "unobserved_scopes": provider_scopes_unobserved,
            }}


def _runtime_turn(runtime: Any, turn_id: str) -> dict[str, Any] | None:
    return next((turn for turn in runtime.turns(500) if turn.get("turn_id") == turn_id), None)


def _agent_expectation(row: dict[str, Any]) -> tuple[bool, bool]:
    """Return whether an Agent is expected and whether it ran in background."""
    result = row.get("result") or {}
    package = result.get("package") or {}
    if not isinstance(package, dict):
        package = {}
    pending = bool(package.get("action_pending")) or "action.pending" in row.get("event_types", [])
    return bool(result.get("used_agent") or pending), pending


def _agent_metrics_status(expected: bool, metrics: dict[str, Any]) -> str:
    if metrics:
        return str(metrics.get("status") or "reported")
    return "unavailable" if expected else "not_used"


def _close_runtime_and_store(runtime: Any, store: Any, timeout: float = 5.0) -> None:
    """Close the DB only after AppRuntime confirms that both workers exited."""
    runtime.close(timeout=timeout)
    store.close()


def run_api(args: argparse.Namespace, corpus: list[dict[str, Any]], cfg: dict[str, Any],
            config_path: Path, outdir: Path) -> tuple[Path, Path]:
    # Imports are delayed so recall-only use does not create API clients.
    from app_runtime import AppRuntime
    from memory_store import MemoryStore
    from run_robot import build_context

    db_path = make_isolated_db(outdir, cfg, config_path, args.seed_db)
    cfg = dict(cfg)
    cfg["memory"] = dict(cfg.get("memory") or {})
    cfg["memory"]["db_path"] = str(db_path)
    store = MemoryStore(db_path=str(db_path))
    ctx = build_context(config=cfg, store=store)
    runtime = AppRuntime(ctx["pipeline"])
    results_path = outdir / "benchmark_turns.jsonl"
    rows: list[dict[str, Any]] = []
    cursor = 0
    abort_after_current = False
    try:
        with results_path.open("w", encoding="utf-8") as out:
            for index, sample in enumerate(corpus[:args.limit] if args.limit else corpus, 1):
                text = sample["text"]
                started = time.monotonic()
                row: dict[str, Any] = {
                    "index": index, "category": sample.get("category"), "text": text,
                    "started_at": datetime.now(timezone.utc).isoformat(),
                    "status": "submitting", "events": [], "event_types": [],
                    "reply_text": "", "first_token_ms": None, "first_sentence_ms": None,
                    "reply_ms": None, "total_ms": None, "timeout": False,
                }
                expected_ids = args.ground_truth_ids
                expected_id = (expected_ids[index - 1] if expected_ids is not None else
                               sample.get("ground_truth_memory_id", sample.get("memory_id")))
                if expected_id is not None:
                    row["ground_truth_memory_id"] = expected_id
                streamed_text = ""
                turn_id = None
                event_marks: dict[str, float] = {}

                def capture_event(event: dict[str, Any]) -> None:
                    nonlocal cursor, streamed_text
                    cursor = max(cursor, int(event.get("id") or 0))
                    if event.get("turn_id") != turn_id:
                        return
                    event = safe_event(event)
                    row["events"].append(event)
                    kind = str(event.get("type") or "")
                    row["event_types"].append(kind)
                    observed = time.monotonic()
                    event_marks.setdefault(kind, observed)
                    payload = event.get("data") or {}
                    if kind == "reply.delta":
                        delta = str(payload.get("text") or "") if isinstance(payload, dict) else ""
                        streamed_text += delta
                        if row["first_token_ms"] is None and delta:
                            row["first_token_ms"] = round((observed - started) * 1000, 2)
                        if row["first_sentence_ms"] is None and re.search(r"[。！？!?；;\n]", streamed_text):
                            row["first_sentence_ms"] = round((observed - started) * 1000, 2)
                            row["first_sentence_source"] = "punctuation"
                    if kind == "reply.done":
                        row["reply_ms"] = round((observed - started) * 1000, 2)
                        result = payload.get("result") if isinstance(payload, dict) else None
                        if isinstance(result, dict):
                            row["result"] = result
                            row["reply_text"] = str(result.get("reply_text") or "")
                            if row["first_sentence_ms"] is None and row["reply_text"]:
                                row["first_sentence_ms"] = row["reply_ms"]
                                row["first_sentence_source"] = "reply_done"
                    elif kind in ("action.complete", "action.ready"):
                        _record_action_event(row, kind, payload)
                        if kind == "action.complete" and isinstance(payload, dict):
                            row.setdefault("agent_metrics", {}).update(payload)
                    if kind == "action.ready" and isinstance(payload, dict):
                        row["action"] = payload.get("action")
                    elif kind == "turn.error" and isinstance(payload, dict):
                        row["error"] = payload.get("error")

                def capture_snapshot() -> dict[str, Any] | None:
                    snapshot = _runtime_turn(runtime, turn_id)
                    if snapshot:
                        row["status"] = snapshot.get("status") or row["status"]
                        if snapshot.get("result") and not row.get("result"):
                            row["result"] = snapshot["result"]
                            row["reply_text"] = str((snapshot["result"] or {}).get("reply_text") or "")
                        if snapshot.get("error") and not row.get("error"):
                            row["error"] = snapshot["error"]
                    return snapshot

                try:
                    turn_id = runtime.submit(text, force_agent=bool(sample.get("force_agent", False)))
                    row["turn_id"] = turn_id
                    deadline = started + args.timeout
                    terminal_at: float | None = None
                    while time.monotonic() < deadline:
                        events, _stale = runtime.events_after(cursor, timeout=0.25)
                        for event in events:
                            capture_event(event)
                        snapshot = capture_snapshot()
                        if snapshot:
                            if row["status"] in TERMINAL:
                                terminal_at = time.monotonic()
                                break
                    if terminal_at is None:
                        # Recheck after the loop: completion can race the last
                        # snapshot at the deadline. A terminal snapshot wins.
                        final_events, _stale = runtime.events_after(cursor, timeout=0)
                        for event in final_events:
                            capture_event(event)
                        snapshot = capture_snapshot()
                        if snapshot and row["status"] in TERMINAL:
                            terminal_at = time.monotonic()
                    if terminal_at is None:
                        row["timeout"] = True
                        row["status"] = "timeout"
                        row["error"] = f"超过 {args.timeout:g}s，已发送取消"
                        row["timeout_elapsed_ms"] = round((time.monotonic() - started) * 1000, 2)
                        cancel_started = time.monotonic()
                        cancel_accepted = bool(runtime.cancel(turn_id))
                        row["cancel_requested"] = cancel_accepted
                        # Background actions share AppRuntime's worker. Wait for
                        # its cancellation token to unwind before advancing serially.
                        grace = time.monotonic() + args.cancel_grace
                        running = getattr(runtime, "_running", {})
                        while turn_id in running and time.monotonic() < grace:
                            time.sleep(0.1)
                        row["background_cancel_grace_expired"] = turn_id in running
                        if row["background_cancel_grace_expired"]:
                            row["batch_interrupted"] = True
                            abort_after_current = True
                        drain_events, _stale = runtime.events_after(cursor, timeout=0)
                        for event in drain_events:
                            capture_event(event)
                        final_snapshot = capture_snapshot()
                        if final_snapshot:
                            row["runtime_terminal_status"] = final_snapshot.get("status")
                        row["cancel_drain_ms"] = round((time.monotonic() - cancel_started) * 1000, 2)
                        row["status"] = "timeout"
                        # cancel(False) means the runtime made this turn
                        # terminal between the final pre-cancel snapshot and
                        # the cancellation call. Preserve its actual outcome.
                        if not cancel_accepted and final_snapshot and final_snapshot.get("status") in TERMINAL:
                            row["timeout"] = False
                            row["status"] = final_snapshot["status"]
                            row["timeout_elapsed_ms"] = None
                            row["error"] = final_snapshot.get("error")
                            terminal_at = cancel_started
                    if row.get("first_token_ms") is None and event_marks.get("reply.delta"):
                        row["first_token_ms"] = round((event_marks["reply.delta"] - started) * 1000, 2)
                    if row.get("reply_ms") is None and event_marks.get("reply.done"):
                        row["reply_ms"] = round((event_marks["reply.done"] - started) * 1000, 2)
                    if terminal_at is not None:
                        row["total_ms"] = round((terminal_at - started) * 1000, 2)
                    metrics = (row.get("result") or {}).get("metrics") or {}
                    row["metrics"] = metrics
                    if row.get("action_status") is None and metrics.get("action_status") is not None:
                        row["action_status"] = str(metrics["action_status"])
                    if row.get("agent_status") is None and metrics.get("agent_status") is not None:
                        row["agent_status"] = str(metrics["agent_status"])
                    if row.get("action_rejection_reason") is None and metrics.get("action_rejection_reason") is not None:
                        diagnostic_status = str(metrics.get("action_status") or metrics.get("agent_status") or "").lower()
                        if (metrics.get("required_action_missing") or diagnostic_status in
                                ("refused", "semantic_refused", "failed", "failed_missing") or
                                (isinstance(metrics.get("action_rejections"), int) and metrics["action_rejections"] > 0)):
                            row["action_rejection_reason"] = str(metrics["action_rejection_reason"])
                    if row.get("required_action_missing") is None and metrics.get("required_action_missing") is not None:
                        row["required_action_missing"] = bool(metrics["required_action_missing"])
                    if row.get("steps_exhausted") is None and metrics.get("steps_exhausted") is not None:
                        row["steps_exhausted"] = bool(metrics["steps_exhausted"])
                    if metrics.get("action_rejections") is not None:
                        _record_action_event(row, "action.complete", {"action_rejections": metrics["action_rejections"]})
                    if not row.get("agent_error") and metrics.get("agent_error"):
                        row["agent_error"] = str(metrics["agent_error"])
                    for key in ("queue_ms", "retrieval_ms", "agent_ms"):
                        if key in metrics and metrics[key] is not None and row.get(key) is None:
                            row[key] = metrics[key]
                    row["pipeline_first_token_ms"] = metrics.get("first_token_ms")
                    row["pipeline_reply_ms"] = metrics.get("reply_ms")
                    row["pipeline_total_ms"] = metrics.get("total_ms")
                    token_metrics = metrics.get("tokens") or {}
                    row["tokens"] = token_metrics if token_metrics else None
                    result = row.get("result") or {}
                    agent_expected, agent_background = _agent_expectation(row)
                    row["agent_expected"] = agent_expected
                    row["agent_background"] = agent_background
                    row["fallback_used"] = result.get("fallback_used")
                    action_metrics = row.get("agent_metrics") or {}
                    if action_metrics:
                        if action_metrics.get("agent_ms") is not None:
                            row["agent_ms"] = action_metrics["agent_ms"]
                        row["agent_steps"] = action_metrics.get("steps")
                        row["agent_tool_failures"] = action_metrics.get("tool_failures")
                        row["agent_tokens"] = action_metrics.get("tokens")
                        row["agent_status"] = row.get("agent_status") or action_metrics.get("agent_status") or action_metrics.get("status")
                        if action_metrics.get("error"):
                            row["agent_error"] = action_metrics["error"]
                    row["outcome"] = result.get("outcome")
                    row["agent_metrics_status"] = _agent_metrics_status(agent_expected, action_metrics)
                except Exception as exc:  # keep corpus execution moving
                    row["status"] = "error"
                    row["error"] = f"{type(exc).__name__}: {exc}"
                    if turn_id:
                        try: runtime.cancel(turn_id)
                        except Exception: pass
                        grace = time.monotonic() + args.cancel_grace
                        running = getattr(runtime, "_running", {})
                        while turn_id in running and time.monotonic() < grace:
                            time.sleep(0.1)
                        if turn_id in running:
                            row["background_cancel_grace_expired"] = True
                            row["batch_interrupted"] = True
                            abort_after_current = True
                    row["total_ms"] = None
                    row["elapsed_before_error_ms"] = round((time.monotonic() - started) * 1000, 2)
                rows.append(row)
                out.write(json.dumps(row, ensure_ascii=False) + "\n")
                out.flush()
                elapsed_label = (f"{row['total_ms']}ms" if row.get("total_ms") is not None else
                                 f"timeout>{row['timeout_elapsed_ms']}ms" if row.get("timeout_elapsed_ms") is not None else "—")
                print(f"[{index}/{min(len(corpus), args.limit or len(corpus))}] {row['status']} {elapsed_label}", flush=True)
                if abort_after_current:
                    break
        summary_path = outdir / "benchmark_summary.json"
        metadata = {**args.run_metadata, "isolated_db": str(db_path)}
        summary_path.write_text(json.dumps(summarize(rows, metadata), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    except BaseException as primary_error:
        # Stop queued/running work before closing its isolated store. AppRuntime
        # joins its workers; in-flight model calls unwind at their own deadlines.
        try: runtime.stop()
        except Exception: pass
        try:
            _close_runtime_and_store(runtime, store, timeout=5)
        except BaseException as cleanup_error:
            raise primary_error from cleanup_error
        raise
    _close_runtime_and_store(runtime, store, timeout=5)
    return results_path, summary_path


def run_recall_compare(args: argparse.Namespace, corpus: list[dict[str, Any]], cfg: dict[str, Any],
                       config_path: Path, outdir: Path) -> tuple[Path, Path]:
    """Measure exact, tree-route, and semantic shortlist independently."""
    from laya_client import LayaClient
    from memory_store import MemoryStore

    db_path = make_isolated_db(outdir, cfg, config_path, args.seed_db)
    store = MemoryStore(db_path=str(db_path))
    laya_cfg = cfg.get("laya") or {}
    client = LayaClient(base_url=str(laya_cfg.get("base_url") or "http://127.0.0.1:7861"),
                        timeout=float(laya_cfg.get("timeout") or 10))
    rows = []
    path = outdir / "recall_compare.jsonl"
    try:
        with path.open("w", encoding="utf-8") as stream:
            for index, sample in enumerate(corpus[:args.limit] if args.limit else corpus, 1):
                text = sample["text"]
                row: dict[str, Any] = {"index": index, "category": sample.get("category"), "text": text}
                expected_ids = args.ground_truth_ids
                expected_id = (expected_ids[index - 1] if expected_ids is not None else
                               sample.get("ground_truth_memory_id", sample.get("memory_id")))
                if expected_id is not None:
                    row["ground_truth_memory_id"] = expected_id
                started = time.perf_counter()
                try:
                    exact = store.match_memory_exact(text)
                    row["exact"] = {"hit": bool(exact), "memory_id": (exact.get("memory") or {}).get("id") if exact else None,
                                    "source": exact.get("source") if exact else None,
                                    "matched": exact.get("matched") if exact else None}
                    if expected_id is not None:
                        row["exact"]["correct"] = row["exact"]["memory_id"] == expected_id
                except Exception as exc:
                    row["exact"] = {"error": f"{type(exc).__name__}: {exc}"}
                row["exact_ms"] = round((time.perf_counter() - started) * 1000, 2)
                started = time.perf_counter()
                try:
                    route = client.route_text(text, store, cfg.get("laya") or {})
                    row["tree"] = {"hit": bool(route.hit), "memory_id": (route.memory or {}).get("id") if route.memory else None,
                                   "path": route.path, "reason": route.reason,
                                   "need_agent": route.need_agent, "trace": route.trace}
                    if expected_id is not None:
                        row["tree"]["correct"] = row["tree"]["memory_id"] == expected_id
                except Exception as exc:
                    row["tree"] = {"error": f"{type(exc).__name__}: {exc}"}
                row["tree_ms"] = round((time.perf_counter() - started) * 1000, 2)
                started = time.perf_counter()
                embedding_used = False
                original_embed = client._embed_texts
                def measured_embed(values):
                    nonlocal embedding_used
                    result = original_embed(values)
                    embedding_used = result is not None
                    return result
                client._embed_texts = measured_embed
                try:
                    candidates = client.shortlist_memories(text, store,
                        k=int((cfg.get("memory") or {}).get("semantic_top_k", 3)),
                        min_score=float((cfg.get("memory") or {}).get("semantic_min_score", 0.45)))
                    row["semantic"] = [{"memory_id": (item.get("memory") or {}).get("id"),
                                         "title": (item.get("memory") or {}).get("title"),
                                         "score": item.get("score")} for item in candidates]
                    if expected_id is not None:
                        row["semantic_correct"] = any(item["memory_id"] == expected_id for item in row["semantic"])
                    row["semantic_method"] = "laya_embed" if embedding_used else "local_dice_fallback"
                except Exception as exc:
                    row["semantic"] = {"error": f"{type(exc).__name__}: {exc}"}
                finally:
                    client._embed_texts = original_embed
                row["semantic_ms"] = round((time.perf_counter() - started) * 1000, 2)
                rows.append(row)
                stream.write(json.dumps(row, ensure_ascii=False) + "\n"); stream.flush()
                print(f"[{index}/{min(len(corpus), args.limit or len(corpus))}] recall comparison recorded", flush=True)
        summary_path = outdir / "recall_compare_summary.json"
        metadata = {**args.run_metadata, "isolated_db": str(db_path),
                    "note": "Measurements only; no effectiveness conclusion is inferred."}
        summary = {"metadata": metadata, "rows": len(rows), "exact_hits": sum(bool((r.get("exact") or {}).get("hit")) for r in rows),
                   "tree_hits": sum(bool((r.get("tree") or {}).get("hit")) for r in rows),
                   "semantic_rows_with_candidates": sum(isinstance(r.get("semantic"), list) and bool(r["semantic"]) for r in rows)}
        if args.ground_truth_ids is not None:
            summary["ground_truth_accuracy"] = {}
            for method in ("exact", "tree", "semantic"):
                checks = [bool(row.get("semantic_correct")) if method == "semantic" else bool((row.get(method) or {}).get("correct"))
                          for row in rows if ("semantic_correct" in row if method == "semantic" else "correct" in (row.get(method) or {}))]
                summary["ground_truth_accuracy"][method] = {
                    "correct": sum(checks), "measured": len(checks),
                    "accuracy": round(sum(checks) / len(checks), 4) if checks else None}
        summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return path, summary_path
    finally:
        store.close()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("api", "recall-compare"), default="api")
    parser.add_argument("--limit", type=int, default=0, help="仅运行前 N 条；0 表示全部")
    parser.add_argument("--timeout", type=float, default=120, help="单轮时限秒数，默认 120")
    parser.add_argument("--cancel-grace", type=float, default=30, help="超时取消后等后台任务退出的最长时间")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--corpus", type=Path, default=DEFAULT_CORPUS)
    parser.add_argument("--ground-truth", type=Path,
                        help="可选JSONL，与语料同序，每行包含 memory_id；仅此时计算ID准确率")
    parser.add_argument("--outdir", type=Path, required=True)
    parser.add_argument("--seed-db", type=Path, default=None,
                        help="显式指定只读复制的固定初始记忆库；默认空库")
    parser.add_argument("--no-seed", action="store_true", help="从空的隔离数据库开始")
    args = parser.parse_args()
    if args.limit < 0 or args.timeout <= 0 or args.cancel_grace < 0:
        parser.error("limit/grace 必须非负，timeout 必须大于 0")
    if args.no_seed:
        args.seed_db = None
    if not args.corpus.is_file():
        parser.error(f"语料不存在：{args.corpus}")
    if not args.config.is_file():
        parser.error(f"配置不存在：{args.config}")
    return args


def main() -> int:
    args = parse_args()
    args.config = args.config.expanduser().resolve()
    args.corpus = args.corpus.expanduser().resolve()
    args.ground_truth = args.ground_truth.expanduser().resolve() if args.ground_truth else None
    args.outdir = args.outdir.expanduser().resolve()
    args.seed_db = args.seed_db.expanduser().resolve() if args.seed_db else None
    cfg = read_config(args.config)
    corpus = load_jsonl(args.corpus)
    args.ground_truth_ids = load_ground_truth(args.ground_truth, len(corpus))
    if args.seed_db and not args.seed_db.is_file():
        raise FileNotFoundError(f"seed 数据库不存在：{args.seed_db}")
    args.run_metadata = build_run_metadata(args, cfg)
    if args.mode == "api":
        results, summary = run_api(args, corpus, cfg, args.config, args.outdir)
    else:
        results, summary = run_recall_compare(args, corpus, cfg, args.config, args.outdir)
    print(f"结果：{results}\n摘要：{summary}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
