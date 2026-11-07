"""Rebuildable, source-validated SQLite projection for deterministic person recall."""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import time
from urllib.parse import quote
from typing import Any

from entity_recall import normalize_term, parse_user_text, parse_relation_text, source_hash, stable_entity_id
from memory_facts import parse_temporal, evidence_envelope

SCHEMA_VERSION = 8


class KeywordIndex:
    def __init__(self, path: str, page_size: int = 500, profile_enabled: bool = True,
                 profile_every_retrievals: int = 10) -> None:
        if not isinstance(path, str) or not path.strip():
            raise ValueError("an explicit keyword index path is required")
        self.path = path
        self._path_identity = None if path == ":memory:" else os.path.realpath(os.path.abspath(path))
        self.page_size = max(1, min(int(page_size), 5000))
        self.profile_enabled = bool(profile_enabled)
        self.profile_every_retrievals = self._bounded_limit(profile_every_retrievals, 10, 1000000)
        if self._path_identity and os.path.basename(self._path_identity).lower().endswith(".facts.db"):
            raise ValueError("keyword index path cannot target the fact evidence sidecar")
        if self._path_identity and os.path.exists(self._path_identity):
            uri = "file:" + quote(self._path_identity, safe="/:") + "?mode=ro"
            try:
                probe = sqlite3.connect(uri, uri=True)
                try:
                    tables = {r[0] for r in probe.execute(
                        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
                finally:
                    probe.close()
            except sqlite3.Error as exc:
                raise ValueError("existing keyword index path is not safely inspectable") from exc
            if not tables.issubset({"keyword_index_meta", "entity", "entity_alias", "entity_evidence", "source_row",
                                    "person_profile_state", "person_profile_retrieval", "person_profile", "entity_relation"}):
                raise ValueError("existing database is not a dedicated keyword index")
        self._conn = sqlite3.connect(path)
        self._conn.row_factory = sqlite3.Row
        self._last_recall_diagnostics = {"included_sources": 0, "omitted_sources": 0, "context_chars": 0}
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.execute("PRAGMA journal_mode=WAL")
        with self._conn:
            self._conn.executescript("""
                CREATE TABLE IF NOT EXISTS keyword_index_meta(
                    id INTEGER PRIMARY KEY CHECK(id=1), schema_version INTEGER NOT NULL,
                    source_identity TEXT, source_watermark INTEGER NOT NULL DEFAULT 0,
                    watermark INTEGER NOT NULL DEFAULT 0, needs_rebuild INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS entity(
                    entity_id TEXT PRIMARY KEY, name TEXT NOT NULL, name_norm TEXT NOT NULL,
                    qualifier TEXT NOT NULL, anchor_turn_id INTEGER NOT NULL, anchor_hash TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS idx_entity_name ON entity(name_norm, qualifier);
                CREATE TABLE IF NOT EXISTS entity_alias(
                    alias_norm TEXT NOT NULL, alias TEXT NOT NULL, entity_id TEXT NOT NULL,
                    source_turn_id INTEGER NOT NULL, source_hash TEXT NOT NULL,
                    PRIMARY KEY(alias_norm, entity_id));
                CREATE INDEX IF NOT EXISTS idx_alias_norm ON entity_alias(alias_norm);
                CREATE TABLE IF NOT EXISTS entity_evidence(
                    evidence_id INTEGER PRIMARY KEY AUTOINCREMENT, entity_id TEXT NOT NULL,
                    source_turn_id INTEGER NOT NULL, source_hash TEXT NOT NULL, timestamp TEXT NOT NULL,
                    memory_id INTEGER, topic TEXT NOT NULL, value TEXT NOT NULL,
                    negated INTEGER NOT NULL, event_kind TEXT NOT NULL,
                    status TEXT NOT NULL, text TEXT NOT NULL,
                    source_start INTEGER NOT NULL, source_end INTEGER NOT NULL,
                    predicate TEXT NOT NULL DEFAULT '', object_value TEXT NOT NULL DEFAULT '',
                    scope TEXT NOT NULL DEFAULT '', cardinality TEXT NOT NULL DEFAULT 'single',
                    recorded_at TEXT NOT NULL DEFAULT '', valid_from TEXT, valid_to TEXT,
                    temporal_kind TEXT NOT NULL DEFAULT 'fact', temporal_precision TEXT NOT NULL DEFAULT 'unknown',
                    supersedes_id INTEGER, time_start TEXT, time_end TEXT);
                CREATE INDEX IF NOT EXISTS idx_evidence_entity_topic ON entity_evidence(entity_id,topic,status,source_turn_id);
                CREATE TABLE IF NOT EXISTS entity_relation(
                    relation_id INTEGER PRIMARY KEY AUTOINCREMENT, left_entity_id TEXT NOT NULL,
                    right_entity_id TEXT NOT NULL, relation_type TEXT NOT NULL, status TEXT NOT NULL,
                    source_turn_id INTEGER NOT NULL, source_hash TEXT NOT NULL, timestamp TEXT NOT NULL,
                    text TEXT NOT NULL, source_start INTEGER NOT NULL, source_end INTEGER NOT NULL,
                    valid_from TEXT, valid_to TEXT, temporal_kind TEXT NOT NULL DEFAULT 'fact',
                    temporal_precision TEXT NOT NULL DEFAULT 'unknown');
                CREATE INDEX IF NOT EXISTS idx_relation_left ON entity_relation(left_entity_id,status,source_turn_id);
                CREATE INDEX IF NOT EXISTS idx_relation_right ON entity_relation(right_entity_id,status,source_turn_id);
                CREATE TABLE IF NOT EXISTS source_row(
                    turn_id INTEGER PRIMARY KEY, source_hash TEXT NOT NULL,
                    timestamp TEXT NOT NULL, memory_id INTEGER, outcome TEXT);
                CREATE TABLE IF NOT EXISTS person_profile_state(
                    entity_id TEXT PRIMARY KEY, retrieval_count INTEGER NOT NULL DEFAULT 0,
                    generated_count INTEGER NOT NULL DEFAULT 0,
                    evidence_version INTEGER NOT NULL DEFAULT 0,
                    important_pending INTEGER NOT NULL DEFAULT 0,
                    important_reason TEXT NOT NULL DEFAULT '', important_changed_at TEXT NOT NULL DEFAULT '',
                    important_source_turn_ids TEXT NOT NULL DEFAULT '[]');
                CREATE TABLE IF NOT EXISTS person_profile_retrieval(
                    entity_id TEXT NOT NULL, turn_id INTEGER NOT NULL,
                    counted_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY(entity_id,turn_id));
                CREATE INDEX IF NOT EXISTS idx_profile_retrieval_turn
                    ON person_profile_retrieval(turn_id);
                CREATE TABLE IF NOT EXISTS person_profile(
                    profile_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    entity_id TEXT NOT NULL, revision INTEGER NOT NULL,
                    text TEXT NOT NULL, generated_at TEXT NOT NULL,
                    retrieval_count INTEGER NOT NULL, generated_count INTEGER NOT NULL,
                    basis_hash TEXT NOT NULL, basis_source_limit INTEGER NOT NULL,
                    basis_char_limit INTEGER NOT NULL,
                    source_evidence_ids TEXT NOT NULL, source_turn_ids TEXT NOT NULL,
                    status TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS idx_person_profile_current
                    ON person_profile(entity_id,status,revision);
            """)
            row = self._conn.execute("SELECT schema_version FROM keyword_index_meta WHERE id=1").fetchone()
            if row is None:
                self._conn.execute("INSERT INTO keyword_index_meta(id,schema_version) VALUES(1,?)", (SCHEMA_VERSION,))
            elif int(row[0]) in (5, 6, 7):
                # v6 adds independent profile metadata; preserve all v5 identity,
                # alias, evidence, source and watermark rows as-is.
                self._conn.execute("INSERT OR IGNORE INTO person_profile_state(entity_id) SELECT entity_id FROM entity")
                cols = {r[1] for r in self._conn.execute("PRAGMA table_info(entity_evidence)")}
                additions = {
                    "predicate": "TEXT NOT NULL DEFAULT ''", "object_value": "TEXT NOT NULL DEFAULT ''",
                    "scope": "TEXT NOT NULL DEFAULT ''", "cardinality": "TEXT NOT NULL DEFAULT 'single'",
                    "recorded_at": "TEXT NOT NULL DEFAULT ''", "valid_from": "TEXT", "valid_to": "TEXT",
                    "temporal_kind": "TEXT NOT NULL DEFAULT 'fact'", "temporal_precision": "TEXT NOT NULL DEFAULT 'unknown'",
                    "supersedes_id": "INTEGER", "time_start": "TEXT", "time_end": "TEXT"}
                for name, declaration in additions.items():
                    if name not in cols:
                        self._conn.execute(f"ALTER TABLE entity_evidence ADD COLUMN {name} {declaration}")
                meta_cols = {r[1] for r in self._conn.execute("PRAGMA table_info(keyword_index_meta)")}
                if "needs_rebuild" not in meta_cols:
                    self._conn.execute("ALTER TABLE keyword_index_meta ADD COLUMN needs_rebuild INTEGER NOT NULL DEFAULT 0")
                self._conn.execute("UPDATE entity_evidence SET predicate=topic,object_value=value,scope=CASE WHEN topic='preference' AND value IN ('苹果','梨','桃子','葡萄','草莓','芒果','香蕉','橙子','西瓜','樱桃','蓝莓','猕猴桃') THEN 'preference:fruit' ELSE topic END,recorded_at=timestamp WHERE predicate='' OR object_value='' OR scope='' OR recorded_at=''")
                state_cols = {r[1] for r in self._conn.execute("PRAGMA table_info(person_profile_state)")}
                for name, declaration in {"important_pending": "INTEGER NOT NULL DEFAULT 0", "important_reason": "TEXT NOT NULL DEFAULT ''", "important_changed_at": "TEXT NOT NULL DEFAULT ''", "important_source_turn_ids": "TEXT NOT NULL DEFAULT '[]'"}.items():
                    if name not in state_cols:
                        self._conn.execute(f"ALTER TABLE person_profile_state ADD COLUMN {name} {declaration}")
                self._migrate_temporal_projection()
                # A schema upgrade can recognize sources previously missed by
                # the old extractor. Rebuild from the source on the next sync.
                self._conn.execute("UPDATE keyword_index_meta SET schema_version=?,needs_rebuild=1 WHERE id=1", (SCHEMA_VERSION,))
            elif int(row[0]) != SCHEMA_VERSION:
                raise ValueError(f"unsupported keyword index schema version: {row[0]}")
        if self._path_identity and os.path.exists(self._path_identity):
            try:
                os.chmod(self._path_identity, 0o600)
            except OSError:
                pass

    def close(self) -> None:
        self._conn.close()

    def _migrate_temporal_projection(self) -> None:
        """Reproject only derivable sidecar fields; source turns remain untouched."""
        rows = self._conn.execute("SELECT evidence_id,entity_id,topic,value,text,timestamp,status,source_turn_id FROM entity_evidence").fetchall()
        for row in rows:
            fact_type = "state" if row["topic"] == "residence" else "event" if row["topic"] == "experience" else "fact"
            temporal = parse_temporal(row["text"], row["timestamp"], fact_type=fact_type)
            value = row["value"]
            if row["topic"] == "preference":
                fruit = {"苹果", "梨", "桃子", "葡萄", "草莓", "芒果", "香蕉", "橙子", "西瓜", "樱桃", "蓝莓", "猕猴桃"}
                scope, cardinality = ("preference:fruit" if value in fruit else "preference:general"), "multi"
            elif row["topic"] == "residence":
                scope, cardinality = "residence", "single"
            else:
                scope, cardinality = row["topic"], "single"
            self._conn.execute("UPDATE entity_evidence SET predicate=?,object_value=?,scope=?,cardinality=?,recorded_at=?,time_start=?,time_end=?,valid_from=?,valid_to=?,temporal_kind=?,temporal_precision=? WHERE evidence_id=?",
                (row["topic"], value, scope, cardinality, row["timestamp"], temporal["time_start"], temporal["time_end"],
                 temporal["valid_from"], temporal["valid_to"], temporal["temporal_kind"], temporal["precision"], row["evidence_id"]))
        # Reconstruct residence intervals from the order of effective dates.
        # Later-recorded backfill therefore cannot become the current address.
        residences = self._conn.execute("SELECT evidence_id,entity_id,valid_from,value,status FROM entity_evidence WHERE topic='residence' AND valid_from IS NOT NULL AND status NOT IN ('retracted','conflict','future_plan') ORDER BY entity_id,valid_from,source_turn_id,evidence_id").fetchall()
        grouped: dict[str, list[sqlite3.Row]] = {}
        for row in residences:
            grouped.setdefault(row["entity_id"], []).append(row)
        from datetime import date, timedelta
        for entity_id, items in grouped.items():
            for index, item in enumerate(items):
                later = next((row for row in items[index + 1:] if row["valid_from"] > item["valid_from"]), None)
                valid_to = (date.fromisoformat(later["valid_from"]) - timedelta(days=1)).isoformat() if later else None
                status = "historical" if later else "current"
                self._conn.execute("UPDATE entity_evidence SET valid_to=?,status=? WHERE evidence_id=?", (valid_to, status, item["evidence_id"]))
        self._conn.execute("UPDATE person_profile SET status='stale' WHERE status='current'")

    def _profile_state(self, entity_id: str, create: bool = False):
        row = self._conn.execute("SELECT * FROM person_profile_state WHERE entity_id=?", (entity_id,)).fetchone()
        if row is None and create:
            self._conn.execute("INSERT OR IGNORE INTO person_profile_state(entity_id) VALUES(?)", (entity_id,))
            row = self._conn.execute("SELECT * FROM person_profile_state WHERE entity_id=?", (entity_id,)).fetchone()
        return row

    def _profile_changed(self, entity_id: str) -> None:
        self._profile_state(entity_id, create=True)
        self._conn.execute("UPDATE person_profile_state SET evidence_version=evidence_version+1 WHERE entity_id=?", (entity_id,))
        self._conn.execute("UPDATE person_profile SET status='stale' WHERE entity_id=? AND status='current'", (entity_id,))

    def _important_changed(self, entity_id: str, reason: str, turn_id: int) -> None:
        self._profile_state(entity_id, create=True)
        current = self._profile_state(entity_id)
        ids = self._json_ids(current["important_source_turn_ids"])
        if int(turn_id) not in ids:
            ids.append(int(turn_id))
        self._conn.execute("UPDATE person_profile_state SET important_pending=1,important_reason=?,important_changed_at=CURRENT_TIMESTAMP,important_source_turn_ids=? WHERE entity_id=?",
                           (reason, json.dumps(ids[-24:]), entity_id))

    @staticmethod
    def _bounded_limit(value, default, maximum):
        try:
            return max(1, min(maximum, int(value)))
        except (TypeError, ValueError):
            return default

    @staticmethod
    def _json_ids(value):
        try:
            result = json.loads(value or "[]")
            return result if isinstance(result, list) else []
        except (TypeError, ValueError):
            return []

    def _current_profile_material(self, store, entity_id: str, source_limit: int,
                                   char_limit: int, cancel_event=None, deadline=None):
        """Return bounded, exact-source evidence and a basis over its live bytes."""
        source_limit = self._bounded_limit(source_limit, 12, 12)
        char_limit = self._bounded_limit(char_limit, 6000, 6000)
        self._check(cancel_event, deadline)
        state = self._profile_state(entity_id)
        state_values = {"evidence_version": 0, "retrieval_count": 0, "generated_count": 0} if state is None else state
        entity = self._conn.execute("SELECT anchor_turn_id,anchor_hash FROM entity WHERE entity_id=?", (entity_id,)).fetchone()
        anchor_valid = False
        if entity is not None:
            anchor_turn = int(entity["anchor_turn_id"])
            anchor_row = self._fresh_rows(store, [anchor_turn], cancel_event, deadline).get(anchor_turn)
            anchor_valid = bool(anchor_row and source_hash(anchor_row) == entity["anchor_hash"])
        rows = self._conn.execute(
            "SELECT evidence_id,source_turn_id,source_hash,timestamp,topic,value,negated,status,text,source_start,source_end "
            "FROM entity_evidence WHERE entity_id=? AND status='current' "
            "ORDER BY source_turn_id DESC,evidence_id DESC LIMIT 48", (entity_id,)).fetchall()
        # A conflict suppresses all profile evidence for its topic.
        conflicts = {r[0] for r in self._conn.execute(
            "SELECT DISTINCT topic FROM entity_evidence WHERE entity_id=? AND status='conflict' LIMIT 48", (entity_id,))}
        rows = [r for r in rows if r["topic"] not in conflicts]
        picked, chars, verified = [], 0, {}
        for r in rows if anchor_valid else []:
            if len(picked) >= source_limit or chars >= char_limit:
                break
            self._check(cancel_event, deadline)
            turn = int(r["source_turn_id"])
            if turn not in verified:
                verified.update(self._fresh_rows(store, [turn], cancel_event, deadline))
            original = verified.get(turn)
            if not original or source_hash(original) != r["source_hash"]:
                continue
            raw = str(original.get("text") or "")
            start, end = int(r["source_start"]), int(r["source_end"])
            evidence_text = str(r["text"] or "")
            if start < 0 or end < start or end > len(raw) or raw[start:end] != evidence_text:
                continue
            evidence_id = int(r["evidence_id"])
            record = {"evidence_id": str(evidence_id), "turn_id": turn, "topic": r["topic"],
                      "text": evidence_text, "timestamp": r["timestamp"], "status": "current",
                      "source_hash": r["source_hash"], "start": start, "end": end}
            if chars + len(evidence_text) > char_limit:
                continue
            picked.append(record)
            chars += len(evidence_text)
        basis_payload = {
            "entity_id": entity_id, "evidence_version": int(state_values["evidence_version"]),
            "anchor_hash": entity["anchor_hash"] if entity is not None else None,
            "anchor_valid": anchor_valid,
            "sources": [{k: row[k] for k in ("evidence_id", "turn_id", "topic", "text", "timestamp", "status", "source_hash", "start", "end")} for row in picked],
            "conflicts": sorted(conflicts), "source_limit": source_limit, "char_limit": char_limit,
        }
        basis = hashlib.sha256(json.dumps(basis_payload, ensure_ascii=False, sort_keys=True,
                                          separators=(",", ":")).encode("utf-8")).hexdigest()
        return picked, basis, int(state_values["retrieval_count"]), int(state_values["generated_count"])

    def _valid_profile(self, store, entity_id: str, cancel_event=None, deadline=None):
        row = self._conn.execute("SELECT * FROM person_profile WHERE entity_id=? AND status='current' "
                                 "ORDER BY revision DESC LIMIT 1", (entity_id,)).fetchone()
        if row is None:
            return None
        material, basis, _count, _generated = self._current_profile_material(
            store, entity_id, row["basis_source_limit"], row["basis_char_limit"], cancel_event, deadline)
        requested_ids = [str(v) for v in self._json_ids(row["source_evidence_ids"])]
        by_id = {source["evidence_id"]: source for source in material}
        selected = [by_id.get(evidence_id) for evidence_id in requested_ids]
        reconstructed = "；".join(source["text"] for source in selected if source is not None)
        valid = (basis == row["basis_hash"] and bool(requested_ids) and
                 all(source is not None for source in selected) and
                 reconstructed == row["text"] and len(reconstructed) <= 300 and
                 [int(source["turn_id"]) for source in selected if source] == self._json_ids(row["source_turn_ids"]))
        if not valid:
            self._conn.execute("UPDATE person_profile SET status='stale' WHERE profile_id=? AND status='current'", (row["profile_id"],))
            self._check(cancel_event, deadline)
            return None
        return {"text": row["text"], "revision": int(row["revision"]), "generated_at": row["generated_at"],
                "basis_count": int(row["generated_count"]), "source_turn_ids": self._json_ids(row["source_turn_ids"]),
                "source_timestamps": {str(int(source["turn_id"])): source["timestamp"] for source in selected if source is not None},
                "status": "current"}

    @staticmethod
    def _check(cancel_event=None, deadline=None):
        if cancel_event is not None and cancel_event.is_set():
            raise InterruptedError("keyword index operation cancelled")
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError("keyword index deadline exceeded")

    @staticmethod
    def _source(store: Any) -> str:
        fn = getattr(store, "conversation_source_identity", None)
        if not callable(fn):
            raise TypeError("store must expose conversation_source_identity()")
        identity = str(fn())
        if identity.startswith("memory:"):
            return identity
        canonical = os.path.realpath(os.path.abspath(identity))
        stat = os.stat(canonical)
        # st_dev can change when a removable/mounted volume is enumerated after
        # reboot. Keep the durable binding to path + inode; use live dev+inode
        # only for same-file safety checks below.
        return f"{canonical}#ino={stat.st_ino}"

    def _verify_path(self, store: Any) -> str:
        source = self._source(store)
        source_path = source.split("#ino=", 1)[0]
        if self._path_identity is not None and self._path_identity == source_path:
            raise ValueError("keyword index path must differ from conversation database")
        if self._path_identity is not None:
            try:
                if os.path.samefile(self._path_identity, source_path):
                    raise ValueError("keyword index path must not share the source database file")
            except (FileNotFoundError, OSError):
                pass
        bound = self._conn.execute("SELECT source_identity FROM keyword_index_meta WHERE id=1").fetchone()[0]
        if bound is not None and bound != source:
            raise ValueError("keyword index is bound to a different conversation source")
        return source

    @staticmethod
    def _max_id(store):
        return int(store.conversation_max_turn_id())

    def _rows(self, store, after, through):
        return store.iter_user_conversation_rows(after_id=after, through_id=through, page_size=self.page_size)

    def _resolve(self, name: str, qualifier: str = "") -> list[sqlite3.Row]:
        if qualifier:
            return self._conn.execute("SELECT * FROM entity WHERE name_norm=? AND qualifier=?",
                                      (normalize_term(name), qualifier)).fetchall()
        return self._conn.execute("SELECT * FROM entity WHERE name_norm=? ORDER BY entity_id",
                                  (normalize_term(name),)).fetchall()

    def _apply_row(self, row: dict[str, Any], source: str) -> None:
        if row.get("role") != "user":
            return
        turn = int(row["id"])
        text = str(row.get("text") or "")
        digest = source_hash(row)
        events = parse_user_text(text)
        relation_events = parse_relation_text(text)
        if not events and not relation_events:
            return
        touched_profiles: set[str] = set()
        self._conn.execute("INSERT OR REPLACE INTO source_row VALUES(?,?,?,?,?)",
                           (turn, digest, str(row.get("ts") or ""), row.get("memory_id"), row.get("outcome")))
        for rel in relation_events:
            left, right = self._resolve(rel["left_name"]), self._resolve(rel["right_name"])
            if len(left) != 1 or len(right) != 1 or left[0]["entity_id"] == right[0]["entity_id"]:
                continue
            if rel.get("negated"):
                left_id, right_id = left[0]["entity_id"], right[0]["entity_id"]
                existing = self._conn.execute(
                    "SELECT relation_id FROM entity_relation WHERE left_entity_id=? AND right_entity_id=? "
                    "AND relation_type=? AND status IN ('current','historical') UNION ALL "
                    "SELECT relation_id FROM entity_relation WHERE left_entity_id=? AND right_entity_id=? "
                    "AND relation_type=? AND status IN ('current','historical') LIMIT 1",
                    (left_id, right_id, rel["relation_type"], right_id, left_id, rel["relation_type"])).fetchone()
                if existing is None:
                    continue
                status = "historical" if rel.get("relationship_action") == "ceased" else "retracted"
                effective = parse_temporal(text, str(row.get("ts") or ""), fact_type="event")
                valid_to = effective.get("time_start") or (str(row.get("ts") or "")[:10] or None)
                self._conn.execute(
                    "UPDATE entity_relation SET status=?,valid_to=? WHERE left_entity_id=? AND right_entity_id=? "
                    "AND relation_type=? AND status IN ('current','historical')",
                    (status, valid_to, left_id, right_id, rel["relation_type"]))
                self._conn.execute(
                    "UPDATE entity_relation SET status=?,valid_to=? WHERE left_entity_id=? AND right_entity_id=? "
                    "AND relation_type=? AND status IN ('current','historical')",
                    (status, valid_to, right_id, left_id, rel["relation_type"]))
                self._conn.execute(
                    "UPDATE entity_evidence SET status=? WHERE entity_id IN (?,?) AND topic='relationship' "
                    "AND event_kind='relation' AND status IN ('current','historical') AND source_turn_id IN "
                    "(SELECT source_turn_id FROM entity_relation WHERE relation_type=? AND status=? "
                    "AND ((left_entity_id=? AND right_entity_id=?) OR (left_entity_id=? AND right_entity_id=?)))",
                    (status, left_id, right_id, rel["relation_type"], status,
                     left_id, right_id, right_id, left_id))
                for endpoint, other_endpoint in ((left_id, right_id), (right_id, left_id)):
                    self._conn.execute(
                        "INSERT INTO entity_evidence(entity_id,source_turn_id,source_hash,timestamp,memory_id,topic,value,negated,event_kind,status,text,source_start,source_end,predicate,object_value,scope,cardinality,recorded_at,valid_from,valid_to,temporal_kind,temporal_precision,time_start,time_end) "
                        "VALUES(?,?,?,?,?,'relationship',?,1,'relation_retract','retracted',?,?,?,?,?,?, 'multi',?,?,?,?,?,?,?)",
                        (endpoint, turn, digest, str(row.get("ts") or ""), row.get("memory_id"),
                         rel["relation_type"], rel["text"], rel["start"], rel["end"], "relationship",
                         other_endpoint, "relationship", str(row.get("ts") or ""),
                         effective["valid_from"], valid_to, "event", effective["precision"],
                         effective["time_start"], effective["time_end"]))
                    touched_profiles.add(endpoint)
                    self._important_changed(endpoint, "relationship_retraction", turn)
                continue
            temporal = parse_temporal(rel["text"], str(row.get("ts") or ""))
            if rel["relation_type"].startswith("共同参与活动"):
                temporal["temporal_kind"] = "event"
            inserted = self._conn.execute("INSERT INTO entity_relation(left_entity_id,right_entity_id,relation_type,status,source_turn_id,source_hash,timestamp,text,source_start,source_end,valid_from,valid_to,temporal_kind,temporal_precision) VALUES(?,?,?,'current',?,?,?,?,?,?,?,?,?,?)",
                (left[0]["entity_id"], right[0]["entity_id"], rel["relation_type"], turn, digest,
                 str(row.get("ts") or ""), rel["text"], rel["start"], rel["end"], temporal["valid_from"], temporal["valid_to"], temporal["temporal_kind"], temporal["precision"]))
            if inserted.rowcount:
                for endpoint in (left[0]["entity_id"], right[0]["entity_id"]):
                    self._conn.execute("INSERT INTO entity_evidence(entity_id,source_turn_id,source_hash,timestamp,memory_id,topic,value,negated,event_kind,status,text,source_start,source_end,predicate,object_value,scope,cardinality,recorded_at,valid_from,valid_to,temporal_kind,temporal_precision,time_start,time_end) VALUES(?,?,?,?,?,'relationship',?,0,'relation','current',?,?,?,?,?,?, 'multi',?,?,?,?,?,?,?)",
                        (endpoint, turn, digest, str(row.get("ts") or ""), row.get("memory_id"),
                         rel["relation_type"], rel["text"], rel["start"], rel["end"], "relationship",
                         rel["relation_type"], "relationship", str(row.get("ts") or ""),
                         temporal["valid_from"], temporal["valid_to"], "event", temporal["precision"],
                         temporal["time_start"], temporal["time_end"]))
                    touched_profiles.add(endpoint)
                self._important_changed(left[0]["entity_id"], "relationship", turn)
                self._important_changed(right[0]["entity_id"], "relationship", turn)
        # Create identities before resolving same-utterance attributes.
        for ev in events:
            if ev["kind"] == "introduce":
                existing = self._resolve(ev["name"], ev["qualifier"])
                eid = (existing[0]["entity_id"] if existing and "另一个" not in text
                       else stable_entity_id(source, turn, ev["qualifier"], ev["name"]))
                self._conn.execute("INSERT OR IGNORE INTO entity VALUES(?,?,?,?,?,?)",
                                   (eid, ev["name"], normalize_term(ev["name"]), ev["qualifier"], turn, digest))
                inserted = self._conn.execute("INSERT OR IGNORE INTO entity_evidence(entity_id,source_turn_id,source_hash,timestamp,memory_id,topic,value,negated,event_kind,status,text,source_start,source_end) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                   (eid, turn, digest, str(row.get("ts") or ""), row.get("memory_id"),
                                    "identity", ev["qualifier"], 0, "identity", "current", ev["text"], ev["start"], ev["end"]))
                if inserted.rowcount:
                    touched_profiles.add(eid)
        for ev in events:
            kind = ev["kind"]
            if kind == "alias":
                candidates = self._resolve(ev["name"], ev["qualifier"])
                if len(candidates) == 1:
                    self._conn.execute("INSERT OR REPLACE INTO entity_alias VALUES(?,?,?,?,?)",
                                       (normalize_term(ev["alias"]), ev["alias"], candidates[0]["entity_id"], turn, digest))
                    inserted = self._conn.execute("INSERT OR IGNORE INTO entity_evidence(entity_id,source_turn_id,source_hash,timestamp,memory_id,topic,value,negated,event_kind,status,text,source_start,source_end) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                       (candidates[0]["entity_id"], turn, digest, str(row.get("ts") or ""),
                                        row.get("memory_id"), "identity", ev["alias"], 0, "alias", "current", ev["text"], ev["start"], ev["end"]))
                    if inserted.rowcount:
                        touched_profiles.add(candidates[0]["entity_id"])
            elif kind == "experience":
                candidates = self._resolve(ev["name"], ev.get("qualifier", ""))
                if len(candidates) != 1:
                    continue
                inserted = self._conn.execute("INSERT INTO entity_evidence(entity_id,source_turn_id,source_hash,timestamp,memory_id,topic,value,negated,event_kind,status,text,source_start,source_end) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                   (candidates[0]["entity_id"], turn, digest, str(row.get("ts") or ""),
                                    row.get("memory_id"), "experience", ev["value"], 0, "experience", "current",
                                    ev["text"], ev["start"], ev["end"]))
                if inserted.rowcount:
                    touched_profiles.add(candidates[0]["entity_id"])
            elif kind in ("attribute", "retract"):
                candidates = self._resolve(ev["name"], ev.get("qualifier", ""))
                if len(candidates) != 1:
                    continue
                eid, topic = candidates[0]["entity_id"], ev["topic"]
                if kind == "retract":
                    if not ev.get("ambiguous"):
                        # Scope-specific removal; broad unscoped preference requests
                        # are recorded as pending ambiguity and never mass-retract.
                        self._conn.execute("UPDATE entity_evidence SET status='retracted' WHERE entity_id=? AND topic=? AND scope=? AND status IN ('current','conflict','historical')", (eid, topic, ev.get("scope")))
                    self._conn.execute("INSERT INTO entity_evidence(entity_id,source_turn_id,source_hash,timestamp,memory_id,topic,value,negated,event_kind,status,text,source_start,source_end) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                       (eid, turn, digest, str(row.get("ts") or ""), row.get("memory_id"), topic, "", 0, "retract", "retracted" if not ev.get("ambiguous") else "conflict", ev["text"], ev["start"], ev["end"]))
                    touched_profiles.add(eid)
                    self._important_changed(eid, "retraction", turn)
                    continue
                value = ev["value"]
                scope = ev.get("scope", "preference:general")
                active = self._conn.execute("SELECT evidence_id,value,negated FROM entity_evidence WHERE entity_id=? AND topic=? AND object_value=? AND status IN ('current','conflict')", (eid, topic, value)).fetchall()
                scope_active = self._conn.execute("SELECT evidence_id,value,negated FROM entity_evidence WHERE entity_id=? AND topic=? AND scope=? AND status IN ('current','conflict')", (eid, topic, scope)).fetchall()
                conflict = bool(active and not ev.get("correction") and any(
                    r["value"] == value and int(r["negated"]) != int(ev["negated"]) for r in active))
                new_status = "conflict" if conflict else "current"
                residence_valid_to = None
                if topic == "residence":
                    temporal = parse_temporal(ev.get("text", ""), str(row.get("ts") or ""), fact_type="state")
                    live = self._conn.execute("SELECT evidence_id,valid_from,value FROM entity_evidence WHERE entity_id=? AND topic='residence' AND status='current'", (eid,)).fetchall()
                    if temporal["temporal_kind"] == "future_plan":
                        new_status = "future_plan"
                    elif temporal["valid_from"]:
                        later = [r for r in live if r["valid_from"] and r["valid_from"][:10] > temporal["valid_from"]]
                        if later:
                            new_status = "historical"
                            next_start = min(r["valid_from"][:10] for r in later)
                            from datetime import date, timedelta
                            residence_valid_to = (date.fromisoformat(next_start) - timedelta(days=1)).isoformat()
                        else:
                            same_date = [r for r in live if r["valid_from"] and r["valid_from"][:10] == temporal["valid_from"] and r["value"] != value]
                            if same_date:
                                new_status = "conflict"
                            else:
                                from datetime import date, timedelta
                                until = (date.fromisoformat(temporal["valid_from"]) - timedelta(days=1)).isoformat()
                                self._conn.execute("UPDATE entity_evidence SET status='historical',valid_to=? WHERE entity_id=? AND topic='residence' AND status='current' AND valid_from<?", (until, eid, temporal["valid_from"]))
                    elif live:
                        new_status = "conflict"
                if ev.get("correction"):
                    # The user signals a correction but does not identify which
                    # prior object it replaces. Preserve existing values and mark
                    # the new claim conflicted rather than choosing one.
                    explicit_targeted_change = bool(ev.get("replaces_value") or any(
                        other is not ev and other.get("kind") == "attribute" and other.get("negated") and
                        other.get("scope") == scope for other in events))
                    ambiguous_replacement = not ev["negated"] and not explicit_targeted_change and any(r["value"] != value for r in scope_active)
                    conflict = conflict or ambiguous_replacement
                    if ambiguous_replacement and topic != "residence":
                        new_status = "conflict"
                    if ev.get("replaces_value"):
                        self._conn.execute("UPDATE entity_evidence SET status='historical' WHERE entity_id=? AND topic=? AND object_value=? AND status IN ('current','conflict')", (eid, topic, ev["replaces_value"]))
                    self._conn.execute("UPDATE entity_evidence SET status='historical' WHERE entity_id=? AND topic=? AND object_value=? AND negated<>? AND source_turn_id<>? AND status IN ('current','conflict')", (eid, topic, value, int(ev["negated"]), turn))
                    self._important_changed(eid, "correction", turn)
                elif conflict:
                    self._conn.execute("UPDATE entity_evidence SET status='conflict' WHERE entity_id=? AND topic=? AND status='current'", (eid, topic))
                self._conn.execute("INSERT INTO entity_evidence(entity_id,source_turn_id,source_hash,timestamp,memory_id,topic,value,negated,event_kind,status,text,source_start,source_end) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                   (eid, turn, digest, str(row.get("ts") or ""), row.get("memory_id"), topic, value, int(ev["negated"]), "attribute", new_status, ev["text"], ev["start"], ev["end"]))
                self._conn.execute("UPDATE entity_evidence SET predicate=?,object_value=?,scope=?,cardinality=?,recorded_at=?,valid_from=?,valid_to=? WHERE entity_id=? AND source_turn_id=? AND source_start=? AND source_end=?",
                                   (topic, value, scope, ev.get("cardinality", "multi"), str(row.get("ts") or ""),
                                    temporal.get("valid_from") if topic == "residence" else None,
                                    residence_valid_to, eid, turn, ev["start"], ev["end"]))
                touched_profiles.add(eid)
        # Preserve old projection columns while enriching every newly indexed
        # source with conservative validity dates and an exact scope.
        for ev in events:
            if ev["kind"] not in ("introduce", "alias", "experience", "attribute", "retract"):
                continue
            targets = self._resolve(ev.get("name", ""), ev.get("qualifier", ""))
            if len(targets) != 1:
                continue
            fact_type = "state" if ev.get("topic") == "residence" else "event" if ev["kind"] == "experience" else "fact"
            temporal = parse_temporal(ev.get("text", ""), str(row.get("ts") or ""), fact_type=fact_type)
            scope = ev.get("scope") or ev.get("topic") or ""
            obj = ev.get("object_value", ev.get("value", ""))
            prior = self._conn.execute("SELECT valid_to FROM entity_evidence WHERE entity_id=? AND source_turn_id=? AND source_start=? AND source_end=? LIMIT 1", (targets[0]["entity_id"], turn, ev["start"], ev["end"])).fetchone()
            valid_to = prior[0] if ev.get("topic") == "residence" and prior else temporal["valid_to"]
            self._conn.execute("UPDATE entity_evidence SET predicate=COALESCE(NULLIF(predicate,''),topic),object_value=COALESCE(NULLIF(object_value,''),?),scope=COALESCE(NULLIF(scope,''),?),recorded_at=timestamp,time_start=?,time_end=?,valid_from=?,valid_to=?,temporal_kind=?,temporal_precision=? WHERE entity_id=? AND source_turn_id=? AND source_start=? AND source_end=?",
                (obj, scope, temporal["time_start"], temporal["time_end"], temporal["valid_from"], valid_to, temporal["temporal_kind"], temporal["precision"], targets[0]["entity_id"], turn, ev["start"], ev["end"]))
        for eid in touched_profiles:
            self._profile_changed(eid)

    def rebuild(self, store: Any, cancel_event=None, deadline=None) -> int:
        source = self._verify_path(store)
        watermark = self._max_id(store)
        try:
            self._conn.execute("BEGIN IMMEDIATE")
            for table in ("entity_relation", "entity_alias", "entity_evidence", "entity", "source_row"):
                self._conn.execute(f"DELETE FROM {table}")
            for row in self._rows(store, 0, watermark):
                self._check(cancel_event, deadline)
                self._apply_row(row, source)
            self._check(cancel_event, deadline)
            self._conn.execute("UPDATE person_profile SET status='stale' WHERE status='current'")
            self._conn.execute("UPDATE person_profile_state SET evidence_version=evidence_version+1")
            self._conn.execute("DELETE FROM person_profile_state WHERE entity_id NOT IN (SELECT entity_id FROM entity)")
            self._conn.execute("DELETE FROM person_profile_retrieval WHERE entity_id NOT IN (SELECT entity_id FROM entity)")
            self._conn.execute("UPDATE keyword_index_meta SET source_identity=?,source_watermark=?,watermark=?,needs_rebuild=0 WHERE id=1", (source, watermark, watermark))
            self._conn.commit()
            return watermark
        except BaseException:
            self._conn.rollback()
            self._check(cancel_event, deadline)
            raise

    def sync(self, store: Any, cancel_event=None, deadline=None) -> int:
        source = self._verify_path(store)
        needs_rebuild = self._conn.execute("SELECT needs_rebuild FROM keyword_index_meta WHERE id=1").fetchone()
        if needs_rebuild and int(needs_rebuild[0]):
            return self.rebuild(store, cancel_event, deadline)
        current = self._max_id(store)
        wm = self.watermark
        bound = self._conn.execute("SELECT source_identity FROM keyword_index_meta WHERE id=1").fetchone()[0]
        if bound is None or current < wm:
            return self.rebuild(store, cancel_event=cancel_event, deadline=deadline)
        try:
            self._conn.execute("BEGIN IMMEDIATE")
            for row in self._rows(store, wm, current):
                self._check(cancel_event, deadline)
                self._apply_row(row, source)
            self._check(cancel_event, deadline)
            self._conn.execute("UPDATE keyword_index_meta SET source_watermark=?,watermark=? WHERE id=1", (current, current))
            self._conn.commit()
            return current
        except BaseException:
            self._conn.rollback()
            self._check(cancel_event, deadline)
            raise

    @property
    def watermark(self) -> int:
        return int(self._conn.execute("SELECT watermark FROM keyword_index_meta WHERE id=1").fetchone()[0])

    def _fresh_rows(self, store, ids: list[int], cancel_event, deadline) -> dict[int, dict[str, Any]]:
        self._check(cancel_event, deadline)
        fresh = store.get_user_conversation_rows_by_ids(ids)
        expected = {int(r["turn_id"]): r for r in self._conn.execute(
            f"SELECT turn_id,source_hash FROM source_row WHERE turn_id IN ({','.join('?' for _ in ids)})", ids)}
        return {i: row for i, row in fresh.items() if i in expected and source_hash(row) == expected[i]["source_hash"]}

    def record_retrieval(self, context, turn_id: int, store: Any, cancel_event=None) -> bool:
        """Count disambiguated entities that actually supplied current raw context."""
        if not self.profile_enabled or not isinstance(context, dict):
            return False
        try:
            turn_id = int(turn_id)
        except (TypeError, ValueError):
            return False
        self._check(cancel_event)
        self._verify_path(store)
        user_row = store.get_user_conversation_rows_by_ids([turn_id]).get(turn_id)
        if not user_row or user_row.get("role") != "user":
            return False
        changed = False
        with self._conn:
            entities = context.get("entities")
            if not isinstance(entities, list):
                return False
            for entity in entities[:3]:
                self._check(cancel_event)
                if not isinstance(entity, dict) or entity.get("status") != "resolved":
                    continue
                eid = str(entity.get("entity_id") or "")
                sources = entity.get("sources")
                if not eid or not isinstance(sources, list):
                    continue
                current = self._conn.execute("SELECT 1 FROM entity WHERE entity_id=?", (eid,)).fetchone()
                if current is None:
                    continue
                anchor = self._conn.execute("SELECT anchor_turn_id,anchor_hash FROM entity WHERE entity_id=?", (eid,)).fetchone()
                anchor_turn = int(anchor["anchor_turn_id"])
                anchor_row = self._fresh_rows(store, [anchor_turn], cancel_event, None).get(anchor_turn)
                if not anchor_row or source_hash(anchor_row) != anchor["anchor_hash"]:
                    continue
                valid = False
                for source in sources[:6]:
                    if not isinstance(source, dict) or source.get("status", "current") != "current" or not source.get("text"):
                        continue
                    try:
                        evidence_id = int(source.get("evidence_id"))
                        source_turn = int(source.get("turn_id"))
                    except (TypeError, ValueError):
                        continue
                    ev = self._conn.execute("SELECT source_turn_id,topic,status,text,source_hash,source_start,source_end "
                                            "FROM entity_evidence WHERE evidence_id=? AND entity_id=?",
                                            (evidence_id, eid)).fetchone()
                    if ev is None or ev["status"] != "current" or int(ev["source_turn_id"]) != source_turn:
                        continue
                    if ev["text"] != str(source.get("text") or "") or ev["topic"] != str(source.get("topic") or ""):
                        continue
                    original = self._fresh_rows(store, [source_turn], cancel_event, None).get(source_turn)
                    if not original or source_hash(original) != ev["source_hash"]:
                        continue
                    raw = str(original.get("text") or "")
                    if raw[int(ev["source_start"]):int(ev["source_end"])] != ev["text"]:
                        continue
                    valid = True
                    break
                if not valid:
                    continue
                self._profile_state(eid, create=True)
                inserted = self._conn.execute("INSERT OR IGNORE INTO person_profile_retrieval(entity_id,turn_id) VALUES(?,?)",
                                              (eid, turn_id))
                if inserted.rowcount:
                    self._conn.execute("UPDATE person_profile_state SET retrieval_count=retrieval_count+1 WHERE entity_id=?", (eid,))
                    changed = True
            self._check(cancel_event)
            self._verify_path(store)
        return changed

    def profile_candidates(self, store: Any, every_retrievals: int = 10, max_entities: int = 2,
                           max_sources: int = 12, max_evidence_chars: int = 6000,
                           cancel_event=None, deadline=None) -> list[dict[str, Any]]:
        if not self.profile_enabled:
            return []
        interval = self._bounded_limit(every_retrievals, 10, 1000000)
        max_entities = self._bounded_limit(max_entities, 2, 2)
        max_sources = self._bounded_limit(max_sources, 12, 12)
        max_evidence_chars = self._bounded_limit(max_evidence_chars, 6000, 6000)
        rows = self._conn.execute(
            "SELECT e.entity_id,e.name,e.qualifier,s.retrieval_count,s.generated_count,s.important_pending,s.evidence_version,s.important_reason,s.important_changed_at,s.important_source_turn_ids "
            "FROM entity e JOIN person_profile_state s ON s.entity_id=e.entity_id "
            "WHERE s.retrieval_count-s.generated_count>=? OR s.important_pending=1 "
            "ORDER BY (s.retrieval_count-s.generated_count) DESC,e.entity_id LIMIT ?",
            (interval, max_entities)).fetchall()
        result = []
        for row in rows:
            self._check(cancel_event, deadline)
            changed_ids = self._json_ids(row["important_source_turn_ids"]) if row["important_pending"] else []
            valid_changed_ids = []
            if changed_ids:
                fresh_changes = self._fresh_rows(store, [int(turn) for turn in changed_ids], cancel_event, deadline)
                for changed_turn in changed_ids:
                    turn = int(changed_turn)
                    if turn not in fresh_changes:
                        continue
                    evidence = self._conn.execute("SELECT 1 FROM entity_evidence WHERE entity_id=? AND source_turn_id=? LIMIT 1",
                                                  (row["entity_id"], turn)).fetchone()
                    if evidence:
                        valid_changed_ids.append(turn)
                if not valid_changed_ids:
                    with self._conn:
                        self._conn.execute("UPDATE person_profile_state SET important_pending=0,important_reason='',important_changed_at='',important_source_turn_ids='[]' WHERE entity_id=? AND evidence_version=?",
                                           (row["entity_id"], int(row["evidence_version"])))
            sources, basis, count, generated = self._current_profile_material(
                store, row["entity_id"], max_sources, max_evidence_chars, cancel_event, deadline)
            if not valid_changed_ids and count - generated < interval:
                continue
            if not sources:
                if valid_changed_ids:
                    # The source trigger is valid, but no current evidence remains
                    # from which a derived profile could be rebuilt. Consume this
                    # maintenance edge once; raw recall remains authoritative.
                    with self._conn:
                        self._conn.execute("UPDATE person_profile_state SET important_pending=0,important_reason='',important_changed_at='',important_source_turn_ids='[]' WHERE entity_id=? AND evidence_version=?",
                                           (row["entity_id"], int(row["evidence_version"])))
                continue
            candidate = {"entity_id": row["entity_id"], "name": row["name"], "qualifier": row["qualifier"],
                         "retrieval_count": count, "generated_count": generated, "basis_hash": basis,
                         "basis_source_limit": max_sources, "basis_char_limit": max_evidence_chars,
                         "sources": [{k: source[k] for k in ("evidence_id", "turn_id", "topic", "text", "timestamp", "status")} for source in sources]}
            candidate["important_evidence_change"] = {"pending": bool(valid_changed_ids),
                "evidence_version": int(row["evidence_version"]), "reason": row["important_reason"],
                "changed_at": row["important_changed_at"],
                "source_turn_ids": valid_changed_ids}
            with self._conn:
                profile = self._valid_profile(store, row["entity_id"], cancel_event, deadline)
            if profile:
                candidate["profile"] = profile
            result.append(candidate)
        return result

    def save_profile(self, candidate, evidence_ids, store: Any, max_chars: int = 300,
                     cancel_event=None, deadline=None, observed_evidence_version: int | None = None) -> bool:
        if not self.profile_enabled or not isinstance(candidate, dict):
            return False
        entity_id = str(candidate.get("entity_id") or "")
        try:
            candidate_count = int(candidate.get("retrieval_count"))
            source_limit = int(candidate.get("basis_source_limit", 12))
            char_limit = int(candidate.get("basis_char_limit", 6000))
        except (TypeError, ValueError):
            return False
        max_chars = self._bounded_limit(max_chars, 300, 300)
        selected_ids = [str(value) for value in evidence_ids] if isinstance(evidence_ids, (list, tuple)) else []
        if not entity_id or not selected_ids or len(selected_ids) > 12 or len(set(selected_ids)) != len(selected_ids):
            return False
        self._check(cancel_event, deadline)
        sources, basis, retrieval_count, generated_count = self._current_profile_material(
            store, entity_id, source_limit, char_limit, cancel_event, deadline)
        important = candidate.get("important_evidence_change") or {}
        observed = observed_evidence_version if observed_evidence_version is not None else important.get("evidence_version")
        important_refresh = bool(important.get("pending")) and observed is not None
        if (basis != candidate.get("basis_hash") or retrieval_count < candidate_count or
                (candidate_count <= generated_count and not important_refresh)):
            return False
        available = {source["evidence_id"]: source for source in sources}
        if any(evidence_id not in available for evidence_id in selected_ids):
            return False
        # The stored text is assembled exclusively from exact verified source
        # spans. Never store model-generated paraphrase or truncate a source.
        # Keep ids and turn ids aligned to fragments after max-char filtering.
        persisted_ids = []
        persisted_turns = []
        used = 0
        for evidence_id in selected_ids:
            source = available[evidence_id]
            fragment = source["text"]
            extra = len(fragment) + (1 if persisted_ids else 0)
            if used + extra <= max_chars:
                persisted_ids.append(int(evidence_id))
                persisted_turns.append(int(source["turn_id"]))
                used += extra
        profile_text = "；".join(available[str(eid)]["text"] for eid in persisted_ids)
        if not persisted_ids or not profile_text or len(profile_text) > max_chars:
            return False
        with self._conn:
            state = self._profile_state(entity_id, create=True)
            latest = self._conn.execute("SELECT * FROM person_profile WHERE entity_id=? "
                                        "ORDER BY revision DESC LIMIT 1", (entity_id,)).fetchone()
            revision = int(self._conn.execute("SELECT COALESCE(MAX(revision),0)+1 FROM person_profile WHERE entity_id=?",
                                              (entity_id,)).fetchone()[0])
            now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            if latest and latest["text"] == profile_text:
                self._conn.execute("UPDATE person_profile SET status='stale' WHERE entity_id=? AND status='current'", (entity_id,))
                self._conn.execute("UPDATE person_profile SET generated_at=?,retrieval_count=?,generated_count=?,basis_hash=?,"
                                   "basis_source_limit=?,basis_char_limit=?,source_evidence_ids=?,source_turn_ids=?,status='current' "
                                   "WHERE profile_id=?",
                                   (now, candidate_count, candidate_count, basis, source_limit, char_limit,
                                    json.dumps(persisted_ids), json.dumps(persisted_turns), latest["profile_id"]))
                self._conn.execute("UPDATE person_profile_state SET generated_count=MAX(generated_count,?) WHERE entity_id=?",
                                   (candidate_count, entity_id))
                if important_refresh:
                    consumed = self._conn.execute("UPDATE person_profile_state SET important_pending=0,important_reason='',important_changed_at='',important_source_turn_ids='[]' WHERE entity_id=? AND evidence_version=?",
                                                  (entity_id, int(observed)))
                    if consumed.rowcount != 1:
                        return False
                self._check(cancel_event, deadline)
                return True
            self._conn.execute("UPDATE person_profile SET status='stale' WHERE entity_id=? AND status='current'", (entity_id,))
            self._conn.execute("INSERT INTO person_profile(entity_id,revision,text,generated_at,retrieval_count,generated_count,basis_hash,basis_source_limit,basis_char_limit,source_evidence_ids,source_turn_ids,status) "
                               "VALUES(?,?,?,?,?,?,?,?,?,?,?,'current')",
                               (entity_id, revision, profile_text, now, candidate_count, candidate_count, basis,
                                source_limit, char_limit, json.dumps(persisted_ids), json.dumps(persisted_turns)))
            self._conn.execute("UPDATE person_profile_state SET generated_count=MAX(generated_count,?) WHERE entity_id=?",
                               (candidate_count, entity_id))
            if important_refresh:
                consumed = self._conn.execute("UPDATE person_profile_state SET important_pending=0,important_reason='',important_changed_at='',important_source_turn_ids='[]' WHERE entity_id=? AND evidence_version=?",
                                              (entity_id, int(observed)))
                if consumed.rowcount != 1:
                    return False
            self._check(cancel_event, deadline)
        return True

    def recall(self, text: str, store: Any, exclude_turn_id: int | None = None,
               history=None, max_entities: int = 3, max_sources: int = 6,
               cancel_event=None, deadline=None, as_of: str | None = None):
        self._last_recall_diagnostics = {"included_sources": 0, "omitted_sources": 0, "context_chars": 0}
        source = self._verify_path(store)
        meta = self._conn.execute("SELECT source_identity,source_watermark FROM keyword_index_meta WHERE id=1").fetchone()
        if meta["source_identity"] != source:
            raise ValueError("keyword index source mismatch")
        # Generate bounded name-sized candidates from the input and use indexed
        # exact lookups. A query never materializes every entity or alias.
        text = str(text or "")[:2000]
        if as_of is None:
            date_match = re.search(r"(?P<y>19\d{2}|20\d{2})年(?P<m>\d{1,2})月(?P<d>\d{1,2})?日?", text)
            if date_match:
                try:
                    from datetime import date
                    as_of = date(int(date_match["y"]), int(date_match["m"]), int(date_match["d"] or 1)).isoformat()
                except ValueError:
                    as_of = None
        history_requested = history is True or as_of is not None or bool(re.search(r"以前|之前|曾经|过去|历史上", text))
        experience_intent = bool(re.search(r"参加|经历|展会|活动|旅行|旅游|上周|昨天|去年", text))
        residence_intent = bool(re.search(r"住|搬家|居住|地址", text))
        candidate_terms = []
        candidate_seen = set()
        cjk_runs = re.findall(r"[\u4e00-\u9fff]+", text)
        for run in cjk_runs:
            for i in range(len(run)):
                for width in (2, 3):
                    if i + width > len(run):
                        continue
                    term = normalize_term(run[i:i + width])
                    if term not in candidate_seen:
                        candidate_seen.add(term)
                        candidate_terms.append(term)
        for match in re.finditer(r"[A-Za-z][A-Za-z0-9_-]{1,30}", text):
            term = normalize_term(match.group(0))
            if term not in candidate_seen:
                candidate_seen.add(term)
                candidate_terms.append(term)
        candidates = candidate_terms[:128]
        if not candidates:
            return None
        found_entities, found_aliases = [], []
        for offset in range(0, len(candidates), 80):
            batch = candidates[offset:offset + 80]
            marks = ",".join("?" for _ in batch)
            found_entities.extend(self._conn.execute(f"SELECT * FROM entity WHERE name_norm IN ({marks}) LIMIT 100", batch).fetchall())
            found_aliases.extend(self._conn.execute(f"SELECT alias,entity_id FROM entity_alias WHERE alias_norm IN ({marks}) LIMIT 100", batch).fetchall())
        from entity_recall import mentions
        matched_terms = set(mentions(text, [r["name"] for r in found_entities] + [r["alias"] for r in found_aliases]))
        if not matched_terms:
            return None
        ids_by_term: dict[str, set[str]] = {}
        terms = [(r["name"], r["entity_id"], r["qualifier"]) for r in found_entities]
        aliases = [(r["alias"], r["entity_id"]) for r in found_aliases]
        for name, eid, _q in terms:
            if name in matched_terms:
                ids_by_term.setdefault(name, set()).add(eid)
        for alias, eid in aliases:
            if alias in matched_terms:
                ids_by_term.setdefault(alias, set()).add(eid)
        # A qualifier narrows an exact name/alias candidate set. Otherwise an
        # alias shared by different identities remains ambiguous.
        for term, eids in list(ids_by_term.items()):
            rows = self._conn.execute("SELECT entity_id,name,qualifier FROM entity WHERE entity_id IN (%s)" %
                                      ",".join("?" for _ in eids), list(eids)).fetchall()
            scoped = {r["entity_id"] for r in rows if r["qualifier"] and r["qualifier"] + r["name"] in text}
            if scoped:
                ids_by_term[term] = scoped
        resolved_ids = list(dict.fromkeys(e for eids in ids_by_term.values() for e in eids))
        out_entities = []
        remaining = max(0, int(max_sources))
        included_sources = omitted_sources = 0
        limit_entities = max(1, int(max_entities))
        for eid in resolved_ids[:limit_entities]:
            self._check(cancel_event, deadline)
            entity = self._conn.execute("SELECT * FROM entity WHERE entity_id=?", (eid,)).fetchone()
            if entity is None:
                continue
            # Verify the identity anchor before trusting the name/qualifier.
            fresh = self._fresh_rows(store, [int(entity["anchor_turn_id"])], cancel_event, deadline)
            if int(entity["anchor_turn_id"]) not in fresh or source_hash(fresh[int(entity["anchor_turn_id"])]) != entity["anchor_hash"]:
                continue
            alias_rows = self._conn.execute("SELECT alias,source_turn_id,source_hash FROM entity_alias WHERE entity_id=? ORDER BY source_turn_id DESC LIMIT 24", (eid,)).fetchall()
            valid_aliases = []
            for alias in alias_rows:
                fr = self._fresh_rows(store, [int(alias["source_turn_id"])], cancel_event, deadline)
                if int(alias["source_turn_id"]) in fr and source_hash(fr[int(alias["source_turn_id"])]) == alias["source_hash"]:
                    valid_aliases.append(alias["alias"])
            alias_term_hit = [a for a in valid_aliases if a in matched_terms]
            name_hit = entity["name"] in matched_terms
            scoped_query = bool(entity["qualifier"] and entity["qualifier"] + entity["name"] in text)
            topic_order = ("CASE topic WHEN 'experience' THEN 0 WHEN 'relationship' THEN 1 WHEN 'preference' THEN 2 WHEN 'identity' THEN 3 ELSE 4 END"
                           if experience_intent else
                           "CASE topic WHEN 'residence' THEN 0 WHEN 'preference' THEN 1 WHEN 'experience' THEN 2 WHEN 'identity' THEN 3 ELSE 4 END"
                           if residence_intent else
                           "CASE topic WHEN 'preference' THEN 0 WHEN 'experience' THEN 1 WHEN 'identity' THEN 2 ELSE 3 END")
            candidate_rows = self._conn.execute("SELECT *,source_turn_id AS turn_id FROM entity_evidence WHERE entity_id=? AND status IN ('current','conflict','retracted' %s) ORDER BY %s %s,source_turn_id DESC,evidence_id DESC LIMIT 24" % (",'historical'" if history_requested else "", "CASE WHEN status='historical' THEN 0 ELSE 1 END," if history_requested else "", topic_order), (eid,)).fetchall()
            usable = [r for r in candidate_rows if (exclude_turn_id is None or int(r["turn_id"]) != int(exclude_turn_id)) and r["status"] in (("current", "conflict", "historical") if history_requested else ("current", "conflict"))]
            valid_ids = self._fresh_rows(store, [int(r["turn_id"]) for r in usable], cancel_event, deadline) if usable else {}
            evidence = []
            for r in usable:
                original = valid_ids.get(int(r["turn_id"]))
                if not original or source_hash(original) != r["source_hash"]:
                    continue
                raw = str(original.get("text") or "")
                start, end = int(r["source_start"]), int(r["source_end"])
                if start < 0 or end < start or end > len(raw) or raw[start:end] != str(r["text"] or ""):
                    continue
                if as_of:
                    when = str(as_of)[:10]
                    if r["valid_from"] and r["valid_from"][:10] > when:
                        continue
                    if r["valid_to"] and r["valid_to"][:10] < when:
                        continue
                    if r["valid_from"] is None and r["timestamp"][:10] > when:
                        continue
                if r["temporal_kind"] == "future_plan":
                    continue
                evidence.append(r)
            # Current input events are excluded as evidence, but their corrections/retractions
            # were already applied during sync, so old facts cannot remain current.
            if not name_hit and not alias_term_hit and not scoped_query:
                continue
            triggering_terms = [term for term, term_ids in ids_by_term.items() if eid in term_ids]
            ambiguous_ids = set().union(*(ids_by_term[t] for t in triggering_terms if len(ids_by_term[t]) > 1)) if any(len(ids_by_term[t]) > 1 for t in triggering_terms) else set()
            ambiguous = len(ambiguous_ids) > 1
            entry = {"entity_id": eid, "name": entity["name"], "qualifier": entity["qualifier"],
                     "matched_terms": ([entity["name"]] if name_hit else []) + alias_term_hit,
                     "status": "ambiguous" if ambiguous else "resolved", "sources": [],
                     "retracted_topics": [], "retracted_scopes": [], "retracted_objects": [],
                     "conflict_topics": [], "conflict_scopes": [], "conflict_objects": [], "candidates": []}
            entry["relationships"] = []
            if ambiguous:
                marks = ",".join("?" for _ in ambiguous_ids)
                candidates = self._conn.execute(f"SELECT entity_id,name,qualifier FROM entity WHERE entity_id IN ({marks}) LIMIT 21", list(ambiguous_ids)).fetchall()
                entry["candidates"] = [{"id": r["entity_id"], "name": r["name"], "qualifier": r["qualifier"]} for r in candidates]
                entry["sources"] = []
            else:
                rel_status = "status IN ('current','historical')" if history_requested else "status='current'"
                rel_rows = self._conn.execute("SELECT * FROM entity_relation WHERE %s AND (left_entity_id=? OR right_entity_id=?) ORDER BY source_turn_id DESC,relation_id DESC LIMIT 12" % rel_status, (eid, eid)).fetchall()
                rel_fresh = self._fresh_rows(store, [int(x["source_turn_id"]) for x in rel_rows], cancel_event, deadline) if rel_rows else {}
                endpoint_ids = list(dict.fromkeys(
                    endpoint for rel in rel_rows
                    for endpoint in (rel["left_entity_id"], rel["right_entity_id"])))[:24]
                endpoint_anchors = {}
                if endpoint_ids:
                    marks = ",".join("?" for _ in endpoint_ids)
                    endpoint_anchors = {row["entity_id"]: row for row in self._conn.execute(
                        f"SELECT entity_id,anchor_turn_id,anchor_hash FROM entity WHERE entity_id IN ({marks})",
                        endpoint_ids).fetchall()}
                anchor_turns = list(dict.fromkeys(int(row["anchor_turn_id"])
                    for row in endpoint_anchors.values()))[:24]
                fresh_anchors = self._fresh_rows(store, anchor_turns, cancel_event, deadline) if anchor_turns else {}
                valid_endpoints = {endpoint_id for endpoint_id, anchor in endpoint_anchors.items()
                    if int(anchor["anchor_turn_id"]) in fresh_anchors and
                    source_hash(fresh_anchors[int(anchor["anchor_turn_id"])]) == anchor["anchor_hash"]}
                for rel in rel_rows:
                    if rel["left_entity_id"] not in valid_endpoints or rel["right_entity_id"] not in valid_endpoints:
                        continue
                    original = rel_fresh.get(int(rel["source_turn_id"]))
                    if not original or source_hash(original) != rel["source_hash"]:
                        continue
                    raw = str(original.get("text") or "")
                    if raw[int(rel["source_start"]):int(rel["source_end"])] != rel["text"]:
                        continue
                    other_id = rel["right_entity_id"] if rel["left_entity_id"] == eid else rel["left_entity_id"]
                    other = self._conn.execute("SELECT entity_id,name,qualifier FROM entity WHERE entity_id=?", (other_id,)).fetchone()
                    if other is None:
                        continue
                    if rel["status"] == "historical":
                        closures = self._conn.execute(
                            "SELECT source_turn_id,source_hash,text,source_start,source_end,valid_to FROM entity_evidence "
                            "WHERE entity_id=? AND topic='relationship' AND event_kind='relation_retract' "
                            "AND value=? AND object_value=? AND source_turn_id>? ORDER BY source_turn_id DESC LIMIT 8",
                            (eid, rel["relation_type"], other_id, int(rel["source_turn_id"]))).fetchall()
                        if not closures:
                            continue
                        closure_rows = self._fresh_rows(store, [int(row["source_turn_id"]) for row in closures], cancel_event, deadline)
                        closure_valid = False
                        for closure in closures:
                            closure_turn = int(closure["source_turn_id"])
                            closure_original = closure_rows.get(closure_turn)
                            if not closure_original or source_hash(closure_original) != closure["source_hash"]:
                                continue
                            closure_raw = str(closure_original.get("text") or "")
                            cstart, cend = int(closure["source_start"]), int(closure["source_end"])
                            if 0 <= cstart <= cend <= len(closure_raw) and closure_raw[cstart:cend] == closure["text"]:
                                closure_valid = True
                                break
                        if not closure_valid:
                            continue
                    if as_of:
                        when = str(as_of)[:10]
                        if rel["valid_from"] and rel["valid_from"][:10] > when:
                            continue
                        if rel["valid_to"] and rel["valid_to"][:10] < when:
                            continue
                    relation_evidence = self._conn.execute(
                        "SELECT evidence_id FROM entity_evidence WHERE entity_id=? AND source_turn_id=? "
                        "AND source_hash=? AND source_start=? AND source_end=? AND topic='relationship' "
                        "AND event_kind='relation' ORDER BY evidence_id LIMIT 1",
                        (eid, int(rel["source_turn_id"]), rel["source_hash"],
                         int(rel["source_start"]), int(rel["source_end"]))).fetchone()
                    if relation_evidence is None:
                        continue
                    entry["relationships"].append({"relation_id": str(rel["relation_id"]),
                        "evidence_id": str(relation_evidence["evidence_id"]),
                        "relation_type": rel["relation_type"], "from_entity_id": eid,
                        "to_entity_id": other_id, "to_name": other["name"], "to_qualifier": other["qualifier"],
                        "source_type": "person_relation", "topic": "relationship",
                        "turn_id": int(rel["source_turn_id"]), "source_turn_id": int(rel["source_turn_id"]),
                        "source_hash": rel["source_hash"], "text": rel["text"], "status": rel["status"],
                        "recorded_at": rel["timestamp"],
                        "source_start": int(rel["source_start"]), "source_end": int(rel["source_end"]),
                        "valid_from": rel["valid_from"], "valid_to": rel["valid_to"],
                        "temporal_kind": rel["temporal_kind"], "precision": rel["temporal_precision"]})
                retracted_scopes = self._conn.execute("SELECT DISTINCT r.topic,r.scope FROM entity_evidence r WHERE r.entity_id=? AND r.event_kind='retract' AND r.status='retracted' AND r.scope<>'' AND NOT EXISTS (SELECT 1 FROM entity_evidence n WHERE n.entity_id=r.entity_id AND n.scope=r.scope AND n.status IN ('current','conflict') AND n.source_turn_id>r.source_turn_id) ORDER BY r.topic,r.scope", (eid,)).fetchall()
                entry["retracted_scopes"] = [r["scope"] for r in retracted_scopes]
                retracted_objects = self._conn.execute("SELECT DISTINCT topic,scope,object_value FROM entity_evidence WHERE entity_id=? AND status='retracted' AND object_value<>'' ORDER BY topic,scope,object_value LIMIT 24", (eid,)).fetchall()
                entry["retracted_objects"] = [{"topic": r["topic"], "scope": r["scope"], "object_value": r["object_value"]} for r in retracted_objects]
                topics = sorted({r["topic"] for r in retracted_scopes})
                entry["retracted_topics"] = [topic for topic in topics if not self._conn.execute(
                    "SELECT 1 FROM entity_evidence WHERE entity_id=? AND topic=? AND status IN ('current','conflict') LIMIT 1", (eid, topic)).fetchone()]
                conflict_topics = {r["topic"] for r in evidence if r["status"] == "conflict"}
                entry["conflict_topics"] = sorted(conflict_topics)
                entry["conflict_scopes"] = sorted({r["scope"] for r in evidence if r["status"] == "conflict" and r["scope"]})
                entry["conflict_objects"] = [{"topic": r["topic"], "scope": r["scope"], "object_value": r["value"]}
                    for r in evidence if r["status"] == "conflict"][:24]
                before_count = len(entry["sources"])
                for r in evidence:
                    if remaining <= 0 or len(entry["sources"]) >= 3:
                        break
                    entry["sources"].append({"evidence_id": str(r["evidence_id"]), "turn_id": int(r["turn_id"]), "memory_id": r["memory_id"],
                        "topic": r["topic"], "text": r["text"],
                        "timestamp": r["timestamp"], "status": r["status"]})
                    envelope = evidence_envelope(r, eid)
                    envelope["source_type"] = "person"
                    envelope["rank"] = len(entry.get("evidence", [])) + 1
                    entry.setdefault("evidence", []).append(envelope)
                    remaining -= 1
                included_here = len(entry["sources"]) - before_count
                included_sources += included_here
                omitted_sources += max(0, len(evidence) - included_here)
            if self.profile_enabled and not ambiguous:
                state = self._profile_state(eid)
                state_values = {"retrieval_count": 0, "generated_count": 0} if state is None else state
                with self._conn:
                    profile = self._valid_profile(store, eid, cancel_event, deadline)
                stale = self._conn.execute("SELECT 1 FROM person_profile WHERE entity_id=? AND status='stale' LIMIT 1", (eid,)).fetchone()
                entry["profile_state"] = {"retrieval_count": int(state_values["retrieval_count"]),
                    "generated_count": int(state_values["generated_count"]),
                    "every_retrievals": self.profile_every_retrievals,
                    "profile_status": "current" if profile else "stale" if stale else "pending"}
                state_full = self._profile_state(eid)
                entry["profile_state"]["important_evidence_change"] = {
                    "pending": bool(state_full["important_pending"]) if state_full else False,
                    "evidence_version": int(state_full["evidence_version"]) if state_full else 0,
                    "reason": state_full["important_reason"] if state_full else "",
                    "changed_at": state_full["important_changed_at"] if state_full else "",
                    "source_turn_ids": self._json_ids(state_full["important_source_turn_ids"]) if state_full else []}
                if profile is not None:
                    entry["profile"] = profile
            elif not self.profile_enabled:
                entry["profile_state"] = {"retrieval_count": 0, "generated_count": 0,
                    "every_retrievals": self.profile_every_retrievals, "profile_status": "disabled"}
            else:
                entry["profile_state"] = {"retrieval_count": 0, "generated_count": 0,
                    "every_retrievals": self.profile_every_retrievals, "profile_status": "pending"}
            out_entities.append(entry)
        if not out_entities:
            self._last_recall_diagnostics = {"included_sources": 0, "omitted_sources": 0, "context_chars": 0}
            return None
        result = {"version": 1, "entities": out_entities}
        self._last_recall_diagnostics = {"included_sources": included_sources,
            "omitted_sources": omitted_sources,
            "context_chars": len(json.dumps(result, ensure_ascii=False, separators=(",", ":")))}
        return result
