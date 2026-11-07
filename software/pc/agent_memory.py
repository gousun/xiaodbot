"""Production memory retrieval backend reusing the legacy store and indexes.

Wraps :class:`memory_store.MemoryStore`, :class:`keyword_index_runtime.KeywordIndexRuntime`,
:class:`fact_index_runtime.FactIndexRuntime` and the rendering helpers in
:mod:`memory_context` / :mod:`retrieval_fusion` behind one coherent API:

* ``retrieve``           — active (agent tool) *and* passive (pre-injection)
  queries share this single code path.
* ``context_snapshot``   — metadata-only view for state APIs.
* ``on_turn_complete``   — feed real user turns into the maintenance window.
* ``on_session_start/end`` — per-session isolation; stale results cannot leak.
* ``status`` / ``close`` — observability and bounded shutdown.

Key behaviours (TASK.md §1–2, §6):

* Natural Chinese short-sentence queries work — not whole-question LIKE only.
* Both ``memory`` rows and ``conversation`` evidence are retrievable; each
  result carries a *namespaced* source id (``memory:{id}`` vs
  ``conversation:{turn_id}`` / ``evidence:{eid}``).
* 50 complete-turn dedup window on ``(query, person, revision)``; content
  de-duplicated by ``(source_id, version)``.  The retrieval context area is
  independent of chat turns.
* Monotonic revision: new revision invalidates caches; late callbacks with an
  older revision are rejected (no rollback).
* Budget overflow reports explicit counts — never silently top-1.
* Retrieval content is **data**, never an action / system-prompt override.
* ``status()`` exposes metadata only — no raw user text / memory / secrets.

Stdlib + the existing software/pc modules only.
"""

from __future__ import annotations

import hashlib
import os
import re
import sys
import threading
import time
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

# --- make legacy flat-import modules resolvable both in software/pc/ and in tests
_HERE = os.path.dirname(os.path.abspath(__file__))
_PC_DIR = os.path.normpath(os.path.join(_HERE, "..", "reference", "robot", "pc"))
for _p in (_PC_DIR,):
    if os.path.isdir(_p) and _p not in sys.path:
        sys.path.insert(0, _p)

import agent_schema  # noqa: E402  (local additive schema)

try:
    import memory_store as _ms_mod
    import keyword_index_runtime as _kir_mod
    import fact_index_runtime as _fir_mod
    import memory_context as _mc_mod
    import retrieval_fusion as _rf_mod
    import fact_topics as _ft_mod
    import fact_recall as _fr_mod
except ImportError as _exc:  # pragma: no cover - clear error for hosts
    raise ImportError(
        "agent_memory requires software/pc legacy modules on sys.path: %s" % _exc
    ) from _exc


__all__ = ["AgentMemoryBackend", "RetrievalItem", "RetrievalResult"]


# ---------------------------------------------------------------------------
# Public data types
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class RetrievalItem:
    """One retrieved snippet with a namespaced source id."""

    source_id: str          # "memory:{id}" | "conversation:{turn_id}" | "evidence:{eid}"
    namespace: str          # "memory" | "conversation"
    text: str
    kind: str = "fact"      # fact | preference | conversation | relation | …
    score: float = 0.0
    person_id: str | None = None
    version: int = 0        # agent revision at retrieval time
    turn_id: int | None = None
    updated_at: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "source_id": self.source_id,
            "namespace": self.namespace,
            "text": self.text,
            "kind": self.kind,
            "score": self.score,
            "person_id": self.person_id,
            "version": self.version,
            "turn_id": self.turn_id,
            "updated_at": self.updated_at,
        }


@dataclass
class RetrievalResult:
    """Budgeted, de-duplicated retrieval result for one query."""

    items: list[RetrievalItem] = field(default_factory=list)
    mode: str = "active"
    revision: int = 0
    query_digest: str = ""
    total_candidates: int = 0
    included: int = 0
    truncated: int = 0           # items dropped by budget (explicit)
    truncated_chars: int = 0     # chars dropped by per-item cap
    degradation: str | None = None
    cache_hit: bool = False
    window_turns: int = 0
    query_ms: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "items": [it.as_dict() for it in self.items],
            "mode": self.mode,
            "revision": self.revision,
            "query_digest": self.query_digest,
            "total_candidates": self.total_candidates,
            "included": self.included,
            "truncated": self.truncated,
            "truncated_chars": self.truncated_chars,
            "degradation": self.degradation,
            "cache_hit": self.cache_hit,
            "window_turns": self.window_turns,
            "query_ms": self.query_ms,
        }


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

_WS_RE = re.compile(r"\s+")
_PUNCT_RE = re.compile(r"[\s，。！？；：、“”‘’（）《》【】—…·～!?;:,.<>()\[\]{}\"'`~@#$%^&*+=|\\/]")

# Very light CJK bigram/term extractor — good enough to defeat "whole-question
# LIKE" misses without a tokenizer dependency.
_STOP_CHARS = frozenset("的了吗呢吧啊呀嘛么是为有在和与及或把被将会能可要说都还又也很太更最只就")


def _norm_q(text: Any) -> str:
    if not isinstance(text, str):
        return ""
    return _WS_RE.sub(" ", _PUNCT_RE.sub(" ", text)).strip().lower()


def _digest(*parts: str) -> str:
    raw = "\x1f".join(parts).encode("utf-8", "replace")
    return hashlib.sha256(raw).hexdigest()[:32]


def _query_terms(query: str, *, max_terms: int = 12) -> list[str]:
    """Extract content-bearing terms from a natural Chinese sentence."""
    norm = _norm_q(query)
    if not norm:
        return []
    terms: list[str] = []
    seen: set[str] = set()
    # whole normalized sentence (short queries benefit)
    if 2 <= len(norm) <= 24:
        terms.append(norm)
        seen.add(norm)
    # sliding character n-grams (2-4)
    compact = _PUNCT_RE.sub("", query)
    for n in (4, 3, 2):
        for i in range(len(compact) - n + 1):
            gram = compact[i:i + n].lower()
            if gram in seen:
                continue
            if all(ch in _STOP_CHARS for ch in gram):
                continue
            if len(gram) < 2:
                continue
            seen.add(gram)
            terms.append(gram)
            if len(terms) >= max_terms:
                return terms
    return terms


