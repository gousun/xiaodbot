"""Additive agent schema for the shared memory SQLite database.

This module extends an existing ``memory.db`` (created by :mod:`memory_store`)
with four new tables and three triggers, without touching any legacy row:

* ``agent_revision``   — single-row monotonic global revision counter;
* ``memory_proposal``  — local-maintenance proposals with CAS base revision;
* ``memory_provenance``— verbatim user-turn evidence backing each proposal;
* ``memory_person_link``— explicit person attribution for memory rows.

Triggers on ``memory`` bump ``agent_revision`` on every INSERT / UPDATE /
DELETE so *any* writer (UI, agent, maintenance) invalidates downstream caches.

Design constraints (TASK.md §3):

* Migration is **idempotent** and **transactional**.
* Constructor / import of consumer modules must **never** migrate silently;
  :func:`migrate` must be called explicitly.
* No destructive rewrite — only ``CREATE ... IF NOT EXISTS`` and
  ``CREATE TRIGGER ... IF NOT EXISTS``.  All legacy tables and rows remain
  byte-identical.
* Stdlib only (sqlite3 / json / datetime / threading / uuid).
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import uuid
from datetime import datetime
from typing import Any

__all__ = [
    "SCHEMA_VERSION",
    "migrate",
    "current_revision",
    "bump_revision",
    "insert_proposal",
    "decide_proposal",
    "insert_provenance",
    "link_person",
    "proposal_row",
    "schema_tables",
]

SCHEMA_VERSION = 1

_LOCK = threading.Lock()

# ---------------------------------------------------------------------------
# DDL — split into individual statements so each runs inside one real
# transaction.  ``executescript`` implicitly commits and is NOT used here.
# Trigger bodies contain internal semicolons; they are kept as single strings.
# ---------------------------------------------------------------------------

_DDL_STATEMENTS: tuple[str, ...] = (
    """CREATE TABLE IF NOT EXISTS agent_revision (
      id INTEGER PRIMARY KEY CHECK(id = 1),
      revision INTEGER NOT NULL DEFAULT 0,
      updated_at TEXT NOT NULL
    )""",
    "INSERT OR IGNORE INTO agent_revision (id, revision, updated_at) VALUES (1, 0, '')",
    """CREATE TABLE IF NOT EXISTS memory_proposal (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      proposal_uid TEXT NOT NULL UNIQUE,
      action TEXT NOT NULL,
      status TEXT NOT NULL DEFAULT 'pending',
      base_revision INTEGER NOT NULL,
      result_revision INTEGER,
      target_memory_id INTEGER,
      payload_json TEXT NOT NULL,
      source_session TEXT NOT NULL DEFAULT '',
      source_turn_ids TEXT NOT NULL DEFAULT '[]',
      person_id TEXT,
      person_name TEXT,
      reason TEXT NOT NULL DEFAULT '',
      created_at TEXT NOT NULL,
      decided_at TEXT
    )""",
    "CREATE INDEX IF NOT EXISTS idx_proposal_status ON memory_proposal(status)",
    "CREATE INDEX IF NOT EXISTS idx_proposal_uid ON memory_proposal(proposal_uid)",
    """CREATE TABLE IF NOT EXISTS memory_provenance (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      proposal_id INTEGER NOT NULL,
      turn_id INTEGER NOT NULL,
      role TEXT NOT NULL DEFAULT 'user',
      evidence_text TEXT NOT NULL,
      source_start INTEGER,
      source_end INTEGER,
      FOREIGN KEY(proposal_id) REFERENCES memory_proposal(id)
    )""",
    "CREATE INDEX IF NOT EXISTS idx_provenance_proposal ON memory_provenance(proposal_id)",
    """CREATE TABLE IF NOT EXISTS memory_person_link (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      person_id TEXT NOT NULL,
      person_name TEXT NOT NULL DEFAULT '',
      memory_id INTEGER NOT NULL,
      evidence_kind TEXT NOT NULL,
      source_turn_id INTEGER,
      created_at TEXT NOT NULL,
      UNIQUE(person_id, memory_id)
    )""",
    """CREATE TRIGGER IF NOT EXISTS trg_memory_rev_insert
    AFTER INSERT ON memory
    BEGIN
      UPDATE agent_revision SET revision = revision + 1, updated_at = CURRENT_TIMESTAMP WHERE id = 1;
    END""",
    """CREATE TRIGGER IF NOT EXISTS trg_memory_rev_update
    AFTER UPDATE ON memory
    BEGIN
      UPDATE agent_revision SET revision = revision + 1, updated_at = CURRENT_TIMESTAMP WHERE id = 1;
    END""",
    """CREATE TRIGGER IF NOT EXISTS trg_memory_rev_delete
    AFTER DELETE ON memory
    BEGIN
      UPDATE agent_revision SET revision = revision + 1, updated_at = CURRENT_TIMESTAMP WHERE id = 1;
    END""",
)


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# Migration
# ---------------------------------------------------------------------------

def migrate(conn: sqlite3.Connection) -> dict[str, Any]:
    """Apply the additive agent schema to *conn* inside one real transaction.

    Must be called **explicitly**; importing this module or constructing a
    backend never runs the migration.  Safe to call repeatedly (idempotent).

    Each DDL statement runs via ``conn.execute`` inside a ``BEGIN IMMEDIATE``
    transaction — ``executescript`` is deliberately avoided because it
    implicitly commits.  On any failure the transaction is rolled back and
    the exception re-raised; no partial tables remain.

    Returns a dict with ``schema_version``, ``tables_created`` (best-effort
    list of names that did not exist before), and ``revision`` (the value
    after migration).
    """
    before = schema_tables(conn)
    with _LOCK:
        # Detect if the caller already has an open transaction.
        caller_in_transaction = conn.in_transaction
        if caller_in_transaction:
            # Nested: create a savepoint so we can rollback cleanly.
            conn.execute("SAVEPOINT agent_schema_migrate")
        else:
            conn.execute("BEGIN IMMEDIATE")
        try:
            for stmt in _DDL_STATEMENTS:
                conn.execute(stmt)
            conn.execute(
                "INSERT OR IGNORE INTO agent_revision (id, revision, updated_at)"
                " VALUES (1, 0, ?)",
                (_now(),),
            )
            if caller_in_transaction:
                conn.execute("RELEASE SAVEPOINT agent_schema_migrate")
            else:
                conn.commit()
        except BaseException:
            if caller_in_transaction:
                conn.execute("ROLLBACK TO SAVEPOINT agent_schema_migrate")
                conn.execute("RELEASE SAVEPOINT agent_schema_migrate")
            else:
                conn.rollback()
            raise
    after = schema_tables(conn)
    created = sorted(after - before)
    return {
        "schema_version": SCHEMA_VERSION,
        "tables_created": created,
        "revision": current_revision(conn),
    }


def schema_tables(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type IN ('table','trigger')"
    ).fetchall()
    return {row[0] for row in rows}


# ---------------------------------------------------------------------------
# Revision
# ---------------------------------------------------------------------------

def current_revision(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT revision FROM agent_revision WHERE id = 1").fetchone()
    return int(row[0]) if row else 0


def bump_revision(conn: sqlite3.Connection) -> int:
    """Force a revision bump (used by tests and non-memory writers)."""
    with _LOCK:
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                "UPDATE agent_revision SET revision = revision + 1,"
                " updated_at = ? WHERE id = 1",
                (_now(),),
            )
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    return current_revision(conn)


# ---------------------------------------------------------------------------
# Proposals
# ---------------------------------------------------------------------------

def insert_proposal(
    conn: sqlite3.Connection,
    *,
    action: str,
    base_revision: int,
    payload: dict[str, Any],
    source_session: str = "",
    source_turn_ids: list[int] | None = None,
    person_id: str | None = None,
    person_name: str | None = None,
    target_memory_id: int | None = None,
    status: str = "pending",
    reason: str = "",
) -> dict[str, Any]:
    """Insert a proposal row (inside the caller's transaction)."""
    uid = "mp-" + uuid.uuid4().hex[:16]
    turn_ids = [int(t) for t in (source_turn_ids or [])][:32]
    now = _now()
    cur = conn.execute(
        "INSERT INTO memory_proposal (proposal_uid, action, status, base_revision,"
        " result_revision, target_memory_id, payload_json, source_session,"
        " source_turn_ids, person_id, person_name, reason, created_at, decided_at)"
        " VALUES (?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, NULL)",
        (
            uid,
            action,
            status,
            int(base_revision),
            target_memory_id,
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
            str(source_session or "")[:128],
            json.dumps(turn_ids),
            person_id,
            person_name,
            str(reason or "")[:256],
            now,
        ),
    )
    pid = int(cur.lastrowid)
    return {
        "id": pid,
        "proposal_uid": uid,
        "action": action,
        "status": status,
        "base_revision": int(base_revision),
        "target_memory_id": target_memory_id,
        "source_turn_ids": turn_ids,
    }


def insert_provenance(
    conn: sqlite3.Connection,
    *,
    proposal_id: int,
    turn_id: int,
    evidence_text: str,
    role: str = "user",
    source_start: int | None = None,
    source_end: int | None = None,
) -> int:
    cur = conn.execute(
        "INSERT INTO memory_provenance (proposal_id, turn_id, role, evidence_text,"
        " source_start, source_end) VALUES (?, ?, ?, ?, ?, ?)",
        (
            int(proposal_id),
            int(turn_id),
            role,
            evidence_text,
            source_start,
            source_end,
        ),
    )
    return int(cur.lastrowid)


def decide_proposal(
    conn: sqlite3.Connection,
    proposal_id: int,
    *,
    status: str,
    reason: str = "",
    result_revision: int | None = None,
    target_memory_id: int | None = None,
) -> None:
    conn.execute(
        "UPDATE memory_proposal SET status = ?, reason = ?, result_revision = ?,"
        " target_memory_id = COALESCE(?, target_memory_id), decided_at = ?"
        " WHERE id = ?",
        (
            status,
            str(reason or "")[:256],
            result_revision,
            target_memory_id,
            _now(),
            int(proposal_id),
        ),
    )


def proposal_row(conn: sqlite3.Connection, proposal_id: int) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM memory_proposal WHERE id = ?", (int(proposal_id),)
    ).fetchone()
    return dict(row) if row else None


# ---------------------------------------------------------------------------
# Person link
# ---------------------------------------------------------------------------

def link_person(
    conn: sqlite3.Connection,
    *,
    person_id: str,
    memory_id: int,
    person_name: str = "",
    evidence_kind: str = "explicit_person_id",
    source_turn_id: int | None = None,
) -> None:
    """Record explicit person attribution (INSERT OR IGNORE = idempotent)."""
    conn.execute(
        "INSERT OR IGNORE INTO memory_person_link"
        " (person_id, person_name, memory_id, evidence_kind, source_turn_id, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (
            str(person_id)[:64],
            str(person_name or "")[:64],
            int(memory_id),
            str(evidence_kind)[:32],
            source_turn_id,
            _now(),
        ),
    )


# ---------------------------------------------------------------------------
# Helper for tests / hosts
# ---------------------------------------------------------------------------

def open_db(db_path: str) -> sqlite3.Connection:
    """Open a plain sqlite3 connection with WAL (test convenience)."""
    conn = sqlite3.connect(db_path, check_same_thread=False, timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn
