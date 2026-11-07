"""Offline-safe candidate retrieval benchmark against a resident Laya service.

This tool intentionally accepts no production database/configuration path. It
seeds a fresh temporary MemoryStore from the supplied frozen synthetic corpus.
"""
from __future__ import annotations

import argparse
import hashlib
import ipaddress
import json
import math
import os
import statistics
import tempfile
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

import action_model
from laya_client import DEFAULT_CONFIG, LayaClient
from memory_store import MemoryStore

ROUTE_CONFIG = {**DEFAULT_CONFIG, "use_preroute": False}


def validate_corpus(corpus: Any) -> dict[str, Any]:
    if not isinstance(corpus, dict) or not isinstance(corpus.get("memories"), list) or not isinstance(corpus.get("queries"), list):
        raise ValueError("corpus must contain memory and query lists")
    memories, queries = corpus["memories"], corpus["queries"]
    keys = [m.get("key") for m in memories if isinstance(m, dict)]
    if len(keys) != len(memories) or any(not isinstance(k, str) or not k for k in keys) or len(set(keys)) != len(keys):
        raise ValueError("memory keys must be unique non-empty strings")
    ids = [q.get("id") for q in queries if isinstance(q, dict)]
    if len(ids) != len(queries) or any(not isinstance(i, str) or not i for i in ids) or len(set(ids)) != len(ids):
        raise ValueError("query ids must be unique non-empty strings")
    valid = set(keys)
    query_texts = [q.get("text") for q in queries]
    if any(not isinstance(t, str) or not t.strip() for t in query_texts) or len(set(query_texts)) != len(query_texts):
        raise ValueError("query texts must be non-empty and unique")
    allowed_categories = {"paraphrase", "non_executing_related", "out_of_scope"}
    for q in queries:
        if q.get("category") not in allowed_categories:
            raise ValueError(f"query {q['id']} has invalid category")
        relevant = q.get("relevant_keys")
        if not isinstance(relevant, list) or any(k not in valid for k in relevant):
            raise ValueError(f"query {q['id']} has missing/unknown relevant_keys target")
        if len(relevant) != len(set(relevant)):
            raise ValueError(f"query {q['id']} has duplicate relevant_keys")
        if not isinstance(q.get("execution_allowed"), bool):
            raise ValueError(f"query {q['id']} missing execution_allowed")
        if q["category"] == "paraphrase" and not relevant:
            raise ValueError(f"query {q['id']} paraphrase requires relevant_keys")
    valid_channels = {"head_yaw", "head_lift", "left_arm_lift", "right_arm_lift", "linear", "turn", "builtin", None}
    for m in memories:
        for field in ("index_path", "title", "keywords", "reply_text"):
            if not isinstance(m.get(field), str) or not m[field].strip():
                raise ValueError(f"memory {m.get('key')} has invalid {field}")
        if m.get("channel") not in valid_channels:
            raise ValueError(f"memory {m['key']} has invalid channel")
        if m.get("channel") is None and m.get("value") is not None:
            raise ValueError(f"memory {m['key']} fact must have null value")
        if m.get("channel") not in (None, "builtin"):
            if isinstance(m.get("value"), bool) or not isinstance(m.get("value"), (int, float)):
                raise ValueError(f"memory {m['key']} has invalid channel value")
            if m["channel"] in {"linear", "turn"} and not -1 <= m["value"] <= 1:
                raise ValueError(f"memory {m['key']} track value out of range")
            if m["channel"] not in {"linear", "turn"} and not -90 <= m["value"] <= 90:
                raise ValueError(f"memory {m['key']} joint delta out of range")
        if m.get("channel") == "builtin" and m.get("value") not in {"nod", "shake_head"}:
            raise ValueError(f"memory {m['key']} has unsupported builtin value")
    return corpus


def loopback_url(value: str) -> str:
    parsed = urlparse(value)
    try:
        host = parsed.hostname or ""
        valid_host = host.lower() == "localhost" or ipaddress.ip_address(host).is_loopback
    except ValueError:
        valid_host = False
    if parsed.scheme != "http" or not valid_host or not parsed.port or parsed.username or parsed.password or parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        raise ValueError("--base-url must be an explicit http loopback URL with port")
    return value.rstrip("/")


def percentile(values: list[float], p: float) -> float | None:
    """Nearest-rank percentile: sorted[ceil(p*n)-1], with p in (0, 1]."""
    if not values:
        return None
    ordered = sorted(values)
    return round(ordered[max(0, math.ceil(p * len(ordered)) - 1)], 3)


def latency_summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
    all_ms: list[float] = []
    methods: dict[str, list[float]] = defaultdict(list)
    for row in rows:
        for method, duration in row.get("method_elapsed_ms", {}).items():
            if isinstance(duration, (int, float)):
                methods[method].append(float(duration))
                all_ms.append(float(duration))
    def stats(values: list[float]) -> dict[str, Any]:
        return {"count": len(values), "total_ms": round(sum(values), 3), "p50_ms": percentile(values, .50),
                "p95_ms": percentile(values, .95), "p99_ms": percentile(values, .99)}
    return {"all_method_calls": stats(all_ms), "per_method": {k: stats(v) for k, v in sorted(methods.items())}}


def action_for(memory: dict[str, Any]) -> dict[str, Any] | None:
    ch, value = memory.get("channel"), memory.get("value")
    if ch is None:
        return None
    builtin = action_model.builtin_actions()
    if ch == "builtin":
        # corpus values map to real built-in names; if unavailable, synthesize the
        # equivalent oscillation instead of inventing a builtin alias.
        if value in builtin:
            return builtin[value]
        if value == "nod":
            joint, excursion = action_model.JOINT_HEAD_LIFT, 24
        elif value == "shake_head":
            joint, excursion = action_model.JOINT_HEAD_YAW, 26
        else:
            raise ValueError(f"unsupported builtin seed {value!r}")
        return {"name": f"synthetic_{value}", "label": memory["title"], "duration_ms": 900, "loop": False,
                "keyframes": [{"t": 0, "joints": {joint: 90}}, {"t": 300, "joints": {joint: 90 + excursion}},
                              {"t": 600, "joints": {joint: 90 - excursion}}, {"t": 900, "joints": {joint: 90}}]}
    joints = {"head_yaw": action_model.JOINT_HEAD_YAW, "head_lift": action_model.JOINT_HEAD_LIFT,
              "left_arm_lift": action_model.JOINT_LEFT_ARM_LIFT, "right_arm_lift": action_model.JOINT_RIGHT_ARM_LIFT}
    if ch in joints:
        target = 90 + int(value)
        if not 0 <= target <= 180:
            raise ValueError(f"joint seed out of range: {memory['key']}")
        return {"name": "synthetic_" + memory["key"], "label": memory["title"], "duration_ms": 900, "loop": False,
                "keyframes": [{"t": 0, "joints": {joints[ch]: 90}}, {"t": 300, "joints": {joints[ch]: target}},
                              {"t": 600, "joints": {joints[ch]: 90}}, {"t": 900, "joints": {joints[ch]: 90}}]}
    if ch in {"linear", "turn"}:
        track = action_model.TRACK_LINEAR if ch == "linear" else action_model.TRACK_TURN
        return {"name": "synthetic_" + memory["key"], "label": memory["title"], "duration_ms": 900, "loop": False,
                "keyframes": [{"t": 0, "tracks": {track: 0}}, {"t": 300, "tracks": {track: float(value)}},
                              {"t": 600, "tracks": {track: 0}}, {"t": 900, "tracks": {track: 0}}]}
    raise ValueError(f"unsupported seed channel {ch!r}")