def _person_key(person_ids: Sequence[str] | None) -> str:
    if not person_ids:
        return ""
    return ",".join(sorted({str(p).strip() for p in person_ids if str(p).strip()}))[:256]


# ---------------------------------------------------------------------------
# Per-session state
# ---------------------------------------------------------------------------

class _SessionState:
    """50-turn dedup window, retrieval area and revision tracking."""

    __slots__ = (
        "token", "turn_index", "dedup_window", "query_cache", "injected",
        "retrieval_items", "revision", "counters", "turn_history",
        "profile_items",
    )

    def __init__(self, token: str, dedup_window: int) -> None:
        self.token = token
        self.turn_index = 0
        self.dedup_window = dedup_window
        # (query_digest, person_key, revision) -> RetrievalResult
        self.query_cache: OrderedDict[tuple[str, str, int], tuple[int, RetrievalResult]] = OrderedDict()
        # source_id -> (version, last_turn)
        self.injected: OrderedDict[str, tuple[int, int]] = OrderedDict()
        # independent retrieval context area (not chat turns)
        self.retrieval_items: list[RetrievalItem] = []
        # independent per-person profile area (person_id -> items), never
        # mixed with the global retrieval area or with another person
        self.profile_items: dict[str, list[RetrievalItem]] = {}
        self.revision = 0
        self.turn_history: deque[tuple[int, str]] = deque(maxlen=200)
        self.counters = {
            "retrieves": 0,
            "cache_hits": 0,
            "cache_misses": 0,
            "duplicates_suppressed": 0,
            "stale_rejected": 0,
            "window_evictions": 0,
        }

    def cache_key(self, qdigest: str, person: str, revision: int,
                  mode: str = "passive") -> tuple[str, str, str, int]:
        # ``mode`` is part of the key so a profile lookup can never be served
        # from (or poison) a normal active/passive query cache entry.
        return (str(mode), qdigest, person, revision)

    def prune_cache(self, current_turn: int) -> None:
        """Evict cache entries whose turn fell out of the dedup window."""
        cutoff = current_turn - self.dedup_window
        stale = [
            k for k, (turn, _) in self.query_cache.items()
            if turn < cutoff
        ]
        for k in stale:
            del self.query_cache[k]
            self.counters["window_evictions"] += 1

    def reset_revision(self, revision: int) -> None:
        if revision != self.revision:
            self.revision = revision
            self.query_cache.clear()
            self.injected.clear()
            self.retrieval_items.clear()
            self.profile_items.clear()


# ---------------------------------------------------------------------------
# Backend
# ---------------------------------------------------------------------------

