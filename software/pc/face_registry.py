"""Local SQLite face template registry (production module).

Stores stable UUID ``person_id`` records with per-angle embedding
templates captured during a guided enrollment.  Properties required by
the spec:

* Enrollments are written in ONE transaction: either the complete
  person (name + all angle templates) exists afterwards, or nothing does.
  Incomplete/cancelled enrollments never leave partial rows.
* Cosine matching with a configurable threshold and best-vs-runner-up
  margin (defaults 0.5 / 0.05).  BOTH are engineering defaults that are
  explicitly NOT calibrated; unknown faces stay unknown — nearest
  neighbour is never forced.
* Vectors are validated (dimension, finiteness, L2 norm) and templates
  from a different model identity are rejected (no mixed-model DB).
* Raw photos are never persisted (there is no photo column at all).
* Creating a fresh database writes only schema/meta — no test identities.

Stdlib only (sqlite3 + struct); safe to import from the main venv.
"""

from __future__ import annotations

import math
import sqlite3
import struct
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Any, Iterable, Sequence

DEFAULT_MODEL_ID = "buffalo_m@w600k_r50"
DEFAULT_EMBEDDING_DIM = 512
DEFAULT_COSINE_THRESHOLD = 0.5
DEFAULT_MARGIN = 0.05
DEFAULT_REQUIRED_ANGLES: tuple[str, ...] = ("front", "left", "right", "up", "down")
NORM_TOLERANCE = 0.05
MAX_NAME_LEN = 32
MAX_ANGLE_LEN = 16
ANGLE_CHARSET = set("abcdefghijklmnopqrstuvwxyz0123456789_")

SCHEMA_VERSION = 1

ERROR_DB = "db_error"
ERROR_INVALID_NAME = "invalid_name"
ERROR_DUPLICATE_NAME = "duplicate_name"
ERROR_DUPLICATE_EMBEDDING = "duplicate_embedding"
ERROR_MISSING_ANGLES = "missing_angles"
ERROR_MODEL_MISMATCH = "model_mismatch"
ERROR_BAD_DIMENSION = "bad_dimension"
ERROR_BAD_VALUES = "bad_values"
ERROR_BAD_NORM = "bad_norm"
ERROR_EMPTY_ENROLLMENT = "empty_enrollment"
ERROR_NO_TEMPLATES = "no_templates"
ERROR_BAD_QUERY = "bad_query"
ERROR_NOT_FOUND = "not_found"
ERROR_INTERNAL = "internal_error"

MATCH_REASON_MATCHED = "matched"
MATCH_REASON_BELOW_THRESHOLD = "below_threshold"
MATCH_REASON_AMBIGUOUS_MARGIN = "ambiguous_margin"
MATCH_REASON_NO_TEMPLATES = "no_templates"
MATCH_REASON_BAD_QUERY = "bad_query"


class RegistryError(Exception):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(code)
        self.code = code
        self.detail = detail


@dataclass(frozen=True)
class EnrollmentSample:
    """One angle template.  Embedding only — no image bytes, ever."""

    angle: str
    embedding: Sequence[float]
    captured_at: float
    model_id: str = DEFAULT_MODEL_ID


@dataclass(frozen=True)
class MatchDecision:
    decision: str  # "match" | "unknown"
    reason: str
    person_id: str | None = None
    name: str | None = None
    best_score: float | None = None
    second_score: float | None = None
    best_angle: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "decision": self.decision,
            "reason": self.reason,
            "person_id": self.person_id,
            "name": self.name,
            "best_score": self.best_score,
            "second_score": self.second_score,
            "best_angle": self.best_angle,
        }


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def validate_name(name: Any) -> str:
    if not isinstance(name, str):
        raise RegistryError(ERROR_INVALID_NAME, "name must be a string")
    cleaned = name.strip()
    if not 1 <= len(cleaned) <= MAX_NAME_LEN:
        raise RegistryError(ERROR_INVALID_NAME, "name length out of range")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in cleaned):
        raise RegistryError(ERROR_INVALID_NAME, "name contains control characters")
    return cleaned