def seed_store(store: Any, memories: list[dict[str, Any]]) -> dict[str, int]:
    mapping: dict[str, int] = {}
    descriptions = {"motion": "机器人动作，包括头部、手臂和底盘运动。", "head": "机器人头部动作，包括左右转头与上下俯仰。",
                    "arm": "机器人左右手臂抬起动作。", "track": "机器人底盘履带前后移动与转向。",
                    "facts": "用户和家庭相关事实记忆。", "self": "用户本人相关资料与偏好。",
                    "family": "用户家庭成员资料。", "pet": "用户宠物资料。"}
    labels = {"motion": "机器人动作", "head": "头部动作", "arm": "手臂动作", "track": "底盘动作",
              "facts": "事实记忆", "self": "用户本人", "family": "家庭成员", "pet": "宠物"}
    for mem in memories:
        parts = mem["index_path"].split("/")
        for depth in range(1, len(parts) + 1):
            path = "/".join(parts[:depth])
            if store.get_index(path) is None:
                leaf = parts[depth - 1]
                if depth == len(parts):
                    channel = mem.get("channel")
                    channel_text = {"head_yaw": "头部左右转动", "head_lift": "头部上下俯仰",
                                    "left_arm_lift": "抬起左臂", "right_arm_lift": "抬起右臂",
                                    "linear": "底盘前后移动", "turn": "底盘转向", "builtin": "头部摆动动作", None: "事实记忆"}[channel]
                    label = mem["title"]
                    description = f"{mem['title']}；相关表达：{mem['keywords']}；主题：{channel_text}。"
                else:
                    label = labels.get(leaf, leaf)
                    description = descriptions.get(leaf, f"{leaf} 相关内容。")
                store.create_index(path, label, description)
        mapping[mem["key"]] = store.create_memory(mem["index_path"], mem["title"], mem.get("keywords", ""),
                                                   mem.get("reply_text", ""), action=action_for(mem))
    return mapping


