"""Bounded process-local cache for validated embedding vectors."""
from __future__ import annotations

import hashlib
import math
import threading
from collections import OrderedDict
from typing import Iterable


EMBEDDING_COMPAT_VERSION = "laya-embed-v1"
DEFAULT_MAX_ENTRIES = 4096
DEFAULT_MAX_FLOATS = 1_048_576


class EmbeddingVectorCache:
    """Thread-safe LRU keyed by service namespace and complete raw text hash."""

    def __init__(self, max_entries: int = DEFAULT_MAX_ENTRIES,
                 max_floats: int = DEFAULT_MAX_FLOATS) -> None:
        if (type(max_entries) is not int or type(max_floats) is not int
                or max_entries <= 0 or max_floats <= 0):
            raise ValueError("cache limits must be positive integers")
        self.max_entries = max_entries
        self.max_floats = max_floats
        self._lock = threading.RLock()
        self._values: OrderedDict[tuple[str, str], tuple[float, ...]] = OrderedDict()
        self._dimensions: OrderedDict[str, int] = OrderedDict()
        self._namespace_entries: dict[str, int] = {}
        self._float_count = 0
        self._hits = self._misses = self._evictions = 0

    @staticmethod
    def key(namespace: str, raw_text: str) -> tuple[str, str]:
        digest = hashlib.sha256(raw_text.encode("utf-8")).hexdigest()
        return namespace, digest

    def get(self, namespace: str, raw_text: str) -> tuple[float, ...] | None:
        key = self.key(namespace, raw_text)
        with self._lock:
            value = self._values.get(key)
            if value is None:
                self._misses += 1
                return None
            self._values.move_to_end(key)
            self._hits += 1
            return value

    def put_many(self, namespace: str, items: Iterable[tuple[str, tuple[float, ...]]]) -> bool:
        pairs = list(items)
        if not pairs:
            return True
        dims = {len(vector) for _, vector in pairs}
        if len(dims) != 1 or 0 in dims:
            return False
        for _, vector in pairs:
            for value in vector:
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    return False
                try:
                    if not math.isfinite(float(value)):
                        return False
                except (OverflowError, ValueError):
                    return False
            if not any(float(value) != 0.0 for value in vector):
                return False
        dimension = next(iter(dims))
        with self._lock:
            known = self._dimensions.get(namespace)
            if known is not None and known != dimension:
                self._clear_namespace_locked(namespace)
            if dimension > self.max_floats:
                return False
            self._dimensions[namespace] = dimension
            self._dimensions.move_to_end(namespace)
            for raw_text, vector in pairs:
                key = self.key(namespace, raw_text)
                value = tuple(vector)
                old = self._values.get(key)
                if old is not None:
                    self._float_count -= len(old)
                else:
                    self._namespace_entries[namespace] = self._namespace_entries.get(namespace, 0) + 1
                self._values[key] = value
                self._float_count += len(value)
                self._values.move_to_end(key)
                while len(self._values) > self.max_entries or self._float_count > self.max_floats:
                    evicted_key, evicted = self._values.popitem(last=False)
                    self._float_count -= len(evicted)
                    self._note_entry_removed_locked(evicted_key[0])
                    self._evictions += 1
        return True

    def clear_namespace(self, namespace: str) -> None:
        with self._lock:
            self._clear_namespace_locked(namespace)

    def clear_prefix_except(self, prefix: str, keep_namespace: str) -> None:
        """Drop old health-signature namespaces for one service URL."""
        with self._lock:
            stale = {key[0] for key in self._values
                     if key[0].startswith(prefix) and key[0] != keep_namespace}
            stale.update(ns for ns in self._dimensions
                         if ns.startswith(prefix) and ns != keep_namespace)
            for namespace in stale:
                self._clear_namespace_locked(namespace)

    def _clear_namespace_locked(self, namespace: str) -> None:
        for key in [key for key in self._values if key[0] == namespace]:
            self._float_count -= len(self._values.pop(key))
        self._dimensions.pop(namespace, None)
        self._namespace_entries.pop(namespace, None)

    def _note_entry_removed_locked(self, namespace: str) -> None:
        remaining = self._namespace_entries.get(namespace, 0) - 1
        if remaining <= 0:
            self._namespace_entries.pop(namespace, None)
            self._dimensions.pop(namespace, None)
        else:
            self._namespace_entries[namespace] = remaining

    def dimension(self, namespace: str) -> int | None:
        with self._lock:
            dimension = self._dimensions.get(namespace)
            if dimension is not None:
                self._dimensions.move_to_end(namespace)
            return dimension

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {"size": len(self._values), "float_count": self._float_count,
                    "hits": self._hits, "misses": self._misses, "evictions": self._evictions}


GLOBAL_EMBEDDING_CACHE = EmbeddingVectorCache()