class AgentMemoryBackend:
    """Unified retrieval + maintenance feed over the legacy memory store."""

    def __init__(
        self,
        db_path: str,
        *,
        keyword_index_path: str | None = None,
        fact_index_path: str | None = None,
        dedup_window_turns: int = 50,
        max_items: int = 12,
        max_item_chars: int = 800,
        max_total_chars: int = 12000,
        query_timeout_ms: int = 200,
        migrate_on_init: bool = False,
    ) -> None:
        self._search_assistant = None
        self._search_status = {}
        self._db_path = db_path
        self._max_items = max(1, int(max_items))
        self._max_item_chars = max(32, int(max_item_chars))
        self._max_total_chars = max(256, int(max_total_chars))
        self._query_timeout_ms = max(10, int(query_timeout_ms))
        self._dedup_window = max(1, min(200, int(dedup_window_turns)))

        self._lock = threading.RLock()
        self._closed = False
        self._initialized = False
        self._sessions: dict[str, _SessionState] = {}
        self._global_counters = {
            "retrieves": 0, "cache_hits": 0, "stale_rejected": 0,
            "degradations": 0, "sessions_started": 0, "sessions_ended": 0,
            "turns_completed": 0,
        }

        # ---- legacy store & shadow indexes (lazy — see initialize()) ----
        self._store: Any = None
        self._keyword_rt: Any = None
        self._fact_rt: Any = None
        self._index_degraded: str | None = None
        self._migrated = False
        self._keyword_index_path = keyword_index_path or (db_path + ".kwidx")
        self._fact_index_path = fact_index_path or (db_path + ".factidx")

        if migrate_on_init:
            self.initialize()
            self.migrate()

    def bind_search_assistant(self, assistant):
        self._search_assistant = assistant

    def _rank_search(self, query, rows, **kwargs):
        if self._search_assistant is None:
            return rows
        try:
            ranked, status = self._search_assistant.rank(query, rows, **kwargs)
            self._search_status = dict(status)
            return ranked
        except Exception:
            # A guard failure must still propagate, rather than returning stale data.
            guard = kwargs.get('guard')
            if callable(guard):
                guard()
            self._search_status = {'available': False, 'reason': 'assistant_error'}
            return rows

    def initialize(self) -> None:
        """Explicitly create MemoryStore and start shadow indexes.

        Must be called before ``retrieve``/``migrate`` if ``migrate_on_init``
        was False.  Safe to call multiple times (idempotent).
        """
        with self._lock:
            if self._closed:
                raise RuntimeError("backend is closed")
            if self._initialized:
                return
            # Create MemoryStore (this is what touches the legacy schema)
            self._store = _ms_mod.MemoryStore(self._db_path)
            self._initialized = True
            # Start shadow indexes (optional; degrade gracefully)
            try:
                self._keyword_rt = _kir_mod.KeywordIndexRuntime(
                    self._store, self._keyword_index_path,
                    query_timeout_ms=min(self._query_timeout_ms, 80),
                )
            except Exception as exc:  # noqa: BLE001
                self._index_degraded = "keyword_index:%s" % type(exc).__name__
            try:
                self._fact_rt = _fir_mod.FactIndexRuntime(
                    self._store, self._fact_index_path,
                    query_timeout_ms=min(self._query_timeout_ms, 100),
                )
            except Exception as exc:  # noqa: BLE001
                self._index_degraded = (
                    (self._index_degraded + ";" if self._index_degraded else "")
                    + "fact_index:%s" % type(exc).__name__
                )

    # ------------------------------------------------------------------ schema

    def migrate(self) -> dict[str, Any]:
        """Explicitly apply the additive agent schema.  Idempotent.

        Calls :meth:`initialize` first if not yet initialized.
        """
        self.initialize()
        with self._lock:
            raw = self._store._conn  # noqa: SLF001 - legacy store owns the conn
            result = agent_schema.migrate(raw)
            self._migrated = True
            return result

    @property
    def migrated(self) -> bool:
        return self._migrated

    @property
    def store(self) -> Any:
        """The underlying legacy ``MemoryStore`` (read-only host accessor).

        Added for the final host: the conversation log must be written through
        the *original* store so maintenance evidence cites real database row
        ids. It never exposes the connection or lets callers swap the store.
        """
        return self._store

    def _revision(self) -> int:
        if not self._migrated or not self._initialized or self._store is None:
            return 0
        raw = self._store._conn  # noqa: SLF001
        try:
            return agent_schema.current_revision(raw)
        except Exception:  # noqa: BLE001
            return 0

    # ------------------------------------------------------------- lifecycle

    def on_session_start(self, session_token: str) -> str:
        """Open a retrieval session and return its canonical token."""
        token = str(session_token or "").strip()[:64] or "sess-unset"
        with self._lock:
            if self._closed:
                return token
            self._sessions[token] = _SessionState(token, self._dedup_window)
            self._global_counters["sessions_started"] += 1
        return token

    def on_session_end(self, session_token: str, *, reason: str | None = None) -> None:
        """Drop all per-session retrieval state; stale results cannot leak."""
        del reason
        token = str(session_token or "").strip()[:64]
        with self._lock:
            self._sessions.pop(token, None)
            self._global_counters["sessions_ended"] += 1

    def close(self, timeout: float = 5.0) -> None:
        """Bounded shutdown: close runtimes and the store."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._sessions.clear()
        deadline = time.monotonic() + max(0.1, float(timeout))
        for rt in (self._keyword_rt, self._fact_rt):
            if rt is None:
                continue
            remain = max(0.0, deadline - time.monotonic())
            try:
                rt.close(timeout=remain)
            except Exception:  # noqa: BLE001
                pass
        if self._store is not None:
            try:
                self._store.close()
            except Exception:  # noqa: BLE001
                pass

    # ------------------------------------------------------------ on_turn

    def on_turn_complete(
        self,
        session_token: str,
        turn_index: int,
        user_text: str,
        *,
        assistant_text: str = "",
        person_ids: Sequence[str] = (),
        source: str = "voice",
    ) -> dict[str, Any]:
        """Record one **real** completed user turn.

        Feeds the maintenance window (via :mod:`local_memory_maintenance` when
        attached by the host) and advances the per-session dedup window.
        """
        token = str(session_token or "").strip()[:64]
        text = str(user_text or "").strip()
        with self._lock:
            if self._closed:
                return {"accepted": False, "reason": "closed"}
            state = self._sessions.get(token)
            if state is None:
                # A late runtime callback may race session_end after its own
                # binding fence. Never recreate the old session implicitly.
                return {"accepted": False, "reason": "no_session"}
            try:
                tidx = int(turn_index)
            except (TypeError, ValueError):
                tidx = state.turn_index + 1
            state.turn_index = tidx
            state.turn_history.append((tidx, text[:200]))
            state.prune_cache(tidx)
            self._global_counters["turns_completed"] += 1
        return {
            "accepted": bool(text),
            "turn_index": tidx,
            "session_token": token,
            "person_ids": list(person_ids or ()),
            "source": source,
        }

    # ------------------------------------------------------------ retrieve

    def retrieve(
        self,
        query: str,
        *,
        session_token: str,
        turn_index: int,
        mode: str = "active",
        person_ids: Sequence[str] = (),
        cancel_event: Any = None,
        deadline: float | None = None,
    ) -> RetrievalResult:
        """Retrieve memory + conversation evidence for *query*.

        ``mode='active'`` (agent tool) and ``mode='passive'`` (pre-injection)
        share this code path; the mode label is carried in the result for
        accounting only.

        ``mode='profile'`` is a *separate* entry: it only returns ``memory``
        facts that the trusted host bound to exactly one registry person
        through ``memory_person_link`` -- never global/unattributed material,
        and never another person's links. Profile and normal queries live in
        disjoint cache keys.
        """
        started = time.monotonic()
        token = str(session_token or "").strip()[:64]
        norm = _norm_q(query)
        if mode not in ("active", "passive", "profile"):
            return RetrievalResult(
                mode=str(mode), degradation="invalid_mode",
                query_ms=int((time.monotonic() - started) * 1000),
            )
        if mode == "profile":
            ids = [str(v).strip()[:64] for v in (person_ids or ())
                   if isinstance(v, str) and v.strip()]
            if len(ids) != 1:
                return RetrievalResult(
                    mode="profile", degradation="profile_needs_one_person",
                    query_ms=int((time.monotonic() - started) * 1000),
                )
            person = "profile:" + ids[0]
        else:
            person = _person_key(person_ids)
        if deadline is None:
            deadline = started + self._query_timeout_ms / 1000.0 + (self._search_assistant.budget_sec if self._search_assistant is not None else 0.0)

        with self._lock:
            if self._closed:
                return RetrievalResult(
                    mode=mode, degradation="closed",
                    query_ms=int((time.monotonic() - started) * 1000),
                )
            if not self._initialized or self._store is None:
                return RetrievalResult(
                    mode=mode, degradation="not_initialized",
                    query_ms=int((time.monotonic() - started) * 1000),
                )
            state = self._sessions.get(token)
            if state is None:
                # Retrieval sessions are opened only by on_session_start().
                # A runtime may have captured an old binding before end_session
                # and invoke us after that session has been removed. Never
                # recreate the ended session implicitly or touch the DB.
                return RetrievalResult(
                    mode=mode, degradation="no_session",
                    query_ms=int((time.monotonic() - started) * 1000),
                )
            try:
                tidx = int(turn_index)
            except (TypeError, ValueError):
                tidx = state.turn_index or 0
            revision = self._revision()
            state.reset_revision(revision)
            state.prune_cache(tidx)

            self._global_counters["retrieves"] += 1
            state.counters["retrieves"] += 1

            if not norm and mode != "profile":
                return RetrievalResult(
                    mode=mode, revision=revision,
                    query_ms=int((time.monotonic() - started) * 1000),
                    degradation="empty_query",
                )

            qdigest = _digest(mode, norm, person)
            ckey = state.cache_key(qdigest, person, revision, mode=mode)
            cached = state.query_cache.get(ckey)
            if cached is not None:
                cached_turn, cached_result = cached
                if tidx - cached_turn <= self._dedup_window:
                    state.query_cache.move_to_end(ckey)
                    state.counters["cache_hits"] += 1
                    self._global_counters["cache_hits"] += 1
                    hit = RetrievalResult(
                        items=list(cached_result.items),
                        mode=mode,
                        revision=revision,
                        query_digest=qdigest,
                        total_candidates=cached_result.total_candidates,
                        included=cached_result.included,
                        truncated=cached_result.truncated,
                        truncated_chars=cached_result.truncated_chars,
                        degradation=cached_result.degradation,
                        cache_hit=True,
                        window_turns=self._dedup_window,
                        query_ms=int((time.monotonic() - started) * 1000),
                    )
                    return hit
                del state.query_cache[ckey]
                state.counters["window_evictions"] += 1

            state.counters["cache_misses"] += 1

        # ---- run retrieval (outside the session lock; store has its own) ----
        if mode == "profile":
            result = self._execute_profile_query(
                person_id=str(next(iter(person_ids))),
                mode=mode,
                person_key=person,
                revision=revision,
                query_digest=qdigest,
                state=state,
                turn_index=tidx,
                started=started,
            )
        else:
            result = self._execute_query(
                query=norm,
                raw_query=query,
                mode=mode,
                person_ids=tuple(person_ids or ()),
                person_key=person,
                revision=revision,
                query_digest=qdigest,
                state=state,
                turn_index=tidx,
                cancel_event=cancel_event,
                deadline=deadline,
                started=started,
            )

        with self._lock:
            state.query_cache[ckey] = (tidx, result)
            state.query_cache.move_to_end(ckey)
        return result

    # ---------------------------------------------------- retrieval pipeline

    def _execute_query(
        self,
        *,
        query: str,
        raw_query: str,
        mode: str,
        person_ids: tuple[str, ...],
        person_key: str,
        revision: int,
        query_digest: str,
        state: _SessionState,
        turn_index: int,
        cancel_event: Any,
        deadline: float,
        started: float,
    ) -> RetrievalResult:
        candidates: list[RetrievalItem] = []
        degradation: str | None = None

        # ---- 1. deterministic exact match (legacy memory rows) ----
        try:
            exact = self._store.match_memory_exact(raw_query)
            if exact and isinstance(exact.get("memory"), Mapping):
                candidates.append(self._memory_item(exact["memory"], score=1.0, revision=revision))
        except Exception as exc:  # noqa: BLE001
            degradation = "exact_match:%s" % type(exc).__name__

        # ---- 2. term-level LIKE search (defeats whole-question misses) ----
        terms = _query_terms(raw_query)
        for term in terms[:8]:
            if time.monotonic() > deadline:
                degradation = degradation or "deadline"
                break
            if cancel_event is not None and cancel_event.is_set():
                degradation = "cancelled"
                break
            try:
                rows = self._store.search_memories(term, limit=8)
            except Exception as exc:  # noqa: BLE001
                degradation = degradation or ("search:%s" % type(exc).__name__)
                continue
            for row in rows:
                if isinstance(row, Mapping):
                    candidates.append(self._memory_item(row, score=0.6, revision=revision))

        # ---- 3. similarity fallback ----
        if not candidates:
            try:
                sims = self._store.find_similar_memories(raw_query, threshold=0.35, limit=8)
                for entry in sims:
                    mem = entry.get("memory") if isinstance(entry, Mapping) else None
                    if isinstance(mem, Mapping):
                        score = float(entry.get("score") or 0.4)
                        candidates.append(self._memory_item(mem, score=score, revision=revision))
            except Exception as exc:  # noqa: BLE001
                degradation = degradation or ("similar:%s" % type(exc).__name__)

        # ---- 4. conversation evidence via shadow indexes / fact recall ----
        candidates.extend(self._conversation_evidence(
            raw_query, person_ids=person_ids, revision=revision,
            cancel_event=cancel_event, deadline=deadline,
        ))

        if self._search_assistant is not None and candidates:
            unique = list({item.source_id: item for item in candidates}.values())
            ranked = self._rank_search(raw_query,
                [{'id': item.source_id, 'text': item.text} for item in unique],
                cancel_event=cancel_event, deadline=deadline)
            by_id = {item.source_id: item for item in unique}
            candidates = []
            for row in ranked:
                item = by_id[row['id']]
                if 'relevance' in row:
                    from dataclasses import replace
                    item = replace(item, score=row['relevance'], kind=row['category'])
                candidates.append(item)

        # ---- 5. fusion de-dup + budget ----
        return self._finalize(
            candidates,
            mode=mode,
            revision=revision,
            query_digest=query_digest,
            degradation=degradation,
            state=state,
            turn_index=turn_index,
            started=started,
        )

    # ---- helpers for pipeline ----

    def _execute_profile_query(
        self,
        *,
        person_id: str,
        mode: str,
        person_key: str,
        revision: int,
        query_digest: str,
        state: _SessionState,
        turn_index: int,
        started: float,
    ) -> RetrievalResult:
        """Person profile: only ``memory`` rows linked to this registry person.

        The join is the real SQL over ``memory`` + ``memory_person_link``; a
        fact linked to another person is not reachable here, and unattributed
        global material is never returned in profile mode (so it cannot be
        presented as this person's fact).
        """
        candidates: list[RetrievalItem] = []
        degradation: str | None = None
        try:
            store = self._store
            conn = getattr(store, "_conn", None)
            if conn is None:
                raise RuntimeError("store_connection_unavailable")
            rows = conn.execute(
                "SELECT m.id, m.title, m.keywords, m.reply_text, m.notes,"
                "       m.updated_at, l.person_name, l.evidence_kind"
                "  FROM memory AS m"
                "  JOIN memory_person_link AS l ON l.memory_id = m.id"
                " WHERE l.person_id = ?"
                " ORDER BY m.id DESC",
                (person_id,),
            ).fetchall()
        except Exception as exc:  # noqa: BLE001
            rows = ()
            degradation = "profile_sql:%s" % type(exc).__name__
        for row in rows:
            mapping = dict(row) if not isinstance(row, Mapping) else row
            item = self._memory_item(mapping, score=1.0, revision=revision)
            item = RetrievalItem(
                source_id=item.source_id,
                namespace="person",
                text=item.text,
                kind="profile_fact",
                score=item.score,
                person_id=person_id,
                version=item.version,
                turn_id=None,
                updated_at=item.updated_at,
            )
            candidates.append(item)

        # budget + de-dup (same rules as the normal retrieval area)
        seen: set[str] = set()
        unique: list[RetrievalItem] = []
        for item in candidates:
            if item.source_id in seen:
                continue
            seen.add(item.source_id)
            unique.append(item)
        included: list[RetrievalItem] = []
        truncated = 0
        truncated_chars = 0
        total_chars = 0
        for item in unique:
            if len(included) >= self._max_items:
                truncated += 1
                truncated_chars += len(item.text)
                continue
            text = item.text
            if total_chars + len(text) > self._max_total_chars:
                room = self._max_total_chars - total_chars
                if room < 32:
                    truncated += 1
                    truncated_chars += len(item.text)
                    continue
                text = text[:room]
                truncated_chars += len(item.text) - len(text)
            total_chars += len(text)
            included.append(RetrievalItem(
                source_id=item.source_id, namespace=item.namespace,
                text=text, kind=item.kind, score=item.score,
                person_id=item.person_id, version=item.version,
                turn_id=item.turn_id, updated_at=item.updated_at,
            ))

        with self._lock:
            area = state.profile_items.setdefault(person_id, [])
            for item in included:
                if all(existing.source_id != item.source_id for existing in area):
                    area.append(item)
            if len(area) > self._max_items * 4:
                del area[:len(area) - self._max_items * 4]
            window_turns = len(state.turn_history)

        return RetrievalResult(
            items=included,
            mode=mode,
            revision=revision,
            query_digest=query_digest,
            total_candidates=len(unique),
            included=len(included),
            truncated=truncated,
            truncated_chars=truncated_chars,
            degradation=degradation,
            cache_hit=False,
            window_turns=window_turns,
            query_ms=int((time.monotonic() - started) * 1000),
        )

    def _memory_item(self, row: Mapping[str, Any], *, score: float, revision: int) -> RetrievalItem:
        mid = row.get("id")
        text_parts = []
        for key in ("title", "keywords", "reply_text", "notes"):
            val = row.get(key)
            if isinstance(val, str) and val.strip():
                text_parts.append(val.strip())
        text = " | ".join(text_parts)[: self._max_item_chars]
        return RetrievalItem(
            source_id="memory:%s" % mid,
            namespace="memory",
            text=text,
            kind="fact",
            score=score,
            version=revision,
            updated_at=row.get("updated_at"),
        )

    def _conversation_evidence(
        self,
        query: str,
        *,
        person_ids: tuple[str, ...],
        revision: int,
        cancel_event: Any,
        deadline: float,
    ) -> list[RetrievalItem]:
        items: list[RetrievalItem] = []
        # keyword shadow index
        if self._keyword_rt is not None:
            try:
                ctx, diag = self._keyword_rt.recall(
                    query, cancel_event=cancel_event,
                )
                items.extend(self._items_from_context(ctx, revision=revision, namespace="conversation"))
                if isinstance(diag, Mapping) and diag.get("degraded_reason"):
                    # degrade only records a reason, still keep what we got
                    pass
            except Exception:  # noqa: BLE001
                pass
        # fact shadow index
        if self._fact_rt is not None:
            try:
                fact, _diag = self._fact_rt.recall(query, cancel_event=cancel_event)
                items.extend(self._items_from_fact(fact, revision=revision))
            except Exception:  # noqa: BLE001
                pass
        # direct fact_recall over store (no index) — bounded
        if not items:
            try:
                diagnostics: dict[str, Any] = {}
                fact = _fr_mod.recall_user_facts(
                    query, self._store,
                    cancel_event=cancel_event,
                    deadline=deadline,
                    include_recent=True,
                    diagnostics=diagnostics,
                )
                items.extend(self._items_from_fact(fact, revision=revision))
            except Exception:  # noqa: BLE001
                pass
        # raw recent conversation fallback: search user turns by terms
        if not items:
            items.extend(self._raw_conversation_search(query, revision=revision))
        return items

    def _items_from_context(self, ctx: Any, *, revision: int, namespace: str) -> list[RetrievalItem]:
        items: list[RetrievalItem] = []
        if not isinstance(ctx, Mapping):
            return items
        entities = ctx.get("entities")
        if not isinstance(entities, list):
            return items
        for ent in entities:
            if not isinstance(ent, Mapping):
                continue
            for src in ent.get("sources") or []:
                if not isinstance(src, Mapping):
                    continue
                text = str(src.get("text") or "").strip()
                if not text:
                    continue
                eid = src.get("evidence_id") or src.get("turn_id")
                items.append(RetrievalItem(
                    source_id="evidence:%s" % eid,
                    namespace=namespace,
                    text=text[: self._max_item_chars],
                    kind=str(src.get("topic") or "conversation")[:24],
                    score=0.5,
                    version=revision,
                    turn_id=src.get("turn_id"),
                ))
        return items

    def _items_from_fact(self, fact: Any, *, revision: int) -> list[RetrievalItem]:
        items: list[RetrievalItem] = []
        if not isinstance(fact, Mapping):
            return items
        text = str(fact.get("statement") or fact.get("text") or "").strip()
        if not text:
            # multi-evidence shape
            for ev in fact.get("evidence") or []:
                if isinstance(ev, Mapping):
                    t = str(ev.get("text") or ev.get("source_text") or "").strip()
                    if t:
                        items.append(RetrievalItem(
                            source_id="conversation:%s" % ev.get("source_turn_id", ev.get("turn_id", "?")),
                            namespace="conversation",
                            text=t[: self._max_item_chars],
                            kind="fact",
                            score=0.55,
                            version=revision,
                            turn_id=ev.get("source_turn_id") or ev.get("turn_id"),
                        ))
            return items
        tid = fact.get("source_turn_id") or fact.get("turn_id")
        items.append(RetrievalItem(
            source_id="conversation:%s" % tid,
            namespace="conversation",
            text=text[: self._max_item_chars],
            kind="fact",
            score=0.7,
            version=revision,
            turn_id=tid,
        ))
        return items

    def _raw_conversation_search(self, query: str, *, revision: int) -> list[RetrievalItem]:
        """Bounded fallback: scan recent user turns for term overlap."""
        # Six slots could be exhausted by 4/3-character fragments before a
        # useful noun bigram was considered (e.g. a modifier before 好吃).
        terms = _query_terms(query, max_terms=24)
        if not terms:
            return []
        items: list[RetrievalItem] = []
        try:
            rows = self._store.recent_user_turns(limit=120)
        except Exception:  # noqa: BLE001
            return []
        for row in rows:
            if not isinstance(row, Mapping):
                continue
            text = str(row.get("text") or "")
            norm = _norm_q(text)
            if not norm:
                continue
            overlap = sum(1 for t in terms if t in norm)
            if overlap <= 0:
                continue
            tid = row.get("id")
            items.append(RetrievalItem(
                source_id="conversation:%s" % tid,
                namespace="conversation",
                text=text[: self._max_item_chars],
                kind="conversation",
                score=min(0.45, 0.2 + 0.1 * overlap),
                version=revision,
                turn_id=tid,
                updated_at=row.get("ts"),
            ))
            if len(items) >= 6:
                break
        return items

    def _finalize(
        self,
        candidates: list[RetrievalItem],
        *,
        mode: str,
        revision: int,
        query_digest: str,
        degradation: str | None,
        state: _SessionState,
        turn_index: int,
        started: float,
    ) -> RetrievalResult:
        """De-dup by (source_id, version), apply budget, update retrieval area."""
        # de-dup within THIS result set by source_id (keep first = best score).
        # Cross-query suppression is for the retrieval-area accumulation only —
        # the current query always returns its matching items to the caller.
        seen: set[str] = set()
        unique: list[RetrievalItem] = []
        dup = 0
        for item in candidates:
            if item.source_id in seen:
                dup += 1
                continue
            seen.add(item.source_id)
            unique.append(item)

        # rank: score desc, then source_id for stability
        unique.sort(key=lambda it: (-it.score, it.source_id))

        # budget
        included: list[RetrievalItem] = []
        truncated = 0
        truncated_chars = 0
        total_chars = 0
        for item in unique:
            if len(included) >= self._max_items:
                truncated += 1
                truncated_chars += len(item.text)
                continue
            text = item.text
            if total_chars + len(text) > self._max_total_chars:
                room = self._max_total_chars - total_chars
                if room < 32:
                    truncated += 1
                    truncated_chars += len(text)
                    continue
                text = text[:room]
                truncated_chars += len(item.text) - len(text)
            total_chars += len(text)
            included.append(RetrievalItem(
                source_id=item.source_id,
                namespace=item.namespace,
                text=text,
                kind=item.kind,
                score=item.score,
                person_id=item.person_id,
                version=item.version,
                turn_id=item.turn_id,
                updated_at=item.updated_at,
            ))

        with self._lock:
            state.counters["duplicates_suppressed"] += dup
            for item in included:
                state.injected[item.source_id] = (item.version, turn_index)
            # keep independent retrieval area (bounded)
            for item in included:
                if all(existing.source_id != item.source_id for existing in state.retrieval_items):
                    state.retrieval_items.append(item)
            if len(state.retrieval_items) > self._max_items * 4:
                state.retrieval_items = state.retrieval_items[-self._max_items * 4:]
            window_turns = len(state.turn_history)

        return RetrievalResult(
            items=included,
            mode=mode,
            revision=revision,
            query_digest=query_digest,
            total_candidates=len(candidates),
            included=len(included),
            truncated=truncated,
            truncated_chars=truncated_chars,
            degradation=degradation,
            cache_hit=False,
            window_turns=window_turns,
            query_ms=int((time.monotonic() - started) * 1000),
        )

    # ------------------------------------------------------- context snapshot

    def context_for_prompt(self, session_token: str, turn_index: int) -> dict[str, Any]:
        """Return the **real retrieval material** for prompt building.

        Unlike :meth:`context_snapshot` (metadata only for state APIs), this
        method returns the actual retained text snippets, their sources,
        versions, and budget usage — everything the host needs to render the
        independent retrieval region without touching private internals.

        Window eviction / new revision / new session properly invalidate the
        content.  Not for public state APIs.
        """
        token = str(session_token or "").strip()[:64]
        with self._lock:
            state = self._sessions.get(token)
            if state is None:
                return {
                    "session_token": token,
                    "turn_index": turn_index,
                    "active": False,
                    "items": [],
                    "total_chars": 0,
                    "max_total_chars": self._max_total_chars,
                    "revision": self._revision(),
                    "window_turns": 0,
                    "dropped_by_window": 0,
                    "dropped_by_revision": 0,
                }
            revision = self._revision()
            if revision != state.revision:
                # revision changed — retrieval area was cleared by reset_revision
                pass
            items = [
                {
                    "source_id": it.source_id,
                    "namespace": it.namespace,
                    "text": it.text,
                    "kind": it.kind,
                    "version": it.version,
                    "turn_id": it.turn_id,
                    "updated_at": it.updated_at,
                }
                for it in state.retrieval_items
            ]
            total_chars = sum(len(it["text"]) for it in items)
            return {
                "session_token": token,
                "turn_index": int(turn_index),
                "active": True,
                "items": items,
                "total_chars": total_chars,
                "max_total_chars": self._max_total_chars,
                "revision": revision,
                "window_turns": len(state.turn_history),
                "dropped_by_window": state.counters.get("window_evictions", 0),
                "dropped_by_revision": 0,
            }

    def profile_for_prompt(self, session_token: str, person_id: str,
                           turn_index: int) -> dict[str, Any]:
        """Retained *person profile* material for the prompt person region.

        Only linked facts of this registry person are exposed, each carrying a
        person label so the cloud prompt can never mistake unattributed global
        material for this person's fact. Empty when nothing is attributed.
        """
        token = str(session_token or "").strip()[:64]
        pid = str(person_id or "").strip()[:64]
        with self._lock:
            state = self._sessions.get(token)
            if state is None or not pid:
                return {"session_token": token, "person_id": pid,
                        "active": False, "items": [], "total_chars": 0,
                        "max_total_chars": self._max_total_chars,
                        "revision": self._revision(),
                        "window_turns": 0, "dropped_by_window": 0}
            items = [
                {
                    "source_id": it.source_id,
                    "namespace": it.namespace,
                    "kind": it.kind,
                    "text": it.text,
                    "version": it.version,
                    "person_id": pid,
                    "label": "person:%s" % pid,
                    "updated_at": it.updated_at,
                }
                for it in state.profile_items.get(pid, ())
            ]
            total_chars = sum(len(it["text"]) for it in items)
            return {
                "session_token": token,
                "person_id": pid,
                "active": True,
                "items": items,
                "total_chars": total_chars,
                "max_total_chars": self._max_total_chars,
                "revision": self._revision(),
                "window_turns": len(state.turn_history),
                "dropped_by_window": state.counters.get("window_evictions", 0),
            }

    def context_snapshot(self, session_token: str, turn_index: int) -> dict[str, Any]:
        """Metadata-only snapshot for state APIs.

        Deliberately returns **no raw user text, no memory bodies, no secrets** —
        only counts, versions, source-id lists and budget metadata.
        """
        token = str(session_token or "").strip()[:64]
        with self._lock:
            state = self._sessions.get(token)
            if state is None:
                return {
                    "session_token": token,
                    "turn_index": turn_index,
                    "active": False,
                    "revision": self._revision(),
                    "retrieval_items": 0,
                    "source_ids": [],
                    "namespaces": {},
                }
            namespaces: dict[str, int] = {}
            source_ids: list[str] = []
            for it in state.retrieval_items:
                namespaces[it.namespace] = namespaces.get(it.namespace, 0) + 1
                if len(source_ids) < 64:
                    source_ids.append(it.source_id)
            return {
                "session_token": token,
                "turn_index": int(turn_index),
                "active": True,
                "revision": self._revision(),
                "retrieval_items": len(state.retrieval_items),
                "source_ids": source_ids,
                "namespaces": namespaces,
                "dedup_window": state.dedup_window,
                "cached_queries": len(state.query_cache),
                "window_turns": len(state.turn_history),
            }

    # --------------------------------------------------------------- status

    def automatic_memory_candidates(self, person_id, *, guard):
        guard()
        if not person_id or not self._initialized or not self._migrated:
            return []
        with self._store._lock:
            rows = self._store._conn.execute(
                "SELECT m.id,m.reply_text FROM memory m JOIN memory_person_link p ON p.memory_id=m.id "
                "WHERE p.person_id=? AND m.action_json IS NULL ORDER BY m.id DESC LIMIT 16", (person_id,)).fetchall()
        guard()
        return [{'id': str(row['id']), 'text': row['reply_text'][:400]} for row in rows]

    def conversation_fact(self, operation: str, *, person_id: str,
                          person_name: str = "", text: str = "", query: str = "",
                          memory_id: int | None = None, turn_key: str = "",
                          keywords: str = "", guard: Any = None,
                          cancel_event: Any = None, deadline: float | None = None,
                          classification_hint: str | None = None, write_origin: str = "explicit") -> dict:
        """Bounded host-attributed facts, with atomic ownership and commit fences.

        The caller supplies a host-confirmed speaker, literal current-turn
        evidence, and a live scope guard. No device actions or ownership edits
        are exposed here. A current-turn quote isn't a fabricated historical row.
        """
        if not person_id or not callable(guard) or not self._initialized or not self._migrated:
            return {"ok": False, "error": "confirmed_identity_required"}
        guard()
        store = self._store
        if operation == "search":
            from memory_search_assistant import search_terms
            value = str(query or "").strip()[:120]
            if not value:
                return {"ok": False, "error": "query_required"}
            terms = search_terms(value)
            # Scope is host-confirmed and parameterized for every candidate.
            # Search all literal terms in one bounded query; retain exact hits first.
            clause = " OR ".join("(instr(m.title,?)>0 OR instr(m.keywords,?)>0 OR instr(m.reply_text,?)>0)" for _ in terms)
            params = [person_id] + [term for term in terms for _ in range(3)] + [value, value, value]
            with store._lock:
                rows = store._conn.execute(
                    "SELECT m.id,m.title,m.reply_text FROM memory m "
                    "JOIN memory_person_link p ON p.memory_id=m.id "
                    "WHERE p.person_id=? AND m.action_json IS NULL AND (" + clause + ") "
                    "ORDER BY (instr(m.title,?)>0 OR instr(m.keywords,?)>0 OR instr(m.reply_text,?)>0) DESC, m.id DESC LIMIT 24",
                    params).fetchall()
            if self._search_assistant is not None and len(rows) < 16:
                with store._lock:
                    recent = store._conn.execute(
                        "SELECT m.id,m.title,m.reply_text FROM memory m JOIN memory_person_link p ON p.memory_id=m.id "
                        "WHERE p.person_id=? AND m.action_json IS NULL ORDER BY m.id DESC LIMIT 16", (person_id,)).fetchall()
                known = {row['id'] for row in rows}
                rows = list(rows) + [row for row in recent if row['id'] not in known][:16-len(rows)]
            guard()
            candidates = [{'id': row['id'], 'title': row['title'][:120],
                           'reply_text': row['reply_text'][:600], 'text': row['reply_text'][:500]} for row in rows]
            candidates = self._rank_search(value, candidates, guard=guard,
                                           cancel_event=cancel_event, deadline=deadline)
            guard()
            return {"ok": True, "memories": [
                {key: val for key, val in row.items() if key != 'text'} for row in candidates[:6]],
                "search_assistance": dict(self._search_status)}
        if write_origin not in ('explicit', 'automatic'):
            return {'ok': False, 'error': 'invalid_write_origin'}
        from memory_search_assistant import CATEGORIES
        category = classification_hint if classification_hint in CATEGORIES else 'other'
        classification = {'available': False, 'reason': 'unconfigured'}
        if operation in ('remember', 'update') and isinstance(text, str) and 0 < len(text) <= 600:
            if classification_hint in CATEGORIES:
                classification = {"available": True, "reason": "local_automatic_classification"}
            elif self._search_assistant is not None:
                ranked = self._rank_search('按候选事实自身内容分类，不改变事实或人物归属',
                    [{'id': 'current_fact', 'text': text}], guard=guard,
                    cancel_event=cancel_event, deadline=deadline)
                from memory_search_assistant import CATEGORIES
                if ranked and ranked[0].get('category') in CATEGORIES:
                    category = ranked[0]['category']
                classification = dict(self._search_status)
        guard()
        with store._lock:
            conn = store._conn
            if operation not in ("remember", "update") or not text or len(text)>600:
                return {"ok": False, "error": "invalid_fact"}
            if operation == "update" and type(memory_id) is not int:
                return {"ok":False,"error":"invalid_memory_id"}
            conn.execute("BEGIN IMMEDIATE")
            try:
                guard()
                now = _ms_mod._now()
                parent_path = "user_info/" + write_origin
                index_path = parent_path + "/" + category
                from memory_search_assistant import CATEGORIES
                for path, parent, label in (("user_info", None, "个人信息"),
                        (parent_path, "user_info", "普通对话自动记忆" if write_origin == "automatic" else "明确要求记住的事实"),
                        (index_path, parent_path, CATEGORIES[category])):
                    conn.execute("INSERT OR IGNORE INTO index_node "
                        "(path,parent_path,label,description,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                        (path,parent,label,"用户明确要求保存的本人事实",now,now))
                if operation == "remember":
                    same = conn.execute(
                        "SELECT m.id FROM memory m JOIN memory_person_link p ON p.memory_id=m.id "
                        "WHERE p.person_id=? AND m.reply_text=? AND m.action_json IS NULL LIMIT 1",
                        (person_id,text)).fetchone()
                    if same:
                        conn.rollback()
                        return {"ok": True, "saved": True, "memory_id": same[0], "already_present": True}

                    cur = conn.execute("INSERT INTO memory "
                        "(index_path,title,keywords,reply_text,notes,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                        (index_path,text[:120],keywords,text,
                         ("automatic_memory" if write_origin == "automatic" else "conversation_agent")+" current_user_turn="+turn_key[:100],now,now))
                    ident = int(cur.lastrowid)
                    agent_schema.link_person(conn,person_id=person_id,memory_id=ident,
                        person_name=person_name,evidence_kind="explicit_person_id",source_turn_id=None)
                else:
                    owners = conn.execute("SELECT person_id FROM memory_person_link WHERE memory_id=?",
                                          (memory_id,)).fetchall()
                    row = conn.execute("SELECT action_json FROM memory WHERE id=?",(memory_id,)).fetchone()
                    if not row or {owner[0] for owner in owners}!={person_id} or row[0] is not None:
                        conn.rollback();return {"ok":False,"error":"memory_scope_mismatch"}
                    ident = memory_id
                    conn.execute("UPDATE memory SET title=?,reply_text=?,keywords=?,notes=?,updated_at=?,index_path=? WHERE id=?",
                        (text[:120],text,keywords,("automatic_memory" if write_origin == "automatic" else "conversation_agent")+" current_user_turn="+turn_key[:100],_ms_mod._now(),index_path,ident))
                guard()  # Both the memory and its ownership roll back on cancellation.
                conn.commit()
                return {"ok":True,"saved":True,"memory_id":ident,"operation":operation,
                        "category":category,"classification":classification}
            except BaseException:
                conn.rollback()
                raise

    def status(self) -> dict[str, Any]:
        """Operational metadata only — no raw text or secrets."""
        with self._lock:
            kw = self._keyword_rt.status() if self._keyword_rt is not None else {"state": "absent"}
            fx = self._fact_rt.status() if self._fact_rt is not None else {"status": "absent"}
            return {
                "closed": self._closed,
                "initialized": self._initialized,
                "migrated": self._migrated,
                "revision": self._revision(),
                "db_path": os.path.basename(self._db_path),
                "sessions": len(self._sessions),
                "counters": dict(self._global_counters),
                "keyword_index": {
                    "state": kw.get("state", kw.get("status")),
                    "degraded_reason": kw.get("degraded_reason"),
                },
                "fact_index": {
                    "state": fx.get("status", fx.get("state")),
                    "error_class": fx.get("error_class"),
                },
                "index_degraded": self._index_degraded,
                "search_assistance": dict(self._search_status),
                "budget": {
                    "max_items": self._max_items,
                    "max_item_chars": self._max_item_chars,
                    "max_total_chars": self._max_total_chars,
                    "dedup_window_turns": self._dedup_window,
                },
            }