def store_snapshot(store: Any) -> dict[str, Any]:
    schema_rows = [tuple(r) for r in store._conn.execute(
        "SELECT type, name, tbl_name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name")]
    schema_hash = hashlib.sha256(json.dumps(schema_rows, ensure_ascii=False, default=str).encode("utf-8")).hexdigest()
    tables = [r[0] for r in store._conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
    persistence = {}
    for table in tables:
        # table names come exclusively from sqlite_master, never from CLI/corpus input
        rows = store._conn.execute(f'SELECT * FROM "{table}" ORDER BY rowid').fetchall()
        digest = hashlib.sha256(json.dumps([tuple(r) for r in rows], ensure_ascii=False, default=str).encode("utf-8")).hexdigest()
        persistence[table] = {"rows": len(rows), "sha256": digest}
    return {"stats": store.stats(), "memories": [{"id": m["id"], "hit_count": m["hit_count"]}
             for p in store.all_paths() for m in store.find_memories(p)],
            "conversations": store._conn.execute("SELECT COUNT(*) FROM conversation").fetchone()[0],
            "hit_logs": store._conn.execute("SELECT COUNT(*) FROM hit_log").fetchone()[0],
            "persistent_tables": persistence, "schema_sha256": schema_hash}


class InstrumentedLayaClient(LayaClient):
    """Counts actual HTTP calls and distinguishes real embed responses from Dice fallback."""
    def __init__(self, base_url: str, timeout: float = 20.0):
        super().__init__(base_url, timeout)
        self.calls: list[dict[str, Any]] = []
        self.embedding: Counter[str] = Counter()
        self.embedding_used = 0

    def _embed_texts(self, texts: list[str]) -> list[list[float]] | None:
        vectors = super()._embed_texts(texts)
        if vectors is not None:
            self.embedding_used += len(vectors)
            self.embedding["valid_text_count"] += len(texts)
            self.embedding["valid_vector_count"] += len(vectors)
            if self.calls and self.calls[-1].get("method") == "embed":
                self.calls[-1]["valid_text_count"] = len(texts)
                self.calls[-1]["valid_vector_count"] = len(vectors)
        return vectors

    def _request(self, method: str, path: str, body: bytes | None = None) -> dict[str, Any]:
        t0 = time.perf_counter()
        rec = {"method": "decide" if path == "/decide" else "embed" if path == "/embed" else "other",
               "ok": False, "error_type": None, "elapsed_ms": None, "input_text_count": None,
               "vector_count": None, "valid_text_count": None, "valid_vector_count": None}
        if path == "/embed" and body:
            try: rec["input_text_count"] = len(json.loads(body.decode("utf-8")).get("texts", []))
            except Exception: pass
        try:
            result = super()._request(method, path, body)
            rec["ok"] = True
            if path == "/embed":
                vectors = result.get("vectors")
                if isinstance(vectors, list) and all(isinstance(v, list) and v for v in vectors):
                    rec["vector_count"] = len(vectors)
            return result
        except Exception as exc:
            rec["error_type"] = type(exc).__name__
            raise
        finally:
            rec["elapsed_ms"] = round((time.perf_counter() - t0) * 1000, 3)
            self.calls.append(rec)


def evaluate(corpus: dict[str, Any], store: Any, client: Any, key_to_id: dict[str, int],
             checkpoint: Callable[[dict[str, Any]], None] | None = None,
             limit: int | None = None) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    rows = []
    key_by_id = {mid: key for key, mid in key_to_id.items()}
    for q in corpus["queries"][:limit]:
        call_begin = len(getattr(client, "calls", []))
        elapsed: dict[str, float | None] = {}
        errors: dict[str, str] = {}
        t0 = time.perf_counter()
        try: exact = store.match_memory_exact(q["text"])
        except Exception as exc: exact = None; errors["exact"] = type(exc).__name__
        elapsed["exact"] = round((time.perf_counter()-t0)*1000, 3)
        t0 = time.perf_counter()
        try: route = client.route_text(q["text"], store, config=ROUTE_CONFIG)
        except Exception as exc: route = None; errors["laya_route"] = type(exc).__name__
        elapsed["laya_route"] = round((time.perf_counter()-t0)*1000, 3)
        # Snapshot immediately before semantic shortlist: a routing shortlist must
        # not make the later semantic measurement appear embedding-backed.
        embedding_used_before = getattr(client, "embedding_used", 0)
        t0 = time.perf_counter()
        try: semantic = client.shortlist_memories(q["text"], store, k=3, min_score=.45)
        except Exception as exc: semantic = []; errors["semantic_shortlist"] = type(exc).__name__
        elapsed["semantic_shortlist"] = round((time.perf_counter()-t0)*1000, 3)
        method_calls = getattr(client, "calls", [])[call_begin:]
        semantic_rows = []
        for item in semantic:
            key = key_by_id.get(item.get("memory", {}).get("id"))
            semantic_rows.append({"key": key, "score": item.get("score")})
        sem_keys = [r["key"] for r in semantic_rows if r["key"] is not None]
        relevant = set(q["relevant_keys"])
        exact_mem = exact.get("memory") if exact else None
        route_key = None
        if getattr(route, "hit", False) and getattr(route, "memory", None):
            route_key = key_by_id.get(route.memory.get("id"))
        row = {"query_id": q["id"], "text": q["text"], "category": q.get("category"),
               "relevant_keys": q["relevant_keys"], "execution_allowed": q["execution_allowed"],
               "exact_key": key_by_id.get(exact_mem.get("id")) if exact_mem else None,
               "laya_route": {"hit": bool(getattr(route, "hit", False)), "key": route_key,
                             "path": getattr(route, "path", None), "reason": getattr(route, "reason", ""),
                             "trace": getattr(route, "trace", [])},
               "semantic": semantic_rows,
               "method_elapsed_ms": elapsed,
               "method_error_types": errors,
               "semantic_embedding_mode": "real_embedding" if getattr(client, "embedding_used", 0) > embedding_used_before else "dice_fallback",
               "http_calls": method_calls,
               "diagnostics": {"semantic_any_relevant": bool(relevant.intersection(sem_keys)),
                               "semantic_top1_relevant": bool(sem_keys and sem_keys[0] in relevant),
                               "route_related_candidate": route_key in relevant if route_key else False}}
        if any(r["key"] is None for r in semantic_rows):
            row["diagnostics"]["unknown_memory_id_count"] = sum(r["key"] is None for r in semantic_rows)
        if q.get("category") == "paraphrase":
            row["diagnostics"].update({"semantic_top3_recall": bool(relevant.intersection(sem_keys)),
                                       "semantic_mrr": next((1 / (i + 1) for i, k in enumerate(sem_keys) if k in relevant), 0.0),
                                       "exact_top1_relevant": bool(exact_mem and key_by_id.get(exact_mem.get("id")) in relevant),
                                       "laya_route_top1_relevant": bool(route_key and route_key in relevant),
                                       "laya_route_hit": bool(getattr(route, "hit", False))})
        rows.append(row)
        if checkpoint: checkpoint(row)
    return rows, summarize(corpus, rows)


def summarize(corpus: dict[str, Any], rows: list[dict[str, Any]]) -> dict[str, Any]:
    paraphrases = [r for r in rows if r["category"] == "paraphrase"]
    related = [r for r in rows if r["category"] == "non_executing_related"]
    out_scope = [r for r in rows if r["category"] == "out_of_scope"]
    def rate(n: int, d: int) -> float | None: return round(n / d, 4) if d else None
    relevant_sem = [r for r in paraphrases if r["diagnostics"]["semantic_top3_recall"]]
    reciprocal = [r["diagnostics"]["semantic_mrr"] for r in paraphrases]
    real_embedding = sum(r["semantic_embedding_mode"] == "real_embedding" for r in rows)
    out_scope_nonempty = sum(bool(r["semantic"]) for r in out_scope)
    method_failures: Counter[str] = Counter()
    for r in rows:
        for method, error_type in r.get("method_error_types", {}).items():
            method_failures[f"{method}:{error_type}"] += 1
        for call in r["http_calls"]:
            if call.get("error_type"):
                method_failures[f"http_{call['method']}:{call['error_type']}"] += 1
    return {"corpus_scope": corpus.get("scope"), "query_count": len(rows),
            "category_counts": dict(Counter(r["category"] for r in rows)),
            "paraphrase_recall_denominator": len(paraphrases),
            "semantic_top1_recall": rate(sum(r["diagnostics"]["semantic_top1_relevant"] for r in paraphrases), len(paraphrases)),
            "semantic_top3_recall": rate(len(relevant_sem), len(paraphrases)),
            "semantic_mrr": round(sum(reciprocal) / len(reciprocal), 4) if reciprocal else None,
            "exact_top1_recall": rate(sum(r["diagnostics"]["exact_top1_relevant"] for r in paraphrases), len(paraphrases)),
            "laya_route_top1_recall": rate(sum(r["diagnostics"]["laya_route_top1_relevant"] for r in paraphrases), len(paraphrases)),
            "laya_route_hit_coverage": rate(sum(r["diagnostics"]["laya_route_hit"] for r in paraphrases), len(paraphrases)),
            "nonexec_topical_diagnostics": {"denominator": len(related),
                                    "topical_candidate_coverage": rate(sum(any(x["key"] in r["relevant_keys"] for x in r["semantic"]) for r in related), len(related)),
                                    "route_related_candidate_rate": rate(sum(r["laya_route"]["hit"] and r["laya_route"]["key"] in r["relevant_keys"] for r in related), len(related)),
                                    "execution_authorized_count": sum(r["execution_allowed"] for r in related)},
            "out_of_scope_diagnostics": {"denominator": len(out_scope),
                                    "nonempty_candidate_rate": rate(out_scope_nonempty, len(out_scope)),
                                    "route_hit_rate": rate(sum(r["laya_route"]["hit"] for r in out_scope), len(out_scope)),
                                    "exact_nonempty_rate": rate(sum(r["exact_key"] is not None for r in out_scope), len(out_scope))},
            "embedding_mode_counts": {"real_embedding_query_count": real_embedding,
                                      "dice_fallback_query_count": len(rows) - real_embedding},
            "method_failure_counts": dict(method_failures),
            "latency": latency_summary(rows),
            "cost_proxy": {"decide_http_calls": sum(c["method"] == "decide" for r in rows for c in r["http_calls"]),
                           "embed_http_calls": sum(c["method"] == "embed" for r in rows for c in r["http_calls"]),
                           "embedding_input_texts": sum(c.get("input_text_count") or 0 for r in rows for c in r["http_calls"] if c["method"] == "embed"),
                           "cloud_tokens": "not applicable", "cloud_currency": "not applicable"}}


def source_hashes() -> dict[str, str]:
    out = {}
    for name in ("laya_client.py", "laya_service.py", "benchmark_laya_retrieval.py"):
        path = Path(__file__).with_name(name)
        out[name] = hashlib.sha256(path.read_bytes()).hexdigest()
    return out


def run(corpus_path: str, output: str, base_url: str, limit: int | None = None,
        client_factory: Callable[[str], Any] = InstrumentedLayaClient,
        store_factory: Callable[[str], Any] = MemoryStore) -> dict[str, Any]:
    corpus_bytes = Path(corpus_path).read_bytes()
    corpus = validate_corpus(json.loads(corpus_bytes))
    outdir = Path(output); outdir.mkdir(parents=True, exist_ok=True)
    if (outdir / "summary.json").exists() and limit is None:
        raise FileExistsError("summary.json already exists; choose a fresh output directory")
    client = client_factory(loopback_url(base_url))
    health = client.health()
    with tempfile.TemporaryDirectory(prefix="laya-retrieval-") as tmp:
        store = store_factory(str(Path(tmp) / "synthetic.sqlite3"))
        try:
            key_to_id = seed_store(store, corpus["memories"])
            before = store_snapshot(store)
            traces = outdir / "per_query.jsonl"
            if traces.exists(): traces.unlink()
            def checkpoint(row: dict[str, Any]) -> None:
                with traces.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(row, ensure_ascii=False) + "\n")
            rows, summary = evaluate(corpus, store, client, key_to_id, checkpoint, limit)
            after = store_snapshot(store)
            summary.update({"corpus_sha256": hashlib.sha256(corpus_bytes).hexdigest(),
                            "frozen_subset_counts": {"memories": len(corpus["memories"]), "queries": len(corpus["queries"]),
                                                     "evaluated_queries": len(rows), "is_debug_limit": limit is not None},
                            "service_health": health, "source_sha256": source_hashes(),
                            "temporary_seed_only": True, "seed_memory_id_by_key": key_to_id,
                            "store_before": before, "store_after": after,
                            "store_unchanged": before == after,
                            "cold_service_or_query_warmup": "not measured; service pre-existing state is reported by health only",
                            "embedding_observed": getattr(client, "embedding", {}),
                            "failure_counts_by_type": dict(Counter(c["error_type"] for c in getattr(client, "calls", []) if c["error_type"]))})
            (outdir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
            return summary
        finally:
            store.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--corpus", required=True)
    parser.add_argument("--output", required=True, help="output directory for per_query.jsonl and summary.json")
    parser.add_argument("--base-url", required=True, help="explicit http://127.0.0.1:PORT or localhost loopback URL")
    parser.add_argument("--limit", type=int, help="debug-only prefix limit; never a full benchmark result")
    args = parser.parse_args(argv)
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be positive")
    try:
        run(args.corpus, args.output, args.base_url, args.limit)
    except Exception as exc:
        parser.exit(2, f"benchmark failed ({type(exc).__name__})\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
