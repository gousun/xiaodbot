"""Trial-only editable persona profile with a read-only SQLite source."""
from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

MAX_PERSONA_CHARS = 8000
_LOCAL_KEYS = {"text", "revision", "updated_at"}


class PersonaError(Exception):
    """Fixed-code persona service error; never carries user text or paths."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class PersonaSnapshot:
    text: str
    revision: int
    updated_at: str | None
    source: str

    def public(self) -> dict[str, Any]:
        return {
            "text": self.text,
            "revision": self.revision,
            "updated_at": self.updated_at,
            "editable": True,
            "max_chars": MAX_PERSONA_CHARS,
            "source": self.source,
        }


def _valid_text(value: Any) -> bool:
    if not isinstance(value, str) or not value.strip() or len(value) > MAX_PERSONA_CHARS:
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _valid_revision(value: Any, *, allow_zero: bool) -> bool:
    return (isinstance(value, int) and not isinstance(value, bool) and
            (value >= 0 if allow_zero else value >= 1))


class TrialPersonaService:
    """Loads persona id=1 read-only, then stores edits in a separate local JSON."""

    def __init__(self, db_path: str | Path, local_path: str | Path):
        self.db_path = Path(db_path)
        self.local_path = Path(local_path)
        self._lock = threading.RLock()
        self._source_warning: str | None = None
        self._storage_error: str | None = None
        self._base_snapshot = self._load_readonly_source()
        self._snapshot = self._base_snapshot
        self._load_local_override()

    @classmethod
    def from_config(cls, config: Mapping[str, Any], config_dir: str | Path,
                    local_path: str | Path | None = None) -> "TrialPersonaService":
        root = Path(config_dir)
        memory_cfg = config.get("memory") if isinstance(config.get("memory"), Mapping) else {}
        configured_db = memory_cfg.get("db_path", "memory.db")
        if not isinstance(configured_db, (str, Path)):
            db_path = root / ".persona-source-disabled"
        elif str(configured_db) == ":memory:":
            db_path = root / ".persona-source-disabled"
        else:
            db_path = Path(configured_db)
            if not db_path.is_absolute():
                db_path = root / db_path
        if local_path is None:
            resolved_local = root / "persona.local.json"
        else:
            resolved_local = Path(local_path)
            if not resolved_local.is_absolute():
                resolved_local = root / resolved_local
        return cls(db_path, resolved_local)

    def _load_readonly_source(self) -> PersonaSnapshot:
        fallback = PersonaSnapshot("", 0, None, "safe_default")
        try:
            if not self.db_path.is_file():
                return fallback
            uri = self.db_path.resolve().as_uri() + "?mode=ro"
            connection = sqlite3.connect(uri, uri=True, timeout=1.0)
            try:
                row = connection.execute(
                    "SELECT text, revision, updated_at FROM persona WHERE id = 1"
                ).fetchone()
            finally:
                connection.close()
        except (OSError, sqlite3.Error, ValueError):
            self._source_warning = "persona_source_unavailable"
            return fallback
        if row is None:
            return fallback
        text, revision, updated_at = row
        if not _valid_text(text) or not _valid_revision(revision, allow_zero=True):
            self._source_warning = "persona_source_invalid"
            return fallback
        if updated_at is not None and not isinstance(updated_at, str):
            self._source_warning = "persona_source_invalid"
            return fallback
        return PersonaSnapshot(text, revision, updated_at, "sqlite_readonly")

    def _load_local_override(self) -> None:
        try:
            with self.local_path.open("rb") as stream:
                raw_bytes = stream.read(65537)
        except FileNotFoundError:
            return
        except OSError:
            self._storage_error = "persona_storage_unavailable"
            return
        if len(raw_bytes) > 65536:
            self._storage_error = "persona_storage_unavailable"
            return
        try:
            raw = raw_bytes.decode("utf-8")
            value = json.loads(raw, object_pairs_hook=self._unique_object)
        except (UnicodeError, json.JSONDecodeError, ValueError):
            self._storage_error = "persona_storage_unavailable"
            return
        if (not isinstance(value, dict) or set(value) != _LOCAL_KEYS or
                not _valid_text(value.get("text")) or
                not _valid_revision(value.get("revision"), allow_zero=False) or
                not isinstance(value.get("updated_at"), str)):
            self._storage_error = "persona_storage_unavailable"
            return
        self._snapshot = PersonaSnapshot(value["text"], value["revision"],
                                         value["updated_at"], "local_override")

    @staticmethod
    def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate_key")
            result[key] = value
        return result

    def snapshot(self) -> PersonaSnapshot:
        """Return the immutable in-memory persona for one pipeline turn."""
        with self._lock:
            return self._snapshot

    def get_status(self) -> tuple[int, dict[str, Any]]:
        with self._lock:
            if self._storage_error is not None:
                return 503, {"ok": False, "error": self._storage_error}
            result = {"ok": True, "persona": self._snapshot.public()}
            if self._source_warning is not None:
                result["warning_code"] = self._source_warning
            return 200, result

    def save(self, text: Any, expected_revision: Any) -> tuple[int, dict[str, Any]]:
        if not _valid_text(text) or not _valid_revision(expected_revision, allow_zero=True):
            return 400, {"ok": False, "error": "persona_invalid_request"}
        with self._lock:
            if self._storage_error is not None:
                return 503, {"ok": False, "error": self._storage_error}
            current = self._snapshot
            if expected_revision != current.revision:
                return 409, {"ok": False, "error": "persona_conflict",
                             "current_revision": current.revision}
            updated_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
            revision = current.revision + 1
            payload = {"text": text, "revision": revision, "updated_at": updated_at}
            try:
                self._atomic_write(payload)
            except (OSError, UnicodeError, ValueError):
                return 503, {"ok": False, "error": "persona_storage_unavailable"}
            self._snapshot = PersonaSnapshot(text, revision, updated_at, "local_override")
            return 200, {"ok": True, "persona": self._snapshot.public()}

    def _atomic_write(self, payload: dict[str, Any]) -> None:
        temp_path: str | None = None
        try:
            fd, temp_path = tempfile.mkstemp(prefix=".persona.", suffix=".tmp",
                                             dir=str(self.local_path.parent))
            try:
                os.chmod(temp_path, 0o600)
            except OSError:
                pass
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
                json.dump(payload, stream, ensure_ascii=False, separators=(",", ":"))
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp_path, self.local_path)
            temp_path = None
            try:
                os.chmod(self.local_path, 0o600)
            except OSError:
                pass
        finally:
            if temp_path is not None:
                try:
                    os.unlink(temp_path)
                except OSError:
                    pass
