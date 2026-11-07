"""Bounded single-worker lifecycle for the optional keyword shadow index."""
from __future__ import annotations

from concurrent.futures import Future, TimeoutError as FutureTimeout, InvalidStateError
import queue
import threading
import time
from typing import Any

from keyword_index import KeywordIndex


class KeywordIndexRuntime:
    def __init__(self, store: Any, path: str, query_timeout_ms: int = 80,
                 queue_size: int = 8, max_entities: int = 3, max_sources: int = 6,
                 profile_enabled: bool = True, profile_every_retrievals: int = 10) -> None:
        self._store, self.path = store, path
        self.query_timeout_ms = max(1, min(250, int(query_timeout_ms)))
        self.max_entities, self.max_sources = max(1, int(max_entities)), max(1, int(max_sources))
        self.profile_enabled = bool(profile_enabled)
        try:
            self.profile_every_retrievals = max(1, min(1000000, int(profile_every_retrievals)))
        except (TypeError, ValueError):
            self.profile_every_retrievals = 10
        self._queue: queue.Queue = queue.Queue(maxsize=max(1, min(64, int(queue_size))))
        self._lock = threading.Lock()
        self._closed = False
        self._closing = threading.Event()
        self._notify_pending = False
        self._meta = {"state": "starting", "index_watermark": 0, "source_watermark": None,
                      "degraded_reason": None}
        self._thread = threading.Thread(target=self._run, name="keyword-index-runtime", daemon=True)
        self._thread.start()

    def _set(self, **values):
        with self._lock:
            self._meta.update(values)

    def _drain_accepted(self, index):
        """Finish queued completed-turn counters before releasing the source store."""
        drained = 0
        # Queue capacity is capped, so shutdown work is finite. Pending queries
        # and maintenance callers are released; only accepted retrieval counts
        # are committed, and their original cancellation token is still honored.
        while drained < self._queue.maxsize:
            try:
                kind, payload = self._queue.get_nowait()
            except queue.Empty:
                break
            drained += 1
            if kind == "record" and index is not None:
                context, turn_id, cancel_event = payload
                if cancel_event is not None and cancel_event.is_set():
                    continue
                try:
                    index.record_retrieval(context, turn_id, self._store, cancel_event=cancel_event)
                except Exception:
                    pass
            elif kind == "query" or kind in ("profile_candidates", "save_profile"):
                try:
                    payload[0].cancel()
                except Exception:
                    pass
        with self._lock:
            self._notify_pending = False

    def status(self):
        with self._lock:
            result = dict(self._meta)
            result.update(closed=self._closed, queue_size=self._queue.qsize())
            return result

    def notify_change(self) -> bool:
        with self._lock:
            if self._closed or not self._thread.is_alive():
                return False
            if self._notify_pending:
                return True
            try:
                self._queue.put_nowait(("sync", None))
            except queue.Full:
                return False
            self._notify_pending = True
            return True

    def _diagnostics(self, state: str, started: float, **values):
        result = {"state": state, "entity_hit": False, "query_ms": max(0, int((time.monotonic()-started)*1000)),
                  "resolved_count": 0, "ambiguous_count": 0, "candidate_count": 0,
                  "included_sources": 0, "context_chars": 0, "omitted_sources": 0,
                  "included_relationships": 0, "omitted_relationships": 0,
                  "source_watermark": self._meta.get("source_watermark"),
                  "index_watermark": self._meta.get("index_watermark"), "degraded_reason": None}
        result.update(values)
        return result

    def recall(self, text: str, exclude_turn_id=None, history=None, cancel_event=None):
        started = time.monotonic()
        if cancel_event is not None and cancel_event.is_set():
            return None, self._diagnostics("cancelled", started)
        deadline = started + self.query_timeout_ms / 1000
        future: Future = Future()
        with self._lock:
            if self._closed:
                return None, self._diagnostics("closed", started)
            if not self._thread.is_alive() or self._meta.get("state") == "error":
                reason = self._meta.get("degraded_reason") or "worker_unavailable"
                return None, self._diagnostics("error", started, degraded_reason=reason)
            try:
                self._queue.put_nowait(("query", (future, str(text), exclude_turn_id, history, cancel_event, deadline)))
            except queue.Full:
                return None, self._diagnostics("busy", started, degraded_reason="queue_full")
        while True:
            if future.done():
                try:
                    return future.result()
                except InvalidStateError:
                    return None, self._diagnostics("cancelled", started)
            if (cancel_event is not None and cancel_event.is_set()) or self._closing.is_set():
                future.cancel()
                return None, self._diagnostics("cancelled", started)
            remain = deadline - time.monotonic()
            if remain <= 0:
                future.cancel()
                return None, self._diagnostics("timeout", started, degraded_reason="deadline")
            try:
                return future.result(timeout=min(.01, remain))
            except FutureTimeout:
                continue

    def record_retrieval(self, context, turn_id, cancel_event=None) -> bool:
        """Queue counting without waiting; caller invokes only after normal completion."""
        if not self.profile_enabled or (cancel_event is not None and cancel_event.is_set()):
            return False
        if not isinstance(context, dict):
            return False
        entities = context.get("entities")
        if not isinstance(entities, list):
            return False
        snapshot = {"entities": []}
        for entity in entities[:3]:
            if not isinstance(entity, dict) or entity.get("status") != "resolved":
                continue
            sources = entity.get("sources")
            if not isinstance(sources, list):
                continue
            kept = []
            for source in sources[:6]:
                if not isinstance(source, dict):
                    continue
                kept.append({key: source.get(key) for key in
                             ("evidence_id", "turn_id", "topic", "text", "status",
                              "source_hash", "source_start", "source_end")})
            if kept:
                snapshot["entities"].append({"entity_id": entity.get("entity_id"),
                    "status": "resolved", "sources": kept})
        if not snapshot["entities"]:
            return False
        with self._lock:
            if self._closed or not self._thread.is_alive() or self._meta.get("state") == "error":
                return False
            try:
                self._queue.put_nowait(("record", (snapshot, turn_id, cancel_event)))
            except queue.Full:
                return False
        return True

    def _profile_request(self, kind, payload, fallback, cancel_event=None):
        if not self.profile_enabled or (cancel_event is not None and cancel_event.is_set()):
            return fallback
        started = time.monotonic()
        # Profile maintenance revalidates source rows and commits atomically;
        # give it a separately bounded window instead of the foreground recall
        # budget (typically 80 ms).
        deadline = started + 0.5
        future: Future = Future()
        with self._lock:
            if self._closed or not self._thread.is_alive() or self._meta.get("state") == "error":
                return fallback
            try:
                self._queue.put_nowait((kind, (future, *payload, cancel_event, deadline)))
            except queue.Full:
                return fallback
        while True:
            if (cancel_event is not None and cancel_event.is_set()) or self._closing.is_set():
                future.cancel()
                return fallback
            if future.done():
                try:
                    return future.result()
                except (InvalidStateError, Exception):
                    return fallback
            remain = deadline - time.monotonic()
            if remain <= 0:
                future.cancel()
                return fallback
            try:
                return future.result(timeout=min(.01, remain))
            except FutureTimeout:
                continue

    def profile_candidates(self, every_retrievals=10, max_entities=2, max_sources=12,
                           max_evidence_chars=6000, cancel_event=None):
        return self._profile_request("profile_candidates",
            (every_retrievals, max_entities, max_sources, max_evidence_chars), [], cancel_event)

    def save_profile(self, candidate, evidence_ids, max_chars=300, cancel_event=None,
                     observed_evidence_version=None) -> bool:
        bounded_ids = evidence_ids[:12] if isinstance(evidence_ids, (list, tuple)) else []
        return bool(self._profile_request("save_profile", (candidate, bounded_ids, max_chars,
                                                             observed_evidence_version),
                                          False, cancel_event))

    def close(self, timeout: float = 5):
        with self._lock:
            self._closed = True
            self._closing.set()
            try:
                self._queue.put_nowait(("close", None))
            except queue.Full:
                pass
        self._thread.join(timeout)
        if self._thread.is_alive():
            raise TimeoutError("keyword index worker did not stop; source store must remain open")

    def _run(self):
        index = None
        try:
            index = KeywordIndex(self.path, profile_enabled=self.profile_enabled,
                                 profile_every_retrievals=self.profile_every_retrievals)
            try:
                mark = index.sync(self._store, cancel_event=self._closing)
                self._set(state="ready", index_watermark=mark,
                          source_watermark=mark, degraded_reason=None)
            except Exception as exc:
                self._set(state="error", degraded_reason=type(exc).__name__)
            while True:
                try:
                    kind, payload = self._queue.get(timeout=.1)
                except queue.Empty:
                    if self._closing.is_set():
                        break
                    continue
                if kind == "close":
                    break
                if kind == "sync":
                    with self._lock:
                        self._notify_pending = False
                    try:
                        mark = index.sync(self._store, cancel_event=self._closing)
                        self._set(state="ready", index_watermark=mark, source_watermark=mark,
                                  degraded_reason=None)
                    except Exception as exc:
                        self._set(state="error", degraded_reason=type(exc).__name__)
                    continue
                if kind == "record":
                    context, turn_id, cancel_event = payload
                    # Closing rejects new work and cancels foreground queries,
                    # but records already accepted into this FIFO are durable
                    # accounting work and must drain before the source store is
                    # released. A user-cancelled turn remains ineligible.
                    if self.profile_enabled and not (cancel_event is not None and cancel_event.is_set()):
                        try:
                            index.record_retrieval(context, turn_id, self._store, cancel_event=cancel_event)
                        except Exception:
                            # Accounting is optional and must never poison the recall worker.
                            pass
                    continue
                if kind in ("profile_candidates", "save_profile"):
                    future, *values = payload
                    if len(values) < 2:
                        continue
                    if kind == "profile_candidates":
                        every, entity_limit, source_limit, char_limit, cancel_event, deadline = values
                        fallback = []
                    else:
                        if len(values) >= 6:
                            candidate, evidence_ids, max_chars, observed_version, cancel_event, deadline = values
                        else:
                            candidate, evidence_ids, max_chars, cancel_event, deadline = values
                            observed_version = None
                        fallback = False
                    if future.cancelled() or self._closing.is_set() or (cancel_event is not None and cancel_event.is_set()):
                        continue
                    combined = _CombinedEvent(cancel_event, self._closing, future)
                    try:
                        index.sync(self._store, cancel_event=combined, deadline=deadline)
                        if kind == "profile_candidates":
                            value = index.profile_candidates(self._store, every, entity_limit, source_limit,
                                char_limit, cancel_event=combined, deadline=deadline)
                        else:
                            value = index.save_profile(candidate, evidence_ids, self._store, max_chars,
                                cancel_event=combined, deadline=deadline,
                                observed_evidence_version=observed_version)
                        if not combined.is_set() and time.monotonic() < deadline and not future.cancelled():
                            future.set_result(value)
                    except Exception:
                        if not future.cancelled():
                            try:
                                future.set_result(fallback)
                            except InvalidStateError:
                                pass
                    continue
                future, text, exclude, history, cancel_event, deadline = payload
                if future.cancelled() or (cancel_event is not None and cancel_event.is_set()):
                    continue
                combined = _CombinedEvent(cancel_event, self._closing, future)
                try:
                    if time.monotonic() >= deadline:
                        continue
                    mark = index.sync(self._store, cancel_event=combined, deadline=deadline)
                    result = index.recall(text, self._store, exclude_turn_id=exclude, history=history,
                                          max_entities=self.max_entities, max_sources=self.max_sources,
                                          cancel_event=combined, deadline=deadline)
                    if combined.is_set() or time.monotonic() >= deadline:
                        continue
                    entities = (result or {}).get("entities", [])
                    resolved = sum(e.get("status") == "resolved" for e in entities)
                    ambiguous = sum(e.get("status") == "ambiguous" for e in entities)
                    sources = sum(len(e.get("sources", [])) for e in entities)
                    relationships = sum(len(e.get("relationships", [])) for e in entities)
                    diag = self._diagnostics("ambiguous" if ambiguous and not resolved else "ready" if result else "miss",
                        time.monotonic() - (self.query_timeout_ms / 1000), # replaced below with elapsed from dispatch
                        entity_hit=bool(result), resolved_count=resolved, ambiguous_count=ambiguous,
                        candidate_count=sum(len(e.get("candidates", [])) for e in entities),
                        included_sources=sources, index_watermark=mark, source_watermark=mark,
                        included_relationships=relationships,
                        omitted_sources=index._last_recall_diagnostics.get("omitted_sources", 0),
                        context_chars=index._last_recall_diagnostics.get("context_chars", 0))
                    # query_ms is measured on the calling side; retain a real nonnegative worker duration here.
                    diag["query_ms"] = max(0, int((time.monotonic() - (deadline - self.query_timeout_ms/1000))*1000))
                    with self._lock:
                        self._meta.update(state=diag["state"], index_watermark=mark,
                                          source_watermark=mark, degraded_reason=None)
                    if not future.cancelled():
                        future.set_result((result, diag))
                except (InterruptedError, TimeoutError):
                    continue
                except Exception as exc:
                    self._set(state="error", degraded_reason=type(exc).__name__)
                    if not future.cancelled():
                        try:
                            future.set_result((None, self._diagnostics("error", time.monotonic(),
                                degraded_reason=type(exc).__name__)))
                        except InvalidStateError:
                            pass
        except Exception as exc:
            self._set(state="error", degraded_reason=type(exc).__name__)
        finally:
            self._drain_accepted(index)
            if index is not None:
                index.close()
            self._set(state="closed" if self._closing.is_set() else self._meta.get("state", "error"))


class _CombinedEvent:
    def __init__(self, *events):
        self.events = events

    def is_set(self):
        return any(event is not None and (event.cancelled() if isinstance(event, Future) else event.is_set())
                   for event in self.events)
