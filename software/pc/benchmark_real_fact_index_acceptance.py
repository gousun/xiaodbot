"""Privacy-safe acceptance run for fact evidence indexing on a private DB copy.

Reads only the frozen artifact baseline named below. All writes, schema setup,
synthetic turns and sidecar work happen under a private 0700 directory. Stdout
and the JSON report contain aggregate counts, booleans and hashes only.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
from pathlib import Path
import secrets
import sqlite3
import sys
from urllib.parse import quote

from fact_evidence_index import FactEvidenceIndex
from fact_recall import recall_user_facts
from memory_store import MemoryStore


ARTIFACT_DIR = Path("/home/gousun/.codex/artifacts/spheribot-20261009-newversion")
SOURCE_DB = ARTIFACT_DIR / "real-memory-baseline.sqlite3"
PRIVATE_DIR = ARTIFACT_DIR / "verification-private"
SOURCE_COPY = PRIVATE_DIR / "source-copy.sqlite3"
SIDECAR = PRIVATE_DIR / "fact-evidence.sqlite3"
REPORT = ARTIFACT_DIR / "fact-index-acceptance-report.json"
SYNTHETIC_ASSERTION = "我最喜欢喝咖啡"
SYNTHETIC_CORRECTION = "我更喜欢喝茶"
SYNTHETIC_RETRACTION = "我不喜欢茶"


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _private_dir() -> None:
    if PRIVATE_DIR.is_symlink():
        raise RuntimeError("private directory must not be a symlink")
    PRIVATE_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(PRIVATE_DIR, 0o700)


def _copy_sqlite_snapshot() -> None:
    if not SOURCE_DB.is_file() or SOURCE_DB.is_symlink():
        raise FileNotFoundError("authorized baseline path unavailable")
    for stale in (SOURCE_COPY, Path(str(SOURCE_COPY) + "-wal"), Path(str(SOURCE_COPY) + "-shm")):
        if stale.exists():
            stale.unlink()
    source_uri = "file:" + quote(str(SOURCE_DB.resolve()), safe="/:@") + "?mode=ro"
    source = sqlite3.connect(source_uri, uri=True)
    destination = sqlite3.connect(str(SOURCE_COPY))
    try:
        source.backup(destination, pages=256)
    finally:
        destination.close()
        source.close()
    os.chmod(SOURCE_COPY, 0o600)
    for suffix in ("-wal", "-shm"):
        sidefile = Path(str(SOURCE_COPY) + suffix)
        if sidefile.exists():
            os.chmod(sidefile, 0o600)


def _set_private_text(store: MemoryStore, turn_id: int, text: str) -> None:
    with store._lock:
        store._conn.execute("UPDATE conversation SET text = ? WHERE id = ?", (text, turn_id))
        store._conn.commit()


def _source_user_turn_count(store: MemoryStore) -> int:
    with store._lock:
        row = store._conn.execute("SELECT COUNT(*) FROM conversation WHERE role = 'user'").fetchone()
    return int(row[0])


def _validate_all_index_rows(index: FactEvidenceIndex, store: MemoryStore, key: bytes) -> dict:
    """Compare every indexed row with source by id; keep no source values in report."""
    rows = index._conn.execute(
        "SELECT turn_id, topic, ts, text, source_memory_id, source_outcome "
        "FROM fact_evidence ORDER BY turn_id, topic"
    )
    count = mismatch_count = 0
    digest = hmac.new(key, digestmod=hashlib.sha256)
    batch: list[sqlite3.Row] = []

    def check(items: list[sqlite3.Row]) -> None:
        nonlocal count, mismatch_count
        if not items:
            return
        fresh = store.get_user_conversation_rows_by_ids([int(row["turn_id"]) for row in items])
        for old in items:
            count += 1
            source = fresh.get(int(old["turn_id"]))
            valid = bool(source and source.get("role") == "user"
                         and str(source.get("ts") or "") == str(old["ts"] or "")
                         and str(source.get("text") or "") == str(old["text"] or "")
                         and source.get("memory_id") == old["source_memory_id"]
                         and source.get("outcome") == old["source_outcome"]
                         and old["topic"] in FactEvidenceIndex._topics(source))
            if not valid:
                mismatch_count += 1
            material = json.dumps(
                [int(old["turn_id"]), str(old["topic"]), str(old["ts"]), str(old["text"]),
                 old["source_memory_id"], old["source_outcome"], bool(valid)],
                ensure_ascii=False, separators=(",", ":"),
            ).encode("utf-8")
            digest.update(material)

    for row in rows:
        batch.append(row)
        if len(batch) >= 400:
            check(batch)
            batch = []
    check(batch)

    topics = [row[0] for row in index._conn.execute("SELECT DISTINCT topic FROM fact_evidence")]
    valid_ids = set()
    if topics:
        for row in index.iter_topic_rows(store, topics):
            valid_ids.add(int(row["id"]))
    return {
        "entries": count,
        "valid_entries": count - mismatch_count,
        "mismatch_entries": mismatch_count,
        "validated_source_rows": len(valid_ids),
        "hmac_sha256": digest.hexdigest(),
    }


def _recall_has_turn(text: str, store: MemoryStore, turn_id: int,
                     evidence_index: FactEvidenceIndex | None) -> bool:
    fact = recall_user_facts(text, store, evidence_index=evidence_index)
    return bool(fact and turn_id in fact.get("source_turn_ids", []))


def run() -> dict:
    _private_dir()
    if SIDECAR.exists():
        SIDECAR.unlink()
    source_hash_before = _sha256(SOURCE_DB)
    _copy_sqlite_snapshot()
    copy_hash = _sha256(SOURCE_COPY)
    key = secrets.token_bytes(32)
    metrics: dict = {"baseline_sha256_before": source_hash_before,
                     "private_copy_sha256": copy_hash}
    store = MemoryStore(str(SOURCE_COPY))
    index = FactEvidenceIndex(str(SIDECAR), page_size=400)
    os.chmod(SIDECAR, 0o600)
    try:
        watermark = index.rebuild(store)
        integrity = _validate_all_index_rows(index, store, key)
        metrics["full_rebuild"] = {
            "watermark": watermark,
            "source_max_turn_id": store.conversation_max_turn_id(),
            "source_user_turns_scanned": _source_user_turn_count(store),
            **integrity,
            "pass": integrity["mismatch_entries"] == 0,
        }

        synthetic_id = store.append_turn("user", SYNTHETIC_ASSERTION)
        inc_mark = index.sync(store)
        after_increment = _validate_all_index_rows(index, store, key)
        stable_count = index._conn.execute("SELECT COUNT(*) FROM fact_evidence").fetchone()[0]
        repeat_mark = index.sync(store)
        repeat_count = index._conn.execute("SELECT COUNT(*) FROM fact_evidence").fetchone()[0]
        indexed_recall = _recall_has_turn("我最喜欢喝什么饮料？", store, synthetic_id, index)
        legacy_recall = _recall_has_turn("我最喜欢喝什么饮料？", store, synthetic_id, None)
        metrics["incremental"] = {
            "synthetic_turn_indexed": inc_mark >= synthetic_id and indexed_recall,
            "legacy_fallback_available": legacy_recall,
            "repeat_sync_idempotent": repeat_mark == inc_mark and repeat_count == stable_count,
            "integrity_pass": after_increment["mismatch_entries"] == 0,
            "entries": stable_count,
            "hmac_sha256": after_increment["hmac_sha256"],
        }

        _set_private_text(store, synthetic_id, SYNTHETIC_CORRECTION)
        stale_rejected = not any(int(row["id"]) == synthetic_id
                                 for row in index.topic_rows(store, ["favorite_drink"]))
        correction_mark = index.rebuild(store)
        correction_seen = _recall_has_turn("我最喜欢喝什么饮料？", store, synthetic_id, index)
        metrics["source_correction"] = {
            "stale_sidecar_evidence_rejected": stale_rejected,
            "rebuilt_watermark": correction_mark,
            "corrected_source_recalled": correction_seen,
            "pass": stale_rejected and correction_seen,
        }

        _set_private_text(store, synthetic_id, SYNTHETIC_RETRACTION)
        retraction_stale_rejected = not any(int(row["id"]) == synthetic_id
                                            for row in index.topic_rows(store, ["favorite_drink"]))
        index.sync(store)  # same source high-watermark is intentionally a no-op
        legacy_after_retraction = _recall_has_turn("我最喜欢喝什么饮料？", store, synthetic_id, None)
        metrics["source_retraction"] = {
            "stale_sidecar_evidence_rejected": retraction_stale_rejected,
            "legacy_fallback_does_not_restore_retracted_turn": not legacy_after_retraction,
            "pass": retraction_stale_rejected and not legacy_after_retraction,
        }

        final_mark = index.rebuild(store)
        final_integrity = _validate_all_index_rows(index, store, key)
        metrics["final_private_index"] = {
            "watermark": final_mark,
            "source_max_turn_id": store.conversation_max_turn_id(),
            "source_user_turns_scanned": _source_user_turn_count(store),
            **final_integrity,
            "pass": final_integrity["mismatch_entries"] == 0,
        }
        index.close()
        index = None
        fallback_no_sidecar = not _recall_has_turn("我最喜欢喝什么饮料？", store, synthetic_id, None)
        reopened = FactEvidenceIndex(str(SIDECAR), page_size=400)
        reopen_mark = reopened.sync(store)
        metrics["rollback_reopen"] = {
            "legacy_fallback_no_stale_value": fallback_no_sidecar,
            "reopened_watermark": reopened.watermark,
            "sync_watermark": reopen_mark,
            "expected_watermark": store.conversation_max_turn_id(),
            "pass": fallback_no_sidecar and reopen_mark == store.conversation_max_turn_id(),
        }
        reopened.close()
    finally:
        if index is not None:
            index.close()
        store.close()

    source_hash_after = _sha256(SOURCE_DB)
    metrics["baseline_sha256_after"] = source_hash_after
    metrics["baseline_unchanged"] = source_hash_before == source_hash_after
    private_files = [path for path in PRIVATE_DIR.iterdir() if path.is_file()]
    metrics["private_files_mode_0600"] = bool(private_files) and all(
        (path.stat().st_mode & 0o777) == 0o600 for path in private_files
    )
    metrics["artifact_dir_mode_0700"] = (ARTIFACT_DIR.stat().st_mode & 0o777) == 0o700
    metrics["overall_pass"] = bool(
        metrics["baseline_unchanged"] and metrics["private_files_mode_0600"]
        and metrics["artifact_dir_mode_0700"]
        and metrics["full_rebuild"]["pass"] and metrics["incremental"]["synthetic_turn_indexed"]
        and metrics["incremental"]["legacy_fallback_available"]
        and metrics["incremental"]["repeat_sync_idempotent"] and metrics["incremental"]["integrity_pass"]
        and metrics["source_correction"]["pass"] and metrics["source_retraction"]["pass"]
        and metrics["final_private_index"]["pass"] and metrics["rollback_reopen"]["pass"]
    )
    return metrics


def main() -> int:
    try:
        result = run()
    except Exception as exc:  # Report class only; never print source text or row values.
        result = {"overall_pass": False, "failure_class": type(exc).__name__}
    tmp = REPORT.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(REPORT)
    os.chmod(REPORT, 0o600)
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0 if result.get("overall_pass") else 1


if __name__ == "__main__":
    sys.exit(main())
