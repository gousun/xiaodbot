"""Explicit, isolated SQLite shadow index for verbatim user fact evidence.

This module is intentionally opt-in. It has no default path and never opens or
alters the MemoryStore database; callers must construct it with a separate
SQLite filename or ``:memory:`` and explicitly run ``rebuild``/``sync``.
"""
from __future__ import annotations

import os
import sqlite3
import time
import threading
from typing import Any, Iterable, Mapping
from urllib.parse import quote

SCHEMA_VERSION = 2


class FactEvidenceIndex:
    def __init__(self, path: str, *, page_size: int = 500) -> None:
        if not isinstance(path, str) or not path.strip():
            raise ValueError("an explicit shadow index path is required")
        self.path = path
        self._path_identity = None if path == ":memory:" else os.path.realpath(os.path.abspath(path))
        self.page_size = max(1, min(int(page_size), 5000))
        if self._path_identity is not None and os.path.exists(self._path_identity):
            # Inspect an existing file read-only before opening it writable. In
            # particular, passing memory.db by mistake must not create any DDL.
            uri = "file:" + quote(self._path_identity, safe="/:") + "?mode=ro"
            probe = sqlite3.connect(uri, uri=True)
            try:
                tables = {row[0] for row in probe.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
                )}
            finally:
                probe.close()
            allowed = {"fact_index_meta", "fact_evidence"}
            if not tables.issubset(allowed):
                raise ValueError("existing database is not a dedicated fact evidence index")
        self._conn = sqlite3.connect(path)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        with self._conn:
            self._conn.execute("""CREATE TABLE IF NOT EXISTS fact_index_meta (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                schema_version INTEGER NOT NULL,
                source_identity TEXT,
                watermark INTEGER NOT NULL DEFAULT 0
            )""")
            self._conn.execute("""CREATE TABLE IF NOT EXISTS fact_evidence (
                turn_id INTEGER NOT NULL,
                topic TEXT NOT NULL,
                ts TEXT NOT NULL,
                text TEXT NOT NULL,
                source_memory_id INTEGER,
                source_outcome TEXT,
                PRIMARY KEY (turn_id, topic)
            )""")
            self._conn.execute("CREATE INDEX IF NOT EXISTS idx_fact_evidence_topic_turn "
                               "ON fact_evidence(topic, turn_id)")
            row = self._conn.execute("SELECT schema_version FROM fact_index_meta WHERE id = 1").fetchone()
            if row is None:
                self._conn.execute(
                    "INSERT INTO fact_index_meta(id, schema_version, source_identity, watermark) "
                    "VALUES (1, ?, NULL, 0)", (SCHEMA_VERSION,)
                )
            elif int(row["schema_version"]) == 1:
                # Classification now indexes negative preference events under
                # every affected multi-value topic. Discard the old projection
                # and let sync rebuild from the source snapshot. Keep the source
                # binding so a different store cannot claim this sidecar during migration.
                self._conn.execute("DELETE FROM fact_evidence")
                self._conn.execute(
                    "UPDATE fact_index_meta SET schema_version = ?, watermark = 0 WHERE id = 1",
                    (SCHEMA_VERSION,),
                )
            elif int(row["schema_version"]) != SCHEMA_VERSION:
                raise ValueError(f"unsupported fact evidence schema version: {row['schema_version']}")

    def close(self) -> None:
        self._conn.close()

    def _source_identity(self, store: Any) -> str:
        identity = getattr(store, "conversation_source_identity", None)
        if not callable(identity):
            raise TypeError("store must expose conversation_source_identity()")
        source = str(identity())
        if not source.startswith("memory:"):
            source = os.path.realpath(os.path.abspath(source))
        if self._path_identity is not None and source == self._path_identity:
            raise ValueError("shadow index path must differ from the conversation source database")
        meta = self._conn.execute(
            "SELECT source_identity FROM fact_index_meta WHERE id = 1"
        ).fetchone()
        bound = meta["source_identity"]
        if bound is not None and bound != source:
            raise ValueError("fact evidence index is bound to a different conversation source")
        return source

    @staticmethod
    def _topics(row: Mapping[str, Any]) -> list[str]:
        # Store classification only; fact values always remain source verbatim.
        # Reuse recall's predicate/retraction rules so indexed candidates match
        # the reducer's scope, including otherwise unclassified preference denials.
        from fact_recall import indexable_fact_topics
        return indexable_fact_topics(str(row.get("text") or ""))

    def _insert_row(self, row: Mapping[str, Any]) -> None:
        if row.get("role") != "user":
            return
        turn_id = int(row["id"])
        for topic in self._topics(row):
            self._conn.execute(
                "INSERT OR REPLACE INTO fact_evidence "
                "(turn_id, topic, ts, text, source_memory_id, source_outcome) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (turn_id, topic, str(row.get("ts") or ""), str(row.get("text") or ""),
                 row.get("memory_id"), row.get("outcome")),
            )

    @staticmethod
    def _max_id(store: Any) -> int:
        reader = getattr(store, "conversation_max_turn_id", None)
        if not callable(reader):
            raise TypeError("store must expose conversation_max_turn_id()")
        return int(reader())

    def _iter_source(self, store: Any, *, through_id: int, after_id: int = 0):
        reader = getattr(store, "iter_user_conversation_rows", None)
        if not callable(reader):
            raise TypeError("store must expose iter_user_conversation_rows()")
        return reader(after_id=after_id, through_id=through_id, page_size=self.page_size)

    @staticmethod
    def _check(cancel_event=None, deadline=None) -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise InterruptedError("fact index operation cancelled")
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError("fact index operation deadline exceeded")

    def _install_interrupt(self, cancel_event, deadline) -> None:
        def interrupted():
            return int((cancel_event is not None and cancel_event.is_set())
                       or (deadline is not None and time.monotonic() >= deadline))
        self._conn.set_progress_handler(interrupted, 1000)

    def rebuild(self, store: Any, *, cancel_event=None, deadline=None) -> int:
        """Atomically replace the index from a source ID snapshot; returns watermark."""
        source = self._source_identity(store)
        watermark = self._max_id(store)
        self._install_interrupt(cancel_event, deadline)
        try:
            self._conn.execute("BEGIN IMMEDIATE")
            self._conn.execute("DELETE FROM fact_evidence")
            for row in self._iter_source(store, through_id=watermark):
                self._check(cancel_event, deadline)
                self._insert_row(row)
            self._check(cancel_event, deadline)
            self._conn.execute(
                "UPDATE fact_index_meta SET source_identity = ?, watermark = ? WHERE id = 1",
                (source, watermark),
            )
            self._conn.commit()
        except BaseException:
            self._conn.rollback()
            self._check(cancel_event, deadline)
            raise
        finally:
            self._conn.set_progress_handler(None, 0)
        return watermark

    def sync(self, store: Any, *, cancel_event=None, deadline=None) -> int:
        """Index user turns above the watermark, idempotently and transactionally."""
        source = self._source_identity(store)
        current = self._max_id(store)
        meta = self._conn.execute(
            "SELECT watermark FROM fact_index_meta WHERE id = 1"
        ).fetchone()
        watermark = int(meta["watermark"])
        if self._conn.execute("SELECT source_identity FROM fact_index_meta WHERE id = 1").fetchone()[0] is None:
            return self.rebuild(store, cancel_event=cancel_event, deadline=deadline)
        if current < watermark:
            # Source was rolled back/truncated; old IDs can now mean different turns.
            return self.rebuild(store, cancel_event=cancel_event, deadline=deadline)
        self._install_interrupt(cancel_event, deadline)
        try:
            self._conn.execute("BEGIN IMMEDIATE")
            for row in self._iter_source(store, after_id=watermark, through_id=current):
                self._check(cancel_event, deadline)
                self._insert_row(row)
            self._check(cancel_event, deadline)
            self._conn.execute(
                "UPDATE fact_index_meta SET source_identity = ?, watermark = ? WHERE id = 1",
                (source, current),
            )
            self._conn.commit()
        except BaseException:
            self._conn.rollback()
            self._check(cancel_event, deadline)
            raise
        finally:
            self._conn.set_progress_handler(None, 0)
        return current

    @property
    def watermark(self) -> int:
        return int(self._conn.execute(
            "SELECT watermark FROM fact_index_meta WHERE id = 1"
        ).fetchone()[0])

    def iter_topic_rows(self, store: Any, topics: Iterable[str], *,
                        exclude_turn_id: int | None = None, cancel_event=None,
                        deadline=None):
        """Read topic-matched rows in bounded SQL pages and validate source verbatim.

        Validation catches edits/deletions/role changes made after indexing, so a
        stale shadow copy can never affirm text that the source no longer holds.
        """
        source = self._source_identity(store)
        meta = self._conn.execute(
            "SELECT source_identity FROM fact_index_meta WHERE id = 1"
        ).fetchone()
        if meta[0] != source:
            raise ValueError("fact evidence index is not bound to this conversation source")
        wanted = list(dict.fromkeys(str(topic) for topic in topics if topic))
        if not wanted:
            return
        self._install_interrupt(cancel_event, deadline)
        marks = ",".join("?" for _ in wanted)
        excluded = None
        try:
            excluded = int(exclude_turn_id) if exclude_turn_id is not None else None
        except (TypeError, ValueError):
            pass
        last_id = 0
        try:
          while True:
            self._check(cancel_event, deadline)
            sql = (f"SELECT DISTINCT turn_id FROM fact_evidence WHERE topic IN ({marks}) "
                   "AND turn_id > ?")
            params: list[Any] = [*wanted, last_id]
            if excluded is not None:
                sql += " AND turn_id != ?"
                params.append(excluded)
            sql += " ORDER BY turn_id ASC LIMIT ?"
            params.append(self.page_size)
            ids = [int(row[0]) for row in self._conn.execute(sql, params).fetchall()]
            if not ids:
                break
            last_id = ids[-1]
            fresh = store.get_user_conversation_rows_by_ids(ids)
            indexed = self._conn.execute(
                f"SELECT turn_id, ts, text, source_memory_id, source_outcome "
                f"FROM fact_evidence WHERE turn_id IN ({','.join('?' for _ in ids)}) "
                f"AND topic IN ({marks})", [*ids, *wanted]
            ).fetchall()
            expected: dict[int, sqlite3.Row] = {}
            for row in indexed:
                expected.setdefault(int(row["turn_id"]), row)
            for turn_id, row in fresh.items():
                self._check(cancel_event, deadline)
                old = expected.get(turn_id)
                if (old is not None and row.get("role") == "user"
                        and str(row.get("text") or "") == str(old["text"] or "")
                        and str(row.get("ts") or "") == str(old["ts"] or "")
                        and row.get("memory_id") == old["source_memory_id"]
                        and row.get("outcome") == old["source_outcome"]):
                    yield row
        finally:
            self._conn.set_progress_handler(None, 0)

    def topic_rows(self, store: Any, topics: Iterable[str], *,
                   exclude_turn_id: int | None = None, cancel_event=None,
                   deadline=None) -> list[dict[str, Any]]:
        """Materialized convenience API; recall uses the paged iterator."""
        return list(self.iter_topic_rows(store, topics, exclude_turn_id=exclude_turn_id,
                                         cancel_event=cancel_event, deadline=deadline))
