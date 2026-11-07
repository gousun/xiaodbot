"""Bounded asynchronous owner for the optional personal-fact shadow index."""
from __future__ import annotations

from concurrent.futures import Future, TimeoutError as FutureTimeout, InvalidStateError
import queue
import threading
import time
from typing import Any

from fact_evidence_index import FactEvidenceIndex
from fact_recall import recall_user_facts


class FactIndexRuntime:
    """A single worker owns index construction, every operation, and close."""

    def __init__(self, store: Any, path: str, *, query_timeout_ms: int = 100,
                 queue_size: int = 8) -> None:
        self._store, self.path = store, path
        self.query_timeout_ms = max(1, int(query_timeout_ms))
        self._queue: queue.Queue = queue.Queue(maxsize=max(1, int(queue_size)))
        self._lock = threading.Lock()
        self._closed = False
        self._closing = threading.Event()
        self._notify_pending = False
        self._meta = {"status": "starting", "watermark": 0, "source_watermark": None,
                      "error_class": None, "queue_size": 0}
        self._thread = threading.Thread(target=self._run, name="fact-index-runtime", daemon=True)
        self._thread.start()

    def _set_meta(self, **values: Any) -> None:
        with self._lock:
            self._meta.update(values)
            self._meta["queue_size"] = self._queue.qsize()

    def status(self) -> dict[str, Any]:
        with self._lock:
            result = dict(self._meta)
            result["queue_size"] = self._queue.qsize()
            result["closed"] = self._closed
            return result

    def notify_change(self) -> bool:
        """Queue one maintenance hint; repeated hints are coalesced."""
        with self._lock:
            if self._closed:
                return False
            if self._notify_pending:
                return True
            try:
                self._queue.put_nowait(("sync", None))
            except queue.Full:
                return False
            self._notify_pending = True
            self._meta["queue_size"] = self._queue.qsize()
            return True

    def recall(self, text: str, exclude_turn_id: int | None = None,
               cancel_event=None) -> tuple[dict[str, Any] | None, dict[str, Any]]:
        if cancel_event is not None and cancel_event.is_set():
            return None, {**self.status(), "status": "cancelled"}
        deadline = time.monotonic() + self.query_timeout_ms / 1000
        with self._lock:
            if self._meta.get("status") == "error" and not self._thread.is_alive():
                return None, {**self._meta, "status": "error", "closed": self._closed}
        future: Future = Future()
        with self._lock:
            if self._closed:
                return None, {**self._meta, "status": "closed", "closed": True}
            try:
                self._queue.put_nowait(("query", (future, text, exclude_turn_id, cancel_event, deadline)))
            except queue.Full:
                return None, {**self._meta, "status": "busy", "queue_size": self._queue.qsize()}
            self._meta["queue_size"] = self._queue.qsize()
        while True:
            if future.done():
                try:
                    return future.result()
                except InvalidStateError:
                    return None, {**self.status(), "status": "cancelled"}
            if (cancel_event is not None and cancel_event.is_set()) or self._closing.is_set():
                future.cancel()
                return None, {**self.status(), "status": "cancelled"}
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                future.cancel()
                return None, {**self.status(), "status": "timeout"}
            try:
                return future.result(timeout=min(.01, remaining))
            except FutureTimeout:
                continue

    def close(self, timeout: float | None = None) -> None:
        with self._lock:
            self._closed = True
            self._closing.set()
            # Worker checks closing between commands; sentinel is best effort.
            try:
                self._queue.put_nowait(("close", None))
            except queue.Full:
                pass
        self._thread.join(timeout)
        if self._thread.is_alive():
            raise TimeoutError("fact index worker did not stop; source store must remain open")

    def _run(self) -> None:
        index = None
        try:
            index = FactEvidenceIndex(self.path)
            try:
                index.sync(self._store, cancel_event=self._closing)
                self._set_meta(status="ready", watermark=index.watermark,
                               source_watermark=index.watermark, error_class=None)
            except Exception as exc:
                self._set_meta(status="error", error_class=type(exc).__name__)
            while not self._closing.is_set():
                try:
                    kind, payload = self._queue.get(timeout=0.1)
                except queue.Empty:
                    continue
                if kind == "close":
                    break
                if kind == "sync":
                    with self._lock:
                        self._notify_pending = False
                if kind == "sync":
                    try:
                        mark = index.sync(self._store, cancel_event=self._closing)
                        self._set_meta(status="ready", watermark=mark,
                                       source_watermark=mark, error_class=None)
                    except Exception as exc:
                        self._set_meta(status="error", error_class=type(exc).__name__)
                    continue
                future, text, exclude, cancel_event, deadline = payload
                if future.cancelled() or (cancel_event is not None and cancel_event.is_set()):
                    continue
                effective_cancel = _CombinedEvent(cancel_event, self._closing, future)
                try:
                    source_mark = index._max_id(self._store)
                    current = index.watermark
                    if index._source_identity(self._store) != self._store.conversation_source_identity():
                        raise ValueError("fact evidence index source mismatch")
                    if source_mark != current:
                        current = index.sync(self._store, cancel_event=effective_cancel, deadline=deadline)
                    if current < source_mark:
                        raise RuntimeError("index watermark behind source")
                    diagnostics: dict[str, Any] = {}
                    fact = recall_user_facts(text, self._store, exclude_turn_id=exclude,
                                             evidence_index=index, cancel_event=effective_cancel,
                                             deadline=deadline, include_recent=False,
                                             diagnostics=diagnostics)
                    if effective_cancel.is_set():
                        continue
                    if time.monotonic() > deadline:
                        continue
                    self._set_meta(status="ready", watermark=current, source_watermark=source_mark,
                                   error_class=None,
                                   evidence_state=diagnostics.get("evidence_state", "unknown"),
                                   retracted_topics=diagnostics.get("retracted_topics", []))
                    if not future.cancelled():
                        try:
                            future.set_result((fact, self.status()))
                        except InvalidStateError:
                            pass
                except (InterruptedError, TimeoutError):
                    continue
                except Exception as exc:
                    self._set_meta(status="error", error_class=type(exc).__name__)
                    if not future.cancelled():
                        try:
                            future.set_result((None, self.status()))
                        except InvalidStateError:
                            pass
        except Exception as exc:
            self._set_meta(status="error", error_class=type(exc).__name__)
        finally:
            if index is not None:
                index.close()
            self._set_meta(status="closed" if self._closing.is_set() else self._meta["status"])


class _CombinedEvent:
    def __init__(self, *events):
        self.events = events

    def is_set(self):
        return any(event is not None and (event.cancelled() if isinstance(event, Future)
                                          else event.is_set()) for event in self.events)