def validate_angle(angle: Any) -> str:
    if not isinstance(angle, str) or not 1 <= len(angle) <= MAX_ANGLE_LEN:
        raise RegistryError(ERROR_MISSING_ANGLES, "angle must be a short string")
    if any(ch not in ANGLE_CHARSET for ch in angle):
        raise RegistryError(ERROR_MISSING_ANGLES, "angle charset")
    return angle


def validate_embedding(
    embedding: Any, *, dim: int = DEFAULT_EMBEDDING_DIM
) -> tuple[tuple[float, ...], float]:
    if isinstance(embedding, (bytes, bytearray)):
        raise RegistryError(ERROR_BAD_VALUES, "embedding must be a float sequence")
    if not isinstance(embedding, Sequence) or isinstance(embedding, (str, bytes)):
        raise RegistryError(ERROR_BAD_VALUES, "embedding must be a sequence")
    if len(embedding) != dim:
        raise RegistryError(ERROR_BAD_DIMENSION, f"expected {dim} values")
    values: list[float] = []
    for item in embedding:
        if isinstance(item, bool) or not isinstance(item, (int, float)):
            raise RegistryError(ERROR_BAD_VALUES, "embedding entries must be numeric")
        number = float(item)
        if not math.isfinite(number):
            raise RegistryError(ERROR_BAD_VALUES, "embedding must be finite")
        values.append(number)
    norm = math.sqrt(sum(v * v for v in values))
    if norm <= 1e-9:
        raise RegistryError(ERROR_BAD_NORM, "embedding norm is zero")
    if abs(norm - 1.0) > NORM_TOLERANCE:
        raise RegistryError(ERROR_BAD_NORM, f"embedding norm {norm:.4f} outside tolerance")
    return (tuple(values), float(norm))


def pack_vector(values: Sequence[float], *, dim: int = DEFAULT_EMBEDDING_DIM) -> bytes:
    return struct.pack("<%df" % dim, *[float(v) for v in values])


def unpack_vector(blob: bytes, *, dim: int = DEFAULT_EMBEDDING_DIM) -> tuple[float, ...]:
    if not isinstance(blob, (bytes, bytearray)) or len(blob) != dim * 4:
        raise RegistryError(ERROR_BAD_VALUES, "stored vector size mismatch")
    return struct.unpack("<%df" % dim, bytes(blob))


def cosine_similarity(a: Sequence[float], b: Sequence[float]) -> float:
    dot = 0.0
    norm_a = 0.0
    norm_b = 0.0
    for x, y in zip(a, b):
        dot += x * y
        norm_a += x * x
        norm_b += y * y
    if norm_a <= 0.0 or norm_b <= 0.0:
        return 0.0
    return dot / math.sqrt(norm_a * norm_b)


_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS registry_meta ("
    " key TEXT PRIMARY KEY,"
    " value TEXT NOT NULL"
    ")",
    "CREATE TABLE IF NOT EXISTS persons ("
    " person_id TEXT PRIMARY KEY,"
    " name TEXT NOT NULL,"
    " created_at REAL NOT NULL,"
    " updated_at REAL NOT NULL"
    ")",
    "CREATE TABLE IF NOT EXISTS embeddings ("
    " embedding_id TEXT PRIMARY KEY,"
    " person_id TEXT NOT NULL,"
    " angle TEXT NOT NULL,"
    " model_id TEXT NOT NULL,"
    " dim INTEGER NOT NULL,"
    " vector BLOB NOT NULL,"
    " norm REAL NOT NULL,"
    " created_at REAL NOT NULL,"
    " FOREIGN KEY(person_id) REFERENCES persons(person_id) ON DELETE CASCADE"
    ")",
    "CREATE INDEX IF NOT EXISTS idx_embeddings_person ON embeddings(person_id)",
    "CREATE TABLE IF NOT EXISTS person_details ("
    " person_id TEXT PRIMARY KEY REFERENCES persons(person_id) ON DELETE CASCADE,"
    " relationship TEXT NOT NULL, role TEXT NOT NULL CHECK(role IN ('owner','member'))) ",
    "CREATE UNIQUE INDEX IF NOT EXISTS one_face_owner ON person_details(role) WHERE role='owner'",
)


