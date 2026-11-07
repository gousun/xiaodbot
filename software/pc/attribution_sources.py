"""Trusted source-row ledger for the fixed memory-attribution procedure (R18).

The attribution procedure may only bind to a *real* user conversation row that
the host itself wrote for the same session / voice epoch / connection
generation / turn. A cloud model, a late UI request or a probe can never hand
in an arbitrary integer and receive a binding.

``AttributionSourceLedger`` is the bounded, host-owned map of exactly those
writes:

* the host records ``row_id`` right after its real conversation logger wrote
  the turn, together with the identity it captured *before* the write;
* the verifier re-checks the recorded identity against the scope the procedure
  is confirming, and (when a reader exists) that the DB row still exists with
  ``role = "user"``;
* entries are bounded (LRU) and expire, so the map never becomes an unbounded
  id oracle.

Nothing here reads text, names or embeddings -- only ids, roles and identity
tuples -- and the status output carries no session tokens.
"""
from __future__ import annotations

import threading
import time
from collections import OrderedDict
from typing import Any, Callable, Mapping

__all__ = ["AttributionSourceLedger"]


def _identity(session_token: Any, voice_epoch: Any,
              connection_generation: Any) -> tuple[Any, Any, Any]:
    return (session_token, voice_epoch, connection_generation)


class AttributionSourceLedger:
    """Bounded map of host-written attribution source rows (thread-safe)."""

    def __init__(self, *, row_reader: Callable[[int], Mapping[str, Any] | None] | None = None,
                 clock: Callable[[], float] = time.monotonic,
                 max_entries: int = 512,
                 ttl_sec: float = 900.0) -> None:
        self._reader = row_reader if callable(row_reader) else None
        self._clock = clock if callable(clock) else time.monotonic
        self._max_entries = max(16, int(max_entries))
        self._ttl = max(30.0, float(ttl_sec))
        self._lock = threading.RLock()
        self._entries: "OrderedDict[int, dict[str, Any]]" = OrderedDict()
        self._counters = {"recorded": 0, "verified": 0, "rejected_missing": 0,
                          "rejected_scope": 0, "rejected_role": 0,
                          "rejected_expired": 0}

    # ------------------------------------------------------------ writing

    def record(self, row_id: Any, *, session_token: Any, voice_epoch: Any,
               connection_generation: Any, turn_key: Any = None,
               role: str = "user", turn_index: Any = None) -> bool:
        """Record one real logger write; only these rows may ever be cited."""
        if not isinstance(row_id, int) or isinstance(row_id, bool) or row_id <= 0:
            return False
        entry = {
            "identity": _identity(session_token, voice_epoch,
                                  connection_generation),
            "turn_key": str(turn_key) if turn_key is not None else None,
            "role": str(role or "user"),
            "turn_index": turn_index if isinstance(turn_index, int) else None,
            "at": self._clock(),
        }
        with self._lock:
            self._entries[row_id] = entry
            self._entries.move_to_end(row_id)
            while len(self._entries) > self._max_entries:
                self._entries.popitem(last=False)
            self._counters["recorded"] += 1
        return True

    def forget(self, row_id: Any = None) -> None:
        with self._lock:
            if row_id is None:
                self._entries.clear()
            else:
                self._entries.pop(int(row_id), None)

    # ---------------------------------------------------------- verifying

    def verify(self, row_id: Any, session: Any = None,
               *, turn_key: Any = None) -> bool:
        """True only for a host-written user row of this exact turn/scope."""
        if not isinstance(row_id, int) or isinstance(row_id, bool) or row_id <= 0:
            return False
        with self._lock:
            entry = self._entries.get(row_id)
            if entry is None:
                self._counters["rejected_missing"] += 1
                return False
            if session is not None and tuple(session) != entry["identity"]:
                self._counters["rejected_scope"] += 1
                return False
            if (not isinstance(turn_key, str) or not turn_key
                    or entry.get("turn_key") != turn_key):
                self._counters["rejected_scope"] += 1
                return False
            if (self._clock() - float(entry.get("at") or 0.0)) > self._ttl:
                self._entries.pop(row_id, None)
                self._counters["rejected_expired"] += 1
                return False
            if str(entry.get("role") or "user") != "user":
                self._counters["rejected_role"] += 1
                return False
        reader = self._reader
        if reader is not None:
            try:
                row = reader(row_id)
            except Exception:
                row = None
            if not isinstance(row, Mapping):
                self._counters["rejected_missing"] += 1
                return False
            if str(row.get("role") or "") != "user":
                self._counters["rejected_role"] += 1
                return False
        with self._lock:
            self._counters["verified"] += 1
        return True

    # ------------------------------------------------------------- status

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {"entries": len(self._entries),
                    "max_entries": self._max_entries,
                    "ttl_sec": self._ttl,
                    "counters": dict(self._counters)}