class FaceRegistry:
    """SQLite-backed template registry with transactional enrollment."""

    def __init__(
        self,
        db_path: str,
        *,
        model_id: str = DEFAULT_MODEL_ID,
        embedding_dim: int = DEFAULT_EMBEDDING_DIM,
        cosine_threshold: float = DEFAULT_COSINE_THRESHOLD,
        margin: float = DEFAULT_MARGIN,
        required_angles: Sequence[str] = DEFAULT_REQUIRED_ANGLES,
        allow_duplicate_names: bool = False,
        now_fn: Any = time.time,
    ) -> None:
        if not isinstance(db_path, str) or not db_path:
            raise RegistryError(ERROR_DB, "db_path must be a non-empty string")
        if not _is_int(embedding_dim) or embedding_dim <= 0:
            raise RegistryError(ERROR_BAD_DIMENSION, "embedding_dim must be positive")
        if not isinstance(cosine_threshold, (int, float)) or not math.isfinite(float(cosine_threshold)):
            raise RegistryError(ERROR_BAD_VALUES, "cosine_threshold must be finite")
        if not isinstance(margin, (int, float)) or not math.isfinite(float(margin)):
            raise RegistryError(ERROR_BAD_VALUES, "margin must be finite")
        self._db_path = db_path
        self._model_id = model_id
        self._dim = int(embedding_dim)
        self._cosine_threshold = float(cosine_threshold)
        self._margin = float(margin)
        self._required_angles = tuple(validate_angle(a) for a in required_angles)
        if not self._required_angles:
            raise RegistryError(ERROR_MISSING_ANGLES, "required_angles must not be empty")
        self._allow_duplicate_names = bool(allow_duplicate_names)
        self._now = now_fn
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        try:
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._create_schema()
        except Exception:
            try:
                self._conn.close()
            except sqlite3.Error:
                pass
            raise

    # --- schema / meta ---------------------------------------------------

    def _create_schema(self) -> None:
        with self._lock:
            try:
                for statement in _SCHEMA:
                    self._conn.execute(statement)
                self._conn.execute(
                    "INSERT OR IGNORE INTO registry_meta(key, value) VALUES('schema_version', ?)",
                    (str(SCHEMA_VERSION),),
                )
                self._conn.execute(
                    "INSERT OR IGNORE INTO registry_meta(key, value) VALUES('model_id', ?)",
                    (self._model_id,),
                )
                self._conn.execute(
                    "INSERT OR IGNORE INTO registry_meta(key, value) VALUES('embedding_dim', ?)",
                    (str(self._dim),),
                )
                self._conn.commit()
            except sqlite3.Error as exc:
                raise RegistryError(ERROR_DB, f"schema setup failed:{type(exc).__name__}") from exc
            # A brand-new database contains schema/meta only — never identities.
            self._check_meta_locked()

    def _check_meta_locked(self) -> None:
        try:
            rows = dict(self._conn.execute("SELECT key, value FROM registry_meta").fetchall())
        except sqlite3.Error as exc:
            raise RegistryError(ERROR_DB, f"meta read failed:{type(exc).__name__}") from exc
        if rows.get("schema_version") != str(SCHEMA_VERSION):
            raise RegistryError(ERROR_DB, "schema_version mismatch")
        stored_model = rows.get("model_id")
        stored_dim = rows.get("embedding_dim")
        if stored_model != self._model_id:
            raise RegistryError(
                ERROR_MODEL_MISMATCH,
                f"db model {stored_model} != configured {self._model_id}",
            )
        if stored_dim != str(self._dim):
            raise RegistryError(ERROR_BAD_DIMENSION, "db embedding_dim mismatch")

    @property
    def model_id(self) -> str:
        return self._model_id

    @property
    def embedding_dim(self) -> int:
        return self._dim

    @property
    def cosine_threshold(self) -> float:
        return self._cosine_threshold

    @property
    def margin(self) -> float:
        return self._margin

    # --- enrollment ------------------------------------------------------

    def enroll_person(
        self,
        name: Any,
        samples: Iterable[EnrollmentSample],
        *,
        person_id: str | None = None,
        created_at: float | None = None,
        relationship: str = "未设置",
        role: str = "member",
    ) -> str:
        """Atomically store one person with all angle templates.

        Validates everything first, then writes inside a single
        transaction.  Any failure rolls back to the pre-call state.
        """
        cleaned_name = validate_name(name)
        relationship = validate_name(relationship)
        if role not in ("owner", "member"):
            raise RegistryError("invalid_role")
        if role == "owner":
            relationship = "主人"
        sample_list = list(samples)
        if not sample_list:
            raise RegistryError(ERROR_EMPTY_ENROLLMENT, "no samples")

        validated: list[tuple[str, tuple[float, ...], float, float]] = []
        seen_angles: set[str] = set()
        seen_vectors: set[bytes] = set()
        for sample in sample_list:
            if not isinstance(sample, EnrollmentSample):
                raise RegistryError(ERROR_BAD_VALUES, "samples must be EnrollmentSample")
            if sample.model_id != self._model_id:
                raise RegistryError(
                    ERROR_MODEL_MISMATCH,
                    f"sample model {sample.model_id} != {self._model_id}",
                )
            angle = validate_angle(sample.angle)
            if not isinstance(sample.captured_at, (int, float)) or isinstance(sample.captured_at, bool):
                raise RegistryError(ERROR_BAD_VALUES, "captured_at must be numeric")
            captured_at = float(sample.captured_at)
            if not math.isfinite(captured_at) or captured_at <= 0.0:
                raise RegistryError(ERROR_BAD_VALUES, "captured_at must be finite positive")
            values, norm = validate_embedding(sample.embedding, dim=self._dim)
            packed = pack_vector(values, dim=self._dim)
            if packed in seen_vectors:
                raise RegistryError(ERROR_DUPLICATE_EMBEDDING, "duplicate vector inside enrollment")
            seen_vectors.add(packed)
            validated.append((angle, values, norm, captured_at))
            seen_angles.add(angle)

        missing = [angle for angle in self._required_angles if angle not in seen_angles]
        if missing:
            raise RegistryError(
                ERROR_MISSING_ANGLES,
                "missing angles: " + ",".join(missing),
            )

        new_id = person_id or str(uuid.uuid4())
        if not isinstance(new_id, str) or not 1 <= len(new_id) <= 64:
            raise RegistryError(ERROR_INTERNAL, "person_id invalid")
        timestamp = float(created_at if created_at is not None else self._now())
        if not math.isfinite(timestamp) or timestamp <= 0.0:
            raise RegistryError(ERROR_BAD_VALUES, "created_at must be finite positive")

        with self._lock:
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                if role == "owner" and self._conn.execute(
                        "SELECT 1 FROM person_details WHERE role='owner'").fetchone():
                    raise RegistryError("owner_exists")
                if not self._allow_duplicate_names:
                    existing = self._conn.execute(
                        "SELECT person_id FROM persons WHERE name = ?", (cleaned_name,)
                    ).fetchone()
                    if existing is not None:
                        raise RegistryError(ERROR_DUPLICATE_NAME, f"name already enrolled:{cleaned_name}")
                for _, values, _, _ in validated:
                    probe = self._conn.execute(
                        "SELECT embedding_id FROM embeddings WHERE vector = ?",
                        (pack_vector(values, dim=self._dim),),
                    ).fetchone()
                    if probe is not None:
                        raise RegistryError(ERROR_DUPLICATE_EMBEDDING, "identical vector already stored")
                self._conn.execute(
                    "INSERT INTO persons(person_id, name, created_at, updated_at) VALUES(?,?,?,?)",
                    (new_id, cleaned_name, timestamp, timestamp),
                )
                self._conn.execute("INSERT INTO person_details(person_id, relationship, role) VALUES(?,?,?)",
                                   (new_id, relationship, role))
                for angle, values, norm, captured_at in validated:
                    self._conn.execute(
                        "INSERT INTO embeddings("
                        " embedding_id, person_id, angle, model_id, dim, vector, norm, created_at"
                        ") VALUES(?,?,?,?,?,?,?,?)",
                        (
                            str(uuid.uuid4()),
                            new_id,
                            angle,
                            self._model_id,
                            self._dim,
                            pack_vector(values, dim=self._dim),
                            norm,
                            captured_at,
                        ),
                    )
                self._conn.execute("COMMIT")
            except RegistryError:
                try:
                    self._conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            except sqlite3.Error as exc:
                try:
                    self._conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise RegistryError(ERROR_DB, f"enroll failed:{type(exc).__name__}") from exc
        return new_id

    # --- matching --------------------------------------------------------

    def match(
        self,
        embedding: Any,
        *,
        cosine_threshold: float | None = None,
        margin: float | None = None,
    ) -> MatchDecision:
        """Cosine match with threshold + best/second margin gating.

        Returns ``decision='unknown'`` unless the best candidate clears
        BOTH gates.  The nearest neighbour is never forced.
        """
        threshold = self._cosine_threshold if cosine_threshold is None else float(cosine_threshold)
        margin_value = self._margin if margin is None else float(margin)
        if not math.isfinite(threshold) or not math.isfinite(margin_value):
            raise RegistryError(ERROR_BAD_VALUES, "threshold/margin must be finite")
        try:
            values, _ = validate_embedding(embedding, dim=self._dim)
        except RegistryError as exc:
            if exc.code in (ERROR_BAD_VALUES, ERROR_BAD_DIMENSION, ERROR_BAD_NORM):
                return MatchDecision(decision="unknown", reason=MATCH_REASON_BAD_QUERY)
            raise

        with self._lock:
            try:
                rows = self._conn.execute(
                    "SELECT e.person_id, p.name, e.angle, e.vector"
                    " FROM embeddings e JOIN persons p ON p.person_id = e.person_id"
                ).fetchall()
            except sqlite3.Error as exc:
                raise RegistryError(ERROR_DB, f"match read failed:{type(exc).__name__}") from exc

        if not rows:
            return MatchDecision(decision="unknown", reason=MATCH_REASON_NO_TEMPLATES)

        best_by_person: dict[str, dict[str, Any]] = {}
        for person_id, name, angle, blob in rows:
            try:
                vector = unpack_vector(blob, dim=self._dim)
            except RegistryError:
                continue
            score = cosine_similarity(values, vector)
            current = best_by_person.get(person_id)
            if current is None or score > current["score"]:
                best_by_person[person_id] = {
                    "score": score,
                    "name": name,
                    "angle": angle,
                }

        ranked = sorted(
            (
                {
                    "person_id": person_id,
                    "score": info["score"],
                    "name": info["name"],
                    "angle": info["angle"],
                }
                for person_id, info in best_by_person.items()
            ),
            key=lambda item: item["score"],
            reverse=True,
        )
        best = ranked[0]
        second = ranked[1] if len(ranked) > 1 else None
        best_score = float(best["score"])
        second_score = float(second["score"]) if second is not None else None

        if best_score < threshold:
            return MatchDecision(
                decision="unknown",
                reason=MATCH_REASON_BELOW_THRESHOLD,
                best_score=round(best_score, 6),
                second_score=round(second_score, 6) if second_score is not None else None,
            )
        if second_score is not None and (best_score - second_score) < margin_value:
            return MatchDecision(
                decision="unknown",
                reason=MATCH_REASON_AMBIGUOUS_MARGIN,
                best_score=round(best_score, 6),
                second_score=round(second_score, 6),
            )
        return MatchDecision(
            decision="match",
            reason=MATCH_REASON_MATCHED,
            person_id=best["person_id"],
            name=best["name"],
            best_score=round(best_score, 6),
            second_score=round(second_score, 6) if second_score is not None else None,
            best_angle=best["angle"],
        )

    # --- administration --------------------------------------------------

    def management_persons(self) -> list[dict[str, Any]]:
        """Console metadata only; never returns photos or embedding vectors."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT p.person_id,p.name,p.created_at,p.updated_at,"
                " COALESCE(d.relationship,'未设置'),COALESCE(d.role,'member')"
                " FROM persons p LEFT JOIN person_details d ON d.person_id=p.person_id ORDER BY p.created_at"
            ).fetchall()
            angles = self._conn.execute("SELECT person_id,angle,COUNT(*) FROM embeddings GROUP BY person_id,angle").fetchall()
        return [dict(person_id=r[0],name=r[1],created_at=r[2],updated_at=r[3],relationship=r[4],role=r[5],
            angles=[dict(angle=a,count=c) for pid,a,c in angles if pid==r[0]],
            template_count=sum(c for pid,a,c in angles if pid==r[0])) for r in rows]

    def update_person(self, person_id: str, name: str, relationship: str,
                      expected_updated_at: float) -> dict[str, Any]:
        name, relationship = validate_name(name), validate_name(relationship)
        if isinstance(expected_updated_at, bool) or not isinstance(expected_updated_at, (int,float)) or not math.isfinite(expected_updated_at):
            raise RegistryError("invalid_revision")
        with self._lock:
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                row = self._conn.execute("SELECT updated_at FROM persons WHERE person_id=?",(person_id,)).fetchone()
                if row is None: raise RegistryError(ERROR_NOT_FOUND)
                if row[0] != expected_updated_at: raise RegistryError("stale_revision")
                if not self._allow_duplicate_names and self._conn.execute(
                        "SELECT 1 FROM persons WHERE name=? AND person_id<>?",(name,person_id)).fetchone():
                    raise RegistryError(ERROR_DUPLICATE_NAME)
                role_row=self._conn.execute("SELECT role FROM person_details WHERE person_id=?",(person_id,)).fetchone()
                role=role_row[0] if role_row else 'member'
                if role=='owner': relationship='主人'
                stamp=max(float(self._now()),float(row[0])+.000001)
                self._conn.execute("UPDATE persons SET name=?,updated_at=? WHERE person_id=?",(name,stamp,person_id))
                self._conn.execute("INSERT INTO person_details(person_id,relationship,role) VALUES(?,?,?) "
                    "ON CONFLICT(person_id) DO UPDATE SET relationship=excluded.relationship",(person_id,relationship,role))
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
        return next(p for p in self.management_persons() if p['person_id']==person_id)

    def get_person(self, person_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT person_id, name, created_at, updated_at FROM persons WHERE person_id = ?",
                (person_id,),
            ).fetchone()
            if row is None:
                return None
            angles = self._conn.execute(
                "SELECT angle, created_at FROM embeddings WHERE person_id = ? ORDER BY created_at",
                (person_id,),
            ).fetchall()
        return {
            "person_id": row[0],
            "name": row[1],
            "created_at": row[2],
            "updated_at": row[3],
            "angles": [{"angle": a, "created_at": t} for a, t in angles],
        }

    def list_persons(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT person_id, name, created_at FROM persons ORDER BY created_at"
            ).fetchall()
        return [
            {"person_id": r[0], "name": r[1], "created_at": r[2]}
            for r in rows
        ]

    def count_persons(self) -> int:
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) FROM persons").fetchone()
        return int(row[0]) if row else 0

    def count_embeddings(self) -> int:
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) FROM embeddings").fetchone()
        return int(row[0]) if row else 0

    def delete_person(self, person_id: str) -> bool:
        with self._lock:
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                cur = self._conn.execute("DELETE FROM embeddings WHERE person_id = ?", (person_id,))
                cur2 = self._conn.execute("DELETE FROM persons WHERE person_id = ?", (person_id,))
                self._conn.execute("COMMIT")
                return cur2.rowcount > 0 or cur.rowcount > 0
            except sqlite3.Error as exc:
                try:
                    self._conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise RegistryError(ERROR_DB, f"delete failed:{type(exc).__name__}") from exc

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except sqlite3.Error:
                pass
