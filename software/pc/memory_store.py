"""SQLite-backed multi-level memory index store (ROBOT-PROCESSING-STAGE §3).

Three concerns in one tiny database, shared by the Laya router (§4), the
agent (§6) and the UI (§9):

* ``index_node`` — the memory index tree the router walks level by level;
* ``memory``     — recallable entries attached to tree nodes, each with an
  optional :mod:`action_model` ActionSpec (``action_json`` is NULL when a
  memory has no action — memories do NOT need actions) and an optional
  :mod:`expression_model` expression (``expression`` column, 0012a);
* ``hit_log`` / ``agent_job`` — routing audit trail and agent run history;
* ``conversation`` — recent dialogue turns (user/assistant) so the LLM and
  the agent can carry context (0012a);
* ``context_summary`` — rolling summary of the conversation OLDER than the
  recent-turns window, injected into reply prompts as background (0042a);
  always at most one row (``id = 1``);
* ``persona`` / ``persona_revision`` — the robot's persona text (0043), also
  a single row (``id = 1``) plus a revision log used for the daily
  "how many times did it improve today" cap.  A fresh database is seeded
  with :data:`DEFAULT_PERSONA` on first read.
* ``fact_scan`` — watermark of the idle implicit-fact scan (0052): the last
  conversation id already scanned for "never asked to remember, but worth
  remembering" facts; also a single row (``id = 1``).

Legacy databases: missing ``memory.expression`` columns are added
automatically on open (``PRAGMA table_info`` + ``ALTER TABLE``), so old
``memory.db`` files keep working unchanged.

Path convention: arguments are plain ``str`` and are normalized internally
(leading/trailing slashes and empty segments stripped, so ``/a/b``,
``a/b/`` and ``a//b`` are the same node); the stored form has no leading or
trailing slash, and top-level nodes have ``parent_path IS NULL``.

Concurrency: a single ``sqlite3`` connection opened with
``check_same_thread=False`` guarded by one ``threading.Lock``.  Chosen over
a connection pool because the voice assistant is low-rate (a few queries per
utterance) and a single lock gives full serializability with none of the
pool's lifecycle complexity; WAL keeps readers fast on disk.

Stdlib only (sqlite3/json/datetime/threading/os), mirroring :mod:`protocol`
and :mod:`action_model`.
"""

from __future__ import annotations

import difflib
import json
import os
import re
import sqlite3
import string
import threading
import uuid
from datetime import datetime, timedelta
from typing import Any

import action_model
import expression_model
import fact_topics

_SCHEMA = """
CREATE TABLE IF NOT EXISTS index_node (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  path TEXT NOT NULL UNIQUE,
  parent_path TEXT,
  label TEXT NOT NULL,
  description TEXT NOT NULL,
  hit_count INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS memory (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  index_path TEXT NOT NULL,
  title TEXT NOT NULL,
  keywords TEXT NOT NULL DEFAULT '',
  reply_text TEXT NOT NULL DEFAULT '',
  action_json TEXT,
  expression TEXT,
  need_agent INTEGER NOT NULL DEFAULT 0,
  notes TEXT NOT NULL DEFAULT '',
  hit_count INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS hit_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, input_text TEXT NOT NULL,
  route_path TEXT, confidence REAL, memory_id INTEGER,
  outcome TEXT NOT NULL,
  detail TEXT
);
CREATE TABLE IF NOT EXISTS agent_job (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL,
  trigger TEXT NOT NULL,
  status TEXT NOT NULL,
  summary TEXT, transcript TEXT
);
CREATE TABLE IF NOT EXISTS conversation (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT NOT NULL,
  role TEXT NOT NULL,
  text TEXT NOT NULL,
  memory_id INTEGER,
  outcome TEXT
);
CREATE INDEX IF NOT EXISTS idx_conversation_role_id ON conversation(role, id);
CREATE TABLE IF NOT EXISTS context_summary (
  id INTEGER PRIMARY KEY CHECK(id = 1),
  summary TEXT NOT NULL DEFAULT '',
  covered_until INTEGER NOT NULL DEFAULT 0,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS persona (
  id INTEGER PRIMARY KEY CHECK(id = 1),
  text TEXT NOT NULL,
  revision INTEGER NOT NULL DEFAULT 0,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS persona_revision (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  revision INTEGER NOT NULL,
  created_at TEXT NOT NULL,
  -- 0055：修订发生时的对话 id 水位线。用**对话 id** 而不是时间戳判断"上次修订后
  -- 又聊了多少轮"——时间戳只有秒级精度，同一秒内写入的轮次会被漏计（实测出现过）。
  turn_id INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS fact_scan (
  id INTEGER PRIMARY KEY CHECK(id = 1),
  scanned_until INTEGER NOT NULL DEFAULT 0,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS idle_exchange (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  round_id TEXT NOT NULL UNIQUE,
  source TEXT NOT NULL,
  completed_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS idle_progress (
  id INTEGER PRIMARY KEY CHECK(id = 1),
  processed_through INTEGER NOT NULL DEFAULT 0
);
INSERT OR IGNORE INTO idle_progress (id, processed_through) VALUES (1, 0);
CREATE INDEX IF NOT EXISTS idx_memory_index_path ON memory(index_path);
CREATE INDEX IF NOT EXISTS idx_index_node_parent ON index_node(parent_path);
"""

# 0043：种子人格文本——新库首次 get_persona() 时原样落库（一字不改），
# 之后由 idle 进化按记忆改进（约束见 pipeline 的进化 prompt）。
DEFAULT_PERSONA = (
    "你是小D，一台瓦力式履带桌面机器人。外形可爱，圆屏当前显示调试信息；"
    "两侧手臂可独立外展和上抬，头部可俯仰和左右转动，靠左右两条履带移动。"
    "性格：活泼、好奇、有点憨、爱开玩笑但不油滑；对主人亲近，喜欢被夸奖；"
    "做不到的事会老实说做不到，不装懂。"
    "说话：中文口语、短句为主，通常不超过 50 字；语气轻松可爱，偶尔带一点语气词（呀、啦、～），"
    "但不过度卖萌。可以自然聊常识、口味和审美，不假称亲口吃过或亲身经历；圆屏没有嘴只是外观，能用扬声器说话，也可以按请求唱短原创歌词。"
    "原则：不编造没发生过的事；不承诺身体做不到的动作；用户个人事实没查到时自然说明。"
)

INDEX_PATCH_FIELDS = frozenset({"label", "description"})
MEMORY_PATCH_FIELDS = frozenset(
    {"title", "keywords", "reply_text", "action", "expression", "need_agent", "notes"}
)
AGENT_JOB_FINISHED = frozenset({"done", "failed"})
CONVERSATION_ROLES = frozenset({"user", "assistant"})


def _now() -> str:
    """ISO8601 local-time string used for every timestamp column."""
    return datetime.now().isoformat(timespec="seconds")


def normalize_path(path: str) -> str:
    """Normalize an index path; ``""`` means the (virtual) root."""
    if not isinstance(path, str):
        raise ValueError(f"path must be a str, got {type(path).__name__}")
    segments = [seg for seg in path.strip().split("/") if seg]
    return "/".join(segments)


# --- 0024：文本归一化与相似度（记忆查重/合并用，stdlib only） ------------------

# ASCII 标点（string.punctuation）+ 常用中文全角标点
_PUNCT_RE = re.compile(
    "[" + re.escape(string.punctuation) + "，。！？；：、""''（）《》【】—…·～]"
)
_WS_RE = re.compile(r"\s+")


def normalize_text(text: Any) -> str:
    """归一化文本用于相似度比较：去标点（替换为空格）、压缩连续空白、去首尾、小写。"""
    if not isinstance(text, str):
        return ""
    return _WS_RE.sub(" ", _PUNCT_RE.sub(" ", text)).strip().lower()


def similarity(a: Any, b: Any) -> float:
    """归一化后的相似度（difflib.SequenceMatcher.ratio，0..1）；任一为空 → 0.0。"""
    left, right = normalize_text(a), normalize_text(b)
    if not left or not right:
        return 0.0
    return difflib.SequenceMatcher(None, left, right).ratio()


# 0037：确定性记忆匹配的归一化——去全部空白（含内部）、去标点、转小写。
_EXACT_PUNCT_TABLE = str.maketrans(
    "", "",
    string.punctuation + "，。！？；：、“”‘’（）《》【】—…·～",
)


def _normalize_exact(text: Any) -> str:
    if not isinstance(text, str):
        return ""
    return "".join(_PUNCT_RE.sub(" ", text).split()).lower()


# 0045：宽松匹配排除的停用 2 字组——代词/指代/时间类高频组，输入与 keyword 只共享
# 这些组不构成语义证据（验收例：「我的猫叫什么」不得命中 keywords 含「我的生日」的记忆）。
_STOP_BIGRAMS = frozenset({
    "我的", "你的", "他的", "这是", "那是", "什么", "怎么", "可以",
    "帮我", "记住", "一下", "现在", "今天", "明天", "知道", "告诉",
})

# 0045：参与宽松匹配的 keyword 最小长度。设计简报写的是 ≥3，但 len=3 的 keyword
# （如「往前走」）会在确定性层抢走既有三层召回用例的输入（「往前挪一点」与
# 「往前走」共享非停用 bigram「往前」，原断言走语义召回/MISS），破坏受保护用例
# （tests/test_pipeline.py::TestSemanticRecall，简报明令不许改）。短核心词（生日/猫/
# 颜色）由 prompt 引导写出、走「完整包含」精确匹配；宽松规则定位为「模型只写了
# 长短语」时的确定性兜底，故收紧到 ≥4。全部验收例（我的生日/3月5日，均 4 字）不受影响。
_LOOSE_KEYWORD_MIN_LEN = 4

def _fact_slot(text: Any) -> str | None:
    return fact_topics.topic_for_text(text)


def _nonstop_bigram_overlap(left: str, right: str) -> int:
    """两段**已归一化**文本的共享 2 字组个数（排除 :data:`_STOP_BIGRAMS`）。"""
    if len(left) < 2 or len(right) < 2:
        return 0
    left_grams = {left[i:i + 2] for i in range(len(left) - 1)}
    right_grams = {right[i:i + 2] for i in range(len(right) - 1)}
    return len((left_grams & right_grams) - _STOP_BIGRAMS)


def _parent_of(path: str) -> str | None:
    parent = path.rsplit("/", 1)[0] if "/" in path else ""
    return parent or None


def _dump_action(action: dict[str, Any]) -> str:
    return json.dumps(action, separators=(",", ":"), ensure_ascii=False)


def _load_action(raw: str | None) -> dict[str, Any] | None:
    if raw is None or raw == "":
        return None
    return json.loads(raw)


def _dump_expression(expression: dict[str, Any]) -> str:
    return _dump_action(expression)


def _load_expression(raw: str | None) -> dict[str, Any] | None:
    return _load_action(raw)


class MemoryStore:
    """SQLite store for the memory index tree, memories, logs and agent jobs."""

    def __init__(self, db_path: str = "memory.db") -> None:
        parent = os.path.dirname(db_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        self.db_path = db_path
        self._conversation_source_identity = (
            f"memory:{uuid.uuid4().hex}" if db_path == ":memory:"
            else os.path.realpath(os.path.abspath(db_path))
        )
        self._lock = threading.Lock()
        self._closed = False
        # check_same_thread=False: one shared connection + self._lock (see
        # class docstring for why this beats a connection pool here).
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.executescript(_SCHEMA)
            self._migrate_memory_expression()
            self._conn.commit()

    def _migrate_memory_expression(self) -> None:
        """老库兼容：memory 表缺 expression 列时自动补列，老 db.sqlite 打开不报错。"""
        columns = {row["name"] for row in self._conn.execute("PRAGMA table_info(memory)").fetchall()}
        if "expression" not in columns:
            self._conn.execute("ALTER TABLE memory ADD COLUMN expression TEXT")

    # --- lifecycle -------------------------------------------------------

    @property
    def closed(self) -> bool:
        return self._closed

    def close(self) -> None:
        with self._lock:
            if not self._closed:
                self._conn.close()
                self._closed = True

    def __enter__(self) -> "MemoryStore":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        self.close()
        return False

    def _check_open(self) -> None:
        if self._closed:
            raise ValueError("MemoryStore is closed")

    # --- index tree ------------------------------------------------------

    def create_index(self, path: str, label: str, description: str, parent_path: str | None = None) -> str:
        """Create one index node; its parent must already exist (use
        :meth:`ensure_path` to create several levels at once)."""
        self._check_open()
        node_path = normalize_path(path)
        if not node_path:
            raise ValueError("index path must be a non-empty string")
        if not isinstance(label, str) or not label.strip():
            raise ValueError("label must be a non-empty string")
        if not isinstance(description, str):
            raise ValueError("description must be a string")
        derived_parent = _parent_of(node_path)
        if parent_path is not None and normalize_path(parent_path) != (derived_parent or ""):
            raise ValueError(
                f"parent_path {parent_path!r} does not match derived parent {derived_parent!r}"
            )
        with self._lock:
            if self._conn.execute(
                "SELECT 1 FROM index_node WHERE path = ?", (node_path,)
            ).fetchone():
                raise ValueError(f"index node already exists: {node_path!r}")
            if derived_parent and not self._conn.execute(
                "SELECT 1 FROM index_node WHERE path = ?", (derived_parent,)
            ).fetchone():
                raise ValueError(f"parent index node does not exist: {derived_parent!r}")
            now = _now()
            self._conn.execute(
                "INSERT INTO index_node (path, parent_path, label, description, hit_count,"
                " created_at, updated_at) VALUES (?, ?, ?, ?, 0, ?, ?)",
                (node_path, derived_parent, label, description, now, now),
            )
            self._conn.commit()
        return node_path

    def ensure_path(self, paths: str | list[str] | tuple[str, ...], description: str | None = None) -> str:
        """Create every missing level along ``paths`` ("a/b/c" or segments)
        and return the leaf path.  Existing nodes are left untouched; the
        leaf gets ``description`` when it is created."""
        self._check_open()
        if isinstance(paths, str):
            segments = [seg for seg in paths.split("/") if seg]
        elif isinstance(paths, (list, tuple)):
            segments = []
            for part in paths:
                segments.extend(seg for seg in str(part).split("/") if seg)
        else:
            raise ValueError(f"paths must be str or a list of str, got {type(paths).__name__}")
        if not segments:
            raise ValueError("paths must contain at least one non-empty segment")
        current = ""
        with self._lock:
            for i, seg in enumerate(segments):
                parent = current or None
                current = seg if not current else f"{current}/{seg}"
                exists = self._conn.execute(
                    "SELECT 1 FROM index_node WHERE path = ?", (current,)
                ).fetchone()
                if not exists:
                    now = _now()
                    self._conn.execute(
                        "INSERT INTO index_node (path, parent_path, label, description,"
                        " hit_count, created_at, updated_at) VALUES (?, ?, ?, ?, 0, ?, ?)",
                        (
                            current,
                            parent,
                            seg,
                            description if description is not None and i == len(segments) - 1 else "",
                            now,
                            now,
                        ),
                    )
            self._conn.commit()
        return current

    def get_index(self, path: str) -> dict[str, Any] | None:
        self._check_open()
        node_path = normalize_path(path)
        if not node_path:
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM index_node WHERE path = ?", (node_path,)
            ).fetchone()
        return _row_to_dict(row)

    def list_children(self, parent_path: str | None = None) -> list[dict[str, Any]]:
        """Children of ``parent_path``; ``None`` lists top-level (root) nodes."""
        self._check_open()
        with self._lock:
            if parent_path is None:
                rows = self._conn.execute(
                    "SELECT * FROM index_node WHERE parent_path IS NULL ORDER BY path"
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM index_node WHERE parent_path = ? ORDER BY path",
                    (normalize_path(parent_path),),
                ).fetchall()
        return [_row_to_dict(row) for row in rows]

    def update_index(self, path: str, **patch: Any) -> dict[str, Any]:
        """Update an index node; only ``label`` / ``description`` allowed."""
        self._check_open()
        if not patch:
            raise ValueError("patch is empty")
        unknown = set(patch) - INDEX_PATCH_FIELDS
        if unknown:
            raise ValueError(f"fields not allowed on index_node: {sorted(unknown)}")
        if "label" in patch and (not isinstance(patch["label"], str) or not patch["label"].strip()):
            raise ValueError("label must be a non-empty string")
        if "description" in patch and not isinstance(patch["description"], str):
            raise ValueError("description must be a string")
        node_path = normalize_path(path)
        if not node_path:
            raise ValueError("index path must be a non-empty string")
        with self._lock:
            cur = self._conn.execute(
                "UPDATE index_node SET label = COALESCE(?, label),"
                " description = COALESCE(?, description), updated_at = ? WHERE path = ?",
                (
                    patch.get("label"),
                    patch.get("description"),
                    _now(),
                    node_path,
                ),
            )
            if cur.rowcount == 0:
                raise ValueError(f"index node does not exist: {node_path!r}")
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM index_node WHERE path = ?", (node_path,)
            ).fetchone()
        return _row_to_dict(row)

    def delete_index(self, path: str, cascade: bool = True) -> int:
        """Delete a node (and with ``cascade=True`` its whole subtree plus
        every memory attached to deleted nodes).  Returns deleted node count."""
        self._check_open()
        node_path = normalize_path(path)
        if not node_path:
            raise ValueError("index path must be a non-empty string")
        with self._lock:
            node = self._conn.execute(
                "SELECT path FROM index_node WHERE path = ?", (node_path,)
            ).fetchone()
            if not node:
                raise ValueError(f"index node does not exist: {node_path!r}")
            subtree = [
                row["path"]
                for row in self._conn.execute(
                    "SELECT path FROM index_node WHERE path = ? OR path LIKE ? ESCAPE '\\'",
                    (node_path, _like_prefix(node_path)),
                ).fetchall()
            ]
            if not cascade and len(subtree) > 1:
                raise ValueError(
                    f"index node {node_path!r} has children; pass cascade=True to delete them"
                )
            self._conn.executemany(
                "DELETE FROM memory WHERE index_path = ?", [(p,) for p in subtree]
            )
            self._conn.executemany(
                "DELETE FROM index_node WHERE path = ?", [(p,) for p in subtree]
            )
            self._conn.commit()
        return len(subtree)

    def tree(self) -> dict[str, Any]:
        """Nested dict ``{"path","label","description","children":[...],
        "memory_count":n}``.  ``memory_count`` is the number of memories
        attached DIRECTLY to a node; the virtual root (``path: ""``) carries
        the total number of memories."""
        self._check_open()
        with self._lock:
            nodes = [
                _row_to_dict(row)
                for row in self._conn.execute("SELECT * FROM index_node ORDER BY path").fetchall()
            ]
            counts = {
                row["index_path"]: row["n"]
                for row in self._conn.execute(
                    "SELECT index_path, COUNT(*) AS n FROM memory GROUP BY index_path"
                ).fetchall()
            }
            total = self._conn.execute("SELECT COUNT(*) AS n FROM memory").fetchone()["n"]
        by_path: dict[str, dict[str, Any]] = {}
        for node in nodes:
            by_path[node["path"]] = {
                "path": node["path"],
                "label": node["label"],
                "description": node["description"],
                "children": [],
                "memory_count": counts.get(node["path"], 0),
            }
        roots: list[dict[str, Any]] = []
        for node in nodes:
            built = by_path[node["path"]]
            parent = by_path.get(node["parent_path"]) if node["parent_path"] else None
            if parent is not None:
                parent["children"].append(built)
            else:  # top-level or orphaned parent
                roots.append(built)
        return {
            "path": "",
            "label": "",
            "description": "",
            "children": roots,
            "memory_count": total,
        }

    def touch_index(self, path: str) -> int:
        """Increment the node's hit_count and return the new value."""
        self._check_open()
        node_path = normalize_path(path)
        if not node_path:
            raise ValueError("index path must be a non-empty string")
        with self._lock:
            cur = self._conn.execute(
                "UPDATE index_node SET hit_count = hit_count + 1, updated_at = ? WHERE path = ?",
                (_now(), node_path),
            )
            if cur.rowcount == 0:
                raise ValueError(f"index node does not exist: {node_path!r}")
            self._conn.commit()
            row = self._conn.execute(
                "SELECT hit_count FROM index_node WHERE path = ?", (node_path,)
            ).fetchone()
        return int(row["hit_count"])

    def all_paths(self) -> list[str]:
        self._check_open()
        with self._lock:
            rows = self._conn.execute("SELECT path FROM index_node ORDER BY path").fetchall()
        return [row["path"] for row in rows]

    # --- memories --------------------------------------------------------

    def create_memory(
        self,
        index_path: str,
        title: str,
        keywords: str = "",
        reply_text: str = "",
        action: dict[str, Any] | None = None,
        need_agent: int | bool = 0,
        notes: str = "",
        expression: dict[str, Any] | None = None,
    ) -> int:
        """Attach a memory to an existing index node; returns its id.

        ``action`` may be ``None`` (memories do not need actions); a non-None
        action must pass :func:`action_model.validate_action` or ``ValueError``
        is raised with the validation errors in the message.  ``expression``
        works the same way against :mod:`expression_model` (NULL = no face)."""
        self._check_open()
        node_path = normalize_path(index_path)
        if not node_path:
            raise ValueError("index_path must be a non-empty string")
        if not isinstance(title, str) or not title.strip():
            raise ValueError("title must be a non-empty string")
        action_json: str | None = None
        if action is not None:
            errors = action_model.validate_action(action)
            if errors:
                raise ValueError("invalid action spec: " + "; ".join(errors))
            action_json = _dump_action(action)
        expression_json: str | None = None
        if expression is not None:
            errors = expression_model.validate_expression(expression)
            if errors:
                raise ValueError("invalid expression spec: " + "; ".join(errors))
            expression_json = _dump_expression(expression)
        with self._lock:
            if not self._conn.execute(
                "SELECT 1 FROM index_node WHERE path = ?", (node_path,)
            ).fetchone():
                raise ValueError(f"index_path does not exist: {node_path!r}")
            now = _now()
            cur = self._conn.execute(
                "INSERT INTO memory (index_path, title, keywords, reply_text, action_json,"
                " expression, need_agent, notes, hit_count, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)",
                (
                    node_path,
                    title,
                    keywords if isinstance(keywords, str) else "",
                    reply_text if isinstance(reply_text, str) else "",
                    action_json,
                    expression_json,
                    int(bool(need_agent)),
                    notes if isinstance(notes, str) else "",
                    now,
                    now,
                ),
            )
            self._conn.commit()
        return int(cur.lastrowid)

    def get_memory(self, mid: int) -> dict[str, Any] | None:
        """Fetch one memory; ``action_json`` is deserialized to ``action``."""
        self._check_open()
        with self._lock:
            row = self._conn.execute("SELECT * FROM memory WHERE id = ?", (mid,)).fetchone()
        return _memory_row(row)

    def find_memories(self, index_path: str, include_descendants: bool = False) -> list[dict[str, Any]]:
        self._check_open()
        node_path = normalize_path(index_path)
        if not node_path:
            raise ValueError("index_path must be a non-empty string")
        with self._lock:
            if include_descendants:
                rows = self._conn.execute(
                    "SELECT * FROM memory WHERE index_path = ? OR index_path LIKE ? ESCAPE '\\'"
                    " ORDER BY id",
                    (node_path, _like_prefix(node_path)),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM memory WHERE index_path = ? ORDER BY id", (node_path,)
                ).fetchall()
        return [_memory_row(row) for row in rows]

    def search_memories(self, query: str, limit: int = 20) -> list[dict[str, Any]]:
        """Substring (LIKE) search over title/keywords/notes/reply_text,
        best-used (hit_count DESC) first."""
        self._check_open()
        if not isinstance(query, str) or not query:
            raise ValueError("query must be a non-empty string")
        pattern = "%" + _like_escape(query) + "%"
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM memory WHERE title LIKE ? ESCAPE '\\'"
                " OR keywords LIKE ? ESCAPE '\\'"
                " OR notes LIKE ? ESCAPE '\\'"
                " OR reply_text LIKE ? ESCAPE '\\'"
                " ORDER BY hit_count DESC, id DESC LIMIT ?",
                (pattern, pattern, pattern, pattern, int(limit)),
            ).fetchall()
        return [_memory_row(row) for row in rows]

    def list_memories(self, limit: int = 30) -> list[dict[str, Any]]:
        """All memories, best-used first (hit_count DESC, id DESC), capped at
        ``limit`` — feeds the persona-evolution digest (0043,最多 30 条)."""
        self._check_open()
        limit = max(0, int(limit))
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM memory ORDER BY hit_count DESC, id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [_memory_row(row) for row in rows]

    def find_similar_memories(
        self,
        text: str,
        *,
        index_path: str | None = None,
        threshold: float = 0.75,
        limit: int = 10,
        exclude_id: int | None = None,
    ) -> list[dict[str, Any]]:
        """0024：查重——找与 ``text`` 相似的记忆，比较每条的 ``title`` 与
        ``reply_text``，取两者相似度的较大值。``index_path`` 给了就只在该节点
        （含子孙）下找，为 None 全库找；只返回 score >= threshold 的候选，
        按 score 降序、截断 limit；返回 ``[{"memory": {...}, "score": float}]``。
        纯读操作。"""
        self._check_open()
        node_path = None
        if index_path is not None:
            node_path = normalize_path(index_path)
            if not node_path:
                raise ValueError("index_path must be a non-empty string")
        with self._lock:
            if node_path is not None:
                rows = self._conn.execute(
                    "SELECT * FROM memory WHERE index_path = ? OR index_path LIKE ? ESCAPE '\\'"
                    " ORDER BY id",
                    (node_path, _like_prefix(node_path)),
                ).fetchall()
            else:
                rows = self._conn.execute("SELECT * FROM memory ORDER BY id").fetchall()
        cut = float(threshold)
        results: list[dict[str, Any]] = []
        for row in rows:
            data = _memory_row(row)
            if exclude_id is not None and data["id"] == exclude_id:
                continue
            score = max(
                similarity(text, data.get("title") or ""),
                similarity(text, data.get("reply_text") or ""),
            )
            if score >= cut:
                results.append({"memory": data, "score": score})
        results.sort(key=lambda item: item["score"], reverse=True)
        return results[: max(0, int(limit))]

    def match_memory_exact(self, text: Any, *, min_len: int = 2) -> dict[str, Any] | None:
        """0037：确定性记忆匹配（概率路由之前跑的纯读查询）。

        归一化（去全部空白/标点、转小写）后对每条记忆算匹配分：
          - keywords 任一条（归一化后长度 >= min_len）是输入的子串 → 候选，
            分 = 该 keyword 的长度；
          - title 与输入完全相等 / 输入包含 title / title 包含输入
            （title 长度 >= min_len）→ 候选，分 = title 长度；
          - 0045 宽松兜底：keyword（归一化后长度 >= _LOOSE_KEYWORD_MIN_LEN，
            且未被完整包含）与输入有 >= 1 个非停用共享 2 字组（见
            _STOP_BIGRAMS）→ 候选，分 = 共享组数 × 2（低于「完整包含」分，
            精确匹配优先）；此时 matched 是触发命中的 keyword 本身（不是
            输入的子串），source 仍为 "keyword"。
        一条记忆取最高分；全库取最高分，同分按 id 升序取第一条（稳定）。
        返回 ``{"memory", "score", "matched", "source"}``（source 为
        "keyword" 或 "title"）；无匹配或任何内部异常 → None。不写库。"""
        try:
            normalized_input = _normalize_exact(text)
            if not normalized_input:
                return None
            min_len = max(1, int(min_len))
            query_slot = _fact_slot(text)
            with self._lock:
                rows = self._conn.execute("SELECT * FROM memory ORDER BY id").fetchall()
            best: dict[str, Any] | None = None
            best_rank: tuple[int, int, int, int] | None = None
            for row in rows:
                memory = _memory_row(row)
                top_score = 0
                tier = 0  # full keyword/title containment (2) always beats loose overlap (1)
                matched = ""
                source = ""
                memory_slot = _fact_slot(" ".join(str(memory.get(key) or "") for key in
                                                   ("index_path", "title", "keywords")))
                if query_slot and memory_slot and memory_slot != query_slot:
                    continue
                keywords_raw = memory.get("keywords")
                if isinstance(keywords_raw, str):
                    for keyword in keywords_raw.split(","):
                        normalized_keyword = _normalize_exact(keyword)
                        if len(normalized_keyword) >= min_len and normalized_keyword in normalized_input:
                            if tier < 2 or len(normalized_keyword) > top_score:
                                top_score = len(normalized_keyword)
                                tier = 2
                                matched = normalized_keyword
                                source = "keyword"
                        elif (len(normalized_keyword) >= _LOOSE_KEYWORD_MIN_LEN
                              and tier < 2):
                            # 0045：宽松兜底——模型没写短核心词、只写了长短语时，
                            # 按共享非停用 2 字组命中（分 ×2，低于完整包含分）。
                            overlap = _nonstop_bigram_overlap(normalized_input, normalized_keyword)
                            if overlap and overlap * 2 > top_score:
                                top_score = overlap * 2
                                tier = 1
                                matched = normalized_keyword
                                source = "keyword"
                normalized_title = _normalize_exact(memory.get("title"))
                if len(normalized_title) >= min_len and (
                    normalized_title == normalized_input
                    or normalized_title in normalized_input
                    or normalized_input in normalized_title
                ):
                    # A long descriptive title must not get an inflated score
                    # merely because it contains a short query.
                    title_score = min(len(normalized_title), len(normalized_input))
                    if tier < 2 or title_score > top_score:
                        top_score = title_score
                        tier = 2
                        matched = normalized_title
                        source = "title"
                if top_score > 0:
                    same_fact_slot = int(bool(query_slot and memory_slot == query_slot))
                    # For the same factual slot, later inserted facts supersede
                    # earlier ones. hit_count/updated_at are deliberately not
                    # used because recall touches must not make stale values win.
                    freshness = int(memory.get("id") or 0) if same_fact_slot else 0
                    stable_id = -int(memory.get("id") or 0)
                    rank = (tier, freshness, top_score, stable_id)
                    if best_rank is None or rank > best_rank:
                        best_rank = rank
                        best = {"memory": memory, "score": top_score, "matched": matched, "source": source}
            return best
        except Exception:  # noqa: BLE001 - 纯查询绝不抛
            return None

    def merge_memories(self, keep_id: Any, merge_ids: Any) -> dict[str, Any]:
        """0024：把 ``merge_ids`` 的记忆并入 ``keep_id`` 后删除被合并条目。

        合并语义：``hit_count`` 求和；``keywords`` 并集（逗号分隔、去重、保持
        首见顺序）；keep 的 ``reply_text`` / ``notes`` / ``action`` / ``expression``
        为空时用被合并条目里**第一个非空值**补上；
        ``hit_log`` 里指向被合并 id 的记录改指向 keep。非法输入（id 不存在、
        keep_id 出现在 merge_ids 里、类型不对）抛 ``ValueError``。
        返回 ``{"kept", "merged", "hit_count", "keywords"}``。"""
        self._check_open()
        try:
            keep_int = int(keep_id)
        except (TypeError, ValueError):
            raise ValueError(f"keep_id must be an integer, got {keep_id!r}") from None
        if isinstance(merge_ids, (str, bytes)) or not isinstance(merge_ids, (list, tuple)):
            raise ValueError("merge_ids must be a list of memory ids")
        merge_ints: list[int] = []
        for mid in merge_ids:
            try:
                merge_ints.append(int(mid))
            except (TypeError, ValueError):
                raise ValueError(f"merge id must be an integer, got {mid!r}") from None
        if keep_int in merge_ints:
            raise ValueError(f"keep_id {keep_int} must not appear in merge_ids")
        with self._lock:
            keep_row = self._conn.execute("SELECT * FROM memory WHERE id = ?", (keep_int,)).fetchone()
            if keep_row is None:
                raise ValueError(f"memory does not exist: id={keep_int}")
            merged_rows: list[sqlite3.Row] = []
            for mid in merge_ints:
                row = self._conn.execute("SELECT * FROM memory WHERE id = ?", (mid,)).fetchone()
                if row is None:
                    raise ValueError(f"memory does not exist: id={mid}")
                merged_rows.append(row)

            total_hits = int(keep_row["hit_count"] or 0) + sum(
                int(row["hit_count"] or 0) for row in merged_rows
            )
            keywords: list[str] = []
            for row in (keep_row, *merged_rows):
                for kw in str(row["keywords"] or "").split(","):
                    kw = kw.strip()
                    if kw and kw not in keywords:
                        keywords.append(kw)

            patch: dict[str, Any] = {"hit_count": total_hits, "keywords": ",".join(keywords)}
            if not str(keep_row["reply_text"] or "").strip():
                for row in merged_rows:
                    if str(row["reply_text"] or "").strip():
                        patch["reply_text"] = row["reply_text"]
                        break
            if not str(keep_row["notes"] or "").strip():
                for row in merged_rows:
                    if str(row["notes"] or "").strip():
                        patch["notes"] = row["notes"]
                        break
            if keep_row["action_json"] is None:
                for row in merged_rows:
                    if row["action_json"] is not None:
                        patch["action_json"] = row["action_json"]
                        break
            if keep_row["expression"] is None:
                for row in merged_rows:
                    if row["expression"] is not None:
                        patch["expression"] = row["expression"]
                        break

            assignments = ", ".join(f"{col} = ?" for col in patch)
            self._conn.execute(
                f"UPDATE memory SET {assignments}, updated_at = ? WHERE id = ?",
                (*patch.values(), _now(), keep_int),
            )
            self._conn.executemany(
                "UPDATE hit_log SET memory_id = ? WHERE memory_id = ?",
                [(keep_int, mid) for mid in merge_ints],
            )
            self._conn.executemany(
                "DELETE FROM memory WHERE id = ?", [(mid,) for mid in merge_ints]
            )
            self._conn.commit()
        return {
            "kept": keep_int,
            "merged": merge_ints,
            "hit_count": total_hits,
            "keywords": ",".join(keywords),
        }

    def update_memory(self, mid: int, **patch: Any) -> dict[str, Any]:
        """Update allowed fields (title/keywords/reply_text/action/expression/
        need_agent/notes).  ``action=None``/``expression=None``
        clear the respective column."""
        self._check_open()
        if not patch:
            raise ValueError("patch is empty")
        unknown = set(patch) - MEMORY_PATCH_FIELDS
        if unknown:
            raise ValueError(f"fields not allowed on memory: {sorted(unknown)}")
        if "title" in patch and (not isinstance(patch["title"], str) or not patch["title"].strip()):
            raise ValueError("title must be a non-empty string")
        for field in ("keywords", "reply_text", "notes"):
            if field in patch and not isinstance(patch[field], str):
                raise ValueError(f"{field} must be a string (columns are NOT NULL)")
        if "need_agent" in patch:
            patch["need_agent"] = int(bool(patch["need_agent"]))
        action_json: str | None
        if "action" in patch:
            action = patch["action"]
            if action is None:
                action_json = None
            else:
                errors = action_model.validate_action(action)
                if errors:
                    raise ValueError("invalid action spec: " + "; ".join(errors))
                action_json = _dump_action(action)
            patch["action_json"] = action_json
            del patch["action"]
        if "expression" in patch:
            expression = patch["expression"]
            if expression is None:
                # None 表示清空表情。注意：列名是 expression（不像 action 那列叫 action_json），
                # 所以这里必须写回 patch["expression"]，否则 SQL 会拼出不存在的列。
                patch["expression"] = None
            else:
                errors = expression_model.validate_expression(expression)
                if errors:
                    raise ValueError("invalid expression spec: " + "; ".join(errors))
                patch["expression"] = _dump_expression(expression)
        with self._lock:
            if not self._conn.execute("SELECT 1 FROM memory WHERE id = ?", (mid,)).fetchone():
                raise ValueError(f"memory does not exist: id={mid}")
            assignments = ", ".join(f"{field} = ?" for field in patch)
            self._conn.execute(
                f"UPDATE memory SET {assignments}, updated_at = ? WHERE id = ?",
                (*patch.values(), _now(), mid),
            )
            self._conn.commit()
            row = self._conn.execute("SELECT * FROM memory WHERE id = ?", (mid,)).fetchone()
        return _memory_row(row)

    def delete_memory(self, mid: int) -> None:
        self._check_open()
        with self._lock:
            cur = self._conn.execute("DELETE FROM memory WHERE id = ?", (mid,))
            self._conn.commit()
        if cur.rowcount == 0:
            raise ValueError(f"memory does not exist: id={mid}")

    def touch_memory(self, mid: int) -> int:
        """Increment hit_count and return the new value."""
        self._check_open()
        with self._lock:
            cur = self._conn.execute(
                "UPDATE memory SET hit_count = hit_count + 1, updated_at = ? WHERE id = ?",
                (_now(), mid),
            )
            if cur.rowcount == 0:
                raise ValueError(f"memory does not exist: id={mid}")
            self._conn.commit()
            row = self._conn.execute("SELECT hit_count FROM memory WHERE id = ?", (mid,)).fetchone()
        return int(row["hit_count"])

    # --- hit log & agent jobs ---------------------------------------------

    def log_hit(
        self,
        input_text: str,
        route_path: str | None = None,
        confidence: float | None = None,
        memory_id: int | None = None,
        outcome: str = "hit",
        detail: str | None = None,
    ) -> int:
        """Append one routing audit row; returns its id."""
        self._check_open()
        if not isinstance(input_text, str) or not input_text:
            raise ValueError("input_text must be a non-empty string")
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO hit_log (ts, input_text, route_path, confidence, memory_id,"
                " outcome, detail) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    _now(),
                    input_text,
                    normalize_path(route_path) if route_path else None,
                    confidence,
                    memory_id,
                    outcome,
                    detail,
                ),
            )
            self._conn.commit()
        return int(cur.lastrowid)

    def recent_hits(self, limit: int = 50) -> list[dict[str, Any]]:
        self._check_open()
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM hit_log ORDER BY id DESC LIMIT ?", (int(limit),)
            ).fetchall()
        return [_row_to_dict(row) for row in rows]

    def start_agent_job(self, trigger: str) -> int:
        """Open an agent job (status ``running``); returns its id."""
        self._check_open()
        if not isinstance(trigger, str) or not trigger:
            raise ValueError("trigger must be a non-empty string")
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO agent_job (ts, trigger, status, summary, transcript)"
                " VALUES (?, ?, 'running', NULL, NULL)",
                (_now(), trigger),
            )
            self._conn.commit()
        return int(cur.lastrowid)

    def finish_agent_job(self, job_id: int, status: str, summary: str = "", transcript: str = "") -> None:
        self._check_open()
        if status not in AGENT_JOB_FINISHED:
            raise ValueError(f"status must be one of {sorted(AGENT_JOB_FINISHED)}, got {status!r}")
        with self._lock:
            cur = self._conn.execute(
                "UPDATE agent_job SET status = ?, summary = ?, transcript = ? WHERE id = ?",
                (status, summary, transcript, job_id),
            )
            self._conn.commit()
        if cur.rowcount == 0:
            raise ValueError(f"agent job does not exist: id={job_id}")

    def reap_stale_agent_jobs(self, older_than_sec: int = 600) -> int:
        """0050：把卡在 running 的僵死任务标记为 failed，返回处理条数。

        背景（实测）：agent 在线程里崩掉时可能来不及调用 finish_agent_job，
        任务会永远停在 running；而任何"等待空闲"的消费者（UI 的最近任务列表、
        外部脚本）都会被它永久挡住——实测有一个僵死任务让后续每一轮都白等满超时。

        只处理 ts 早于 now - older_than_sec 的 running 任务；正在正常跑的任务
        不会被误伤。任何异常都返回 0，绝不影响调用方。
        """
        try:
            self._check_open()  # 必须放在 try 内：契约是"绝不抛"，库已关也返回 0
            cutoff = (
                datetime.now() - timedelta(seconds=max(1, int(older_than_sec)))
            ).isoformat(timespec="seconds")
            with self._lock:
                cur = self._conn.execute(
                    "UPDATE agent_job SET status = ?, summary = ? "
                    "WHERE status = ? AND ts < ?",
                    ("failed", "stale: 超过时限仍为 running，已回收", "running", cutoff),
                )
                self._conn.commit()
            return int(cur.rowcount or 0)
        except Exception:  # noqa: BLE001 - 回收失败绝不影响调用方
            return 0

    def _ensure_persona_turn_id_column(self) -> None:
        """0055：老库迁移——persona_revision 缺少 turn_id 列时自动补上（幂等、自愈）。"""
        try:
            cols = [r[1] for r in self._conn.execute("PRAGMA table_info(persona_revision)")]
            if "turn_id" not in cols:
                self._conn.execute(
                    "ALTER TABLE persona_revision ADD COLUMN turn_id INTEGER NOT NULL DEFAULT 0"
                )
                self._conn.commit()
        except Exception:  # noqa: BLE001 - 迁移失败不影响主流程
            pass

    def _max_turn_id(self) -> int:
        """当前最大对话 id（无则 0）。"""
        try:
            row = self._conn.execute("SELECT COALESCE(MAX(id), 0) FROM conversation").fetchone()
            return int(row[0]) if row else 0
        except Exception:  # noqa: BLE001
            return 0

    def turns_since_last_persona_revision(self) -> int:
        """0055：自上次人格修订以来累计的**对话轮数**（从未修订过则算全部）。

        用户要求人格进化改为"累计 200 轮后触发"（原为"30 分钟无对话"）。
        **按对话 id 水位线判断，不用时间戳**——时间戳只有秒级精度，修订后同一秒内
        写入的轮次会被漏计（实测：修订后又聊 199 轮，按时间戳算出来仍是 0）。
        任何异常返回 0（调用方据此跳过本次进化，安全）。
        """
        self._check_open()
        try:
            self._ensure_persona_turn_id_column()
            row = self._conn.execute(
                "SELECT turn_id FROM persona_revision ORDER BY id DESC LIMIT 1"
            ).fetchone()
            since = int(row[0]) if row and row[0] is not None else 0
            cur = self._conn.execute(
                "SELECT COUNT(*) FROM conversation WHERE id > ?", (since,)
            )
            found = cur.fetchone()
            return int(found[0]) if found else 0
        except Exception:  # noqa: BLE001 - 统计失败当作不足阈值
            return 0

    def record_idle_exchange(self, round_id: str, source: str) -> dict[str, int | bool]:
        """Idempotently add one successfully completed user/assistant exchange.

        This ledger intentionally starts empty on migration; it never infers
        exchanges from historical conversation rows.
        """
        self._check_open()
        if not isinstance(round_id, str) or not round_id.strip() or len(round_id) > 128:
            raise ValueError("round_id must be a non-empty string of at most 128 characters")
        if source not in ("text", "voice"):
            raise ValueError("source must be text or voice")
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                prior = self._conn.execute(
                    "SELECT seq FROM idle_exchange WHERE round_id = ?", (round_id,)
                ).fetchone()
                inserted = prior is None
                if inserted:
                    self._conn.execute(
                        "INSERT INTO idle_exchange (round_id, source, completed_at) VALUES (?, ?, ?)",
                        (round_id, source, _now()),
                    )
                seq_row = self._conn.execute(
                    "SELECT seq FROM idle_exchange WHERE round_id = ?", (round_id,)
                ).fetchone()
                progress = self._conn.execute(
                    "SELECT processed_through FROM idle_progress WHERE id = 1"
                ).fetchone()
                pending = self._conn.execute(
                    "SELECT COUNT(*) FROM idle_exchange WHERE seq > ?",
                    (int(progress[0]) if progress else 0,),
                ).fetchone()
                maximum = self._conn.execute(
                    "SELECT COALESCE(MAX(seq), 0) FROM idle_exchange"
                ).fetchone()
                self._conn.commit()
            except BaseException:
                self._conn.rollback()
                raise
        return {"inserted": inserted, "seq": int(seq_row[0]),
                "pending_count": int(pending[0]), "max_seq": int(maximum[0])}

    def idle_exchange_progress(self) -> dict[str, int]:
        """Return persisted pending count and high-water marks."""
        self._check_open()
        with self._lock:
            progress = self._conn.execute(
                "SELECT processed_through FROM idle_progress WHERE id = 1"
            ).fetchone()
            processed = int(progress[0]) if progress else 0
            pending = self._conn.execute(
                "SELECT COUNT(*) FROM idle_exchange WHERE seq > ?", (processed,)
            ).fetchone()
            maximum = self._conn.execute(
                "SELECT COALESCE(MAX(seq), 0) FROM idle_exchange"
            ).fetchone()
        return {"processed_through": processed, "pending_count": int(pending[0]),
                "max_seq": int(maximum[0])}

    def acknowledge_idle_exchanges(self, through_seq: int) -> dict[str, int]:
        """Advance only through a captured snapshot, leaving later exchanges pending."""
        self._check_open()
        if isinstance(through_seq, bool) or not isinstance(through_seq, int) or through_seq < 0:
            raise ValueError("through_seq must be a non-negative integer")
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                current = self._conn.execute(
                    "SELECT processed_through FROM idle_progress WHERE id = 1"
                ).fetchone()
                processed = int(current[0]) if current else 0
                maximum = self._conn.execute(
                    "SELECT COALESCE(MAX(seq), 0) FROM idle_exchange"
                ).fetchone()
                target = min(max(processed, through_seq), int(maximum[0]))
                self._conn.execute(
                    "UPDATE idle_progress SET processed_through = ? WHERE id = 1", (target,)
                )
                pending = self._conn.execute(
                    "SELECT COUNT(*) FROM idle_exchange WHERE seq > ?", (target,)
                ).fetchone()
                self._conn.commit()
            except BaseException:
                self._conn.rollback()
                raise
        return {"processed_through": target, "pending_count": int(pending[0]),
                "max_seq": int(maximum[0])}

    def recent_agent_jobs(self, limit: int = 20) -> list[dict[str, Any]]:
        self._check_open()
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM agent_job ORDER BY id DESC LIMIT ?", (int(limit),)
            ).fetchall()
        return [_row_to_dict(row) for row in rows]

    # --- conversation (近期对话上下文，给 LLM/agent 带上下文用) -------------

    def append_turn(self, role: str, text: str, memory_id: int | None = None,
                    outcome: str | None = None) -> int:
        """Append one conversation turn; returns its id."""
        self._check_open()
        if role not in CONVERSATION_ROLES:
            raise ValueError(f"role must be one of {sorted(CONVERSATION_ROLES)}, got {role!r}")
        if not isinstance(text, str) or not text.strip():
            raise ValueError("text must be a non-empty string")
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO conversation (ts, role, text, memory_id, outcome) VALUES (?, ?, ?, ?, ?)",
                (_now(), role, text, memory_id, outcome),
            )
            self._conn.commit()
        return int(cur.lastrowid)

    def recent_turns(self, limit: int = 10, within_sec: int | None = None) -> list[dict[str, Any]]:
        """Most recent ``limit`` turns in CHRONOLOGICAL order; ``within_sec``
        restricts to turns whose ts is within the last N seconds."""
        self._check_open()
        limit = max(0, int(limit))
        sql = "SELECT * FROM conversation"
        params: list[Any] = []
        if within_sec is not None:
            cutoff = (datetime.now() - timedelta(seconds=max(0, int(within_sec)))).isoformat(timespec="seconds")
            sql += " WHERE ts >= ?"
            params.append(cutoff)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(limit)
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [_row_to_dict(row) for row in reversed(rows)]

    def recent_user_turns(self, limit: int = 600,
                          exclude_turn_id: int | None = None) -> list[dict[str, Any]]:
        """Return up to ``limit`` latest user turns in chronological order."""
        self._check_open()
        params: list[Any] = []
        where = "role = 'user'"
        if exclude_turn_id is not None:
            try:
                where += " AND id != ?"
                params.append(int(exclude_turn_id))
            except (TypeError, ValueError):
                pass
        params.append(max(0, int(limit)))
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM conversation WHERE {where} ORDER BY id DESC LIMIT ?", params
            ).fetchall()
        return [_row_to_dict(row) for row in reversed(rows)]

    def conversation_source_identity(self) -> str:
        """Stable identity for a conversation source, for opt-in shadow indexes."""
        self._check_open()
        return self._conversation_source_identity

    def conversation_row(self, row_id: int) -> dict[str, Any] | None:
        """Read one conversation row's metadata (role/ts), never its text.

        Used by the attribution source verifier to prove that a cited row
        really exists in this store as a user row; the text is not returned.
        """
        self._check_open()
        try:
            rid = int(row_id)
        except (TypeError, ValueError):
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT id, ts, role FROM conversation WHERE id = ?",
                (rid,)).fetchone()
        return _row_to_dict(row) if row is not None else None

    def conversation_max_turn_id(self) -> int:
        """Read the current conversation high-water mark without changing state."""
        self._check_open()
        with self._lock:
            row = self._conn.execute(
                "SELECT COALESCE(MAX(id), 0) AS n FROM conversation"
            ).fetchone()
        return int(row["n"])

    def get_user_conversation_rows_by_ids(self, turn_ids: list[int]) -> dict[int, dict[str, Any]]:
        """Read existing user rows by ID in bounded batches for index validation."""
        self._check_open()
        ids = list(dict.fromkeys(int(value) for value in turn_ids))
        result: dict[int, dict[str, Any]] = {}
        with self._lock:
            for offset in range(0, len(ids), 400):
                batch = ids[offset:offset + 400]
                if not batch:
                    continue
                marks = ",".join("?" for _ in batch)
                rows = self._conn.execute(
                    f"SELECT id, ts, role, text, memory_id, outcome FROM conversation "
                    f"WHERE role = 'user' AND id IN ({marks})", batch
                ).fetchall()
                result.update({int(row["id"]): _row_to_dict(row) for row in rows})
        return result

    def iter_user_conversation_rows(self, *, after_id: int = 0,
                                    through_id: int | None = None,
                                    page_size: int = 500):
        """Yield user conversation rows in stable, bounded ID-ascending pages.

        This read-only iterator exists for explicit shadow-index maintenance; it
        never includes assistant turns and does not materialize conversation
        history in memory.
        """
        self._check_open()
        cursor_id = max(0, int(after_id))
        page_size = max(1, min(int(page_size), 5000))
        upper = None if through_id is None else int(through_id)
        while True:
            where = "role = 'user' AND id > ?"
            params: list[Any] = [cursor_id]
            if upper is not None:
                where += " AND id <= ?"
                params.append(upper)
            params.append(page_size)
            with self._lock:
                rows = self._conn.execute(
                    f"SELECT id, ts, role, text, memory_id, outcome FROM conversation "
                    f"WHERE {where} ORDER BY id ASC LIMIT ?", params
                ).fetchall()
            if not rows:
                break
            batch = [_row_to_dict(row) for row in rows]
            cursor_id = int(batch[-1]["id"])
            yield from batch

    def conversation_count(self) -> int:
        self._check_open()
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) AS n FROM conversation").fetchone()
        return int(row["n"])

    # --- context summary (0042a：更早对话的滚动摘要，注入 reply prompt 用) ----

    def get_context_summary(self) -> dict[str, Any]:
        """读滚动对话摘要；无记录返回 ``{"summary": "", "covered_until": 0,
        "updated_at": ""}``。表里永远最多一行（id=1）。"""
        self._check_open()
        with self._lock:
            row = self._conn.execute(
                "SELECT summary, covered_until, updated_at FROM context_summary WHERE id = 1"
            ).fetchone()
        if row is None:
            return {"summary": "", "covered_until": 0, "updated_at": ""}
        return {
            "summary": row["summary"],
            "covered_until": int(row["covered_until"]),
            "updated_at": row["updated_at"],
        }

    def set_context_summary(self, summary: str, covered_until: int) -> dict[str, Any]:
        """写入滚动对话摘要（UPSERT 到 id=1，永远只有一行）；返回写入后的 dict。

        ``covered_until`` 是「已摘要覆盖到的最后一条 conversation id」，旧对话
        压缩（idle 压缩）据此判断还有哪些没进摘要。"""
        self._check_open()
        if not isinstance(summary, str):
            raise ValueError("summary must be a string")
        try:
            covered = int(covered_until)
        except (TypeError, ValueError):
            raise ValueError(f"covered_until must be an integer, got {covered_until!r}") from None
        now = _now()
        with self._lock:
            cur = self._conn.execute(
                "UPDATE context_summary SET summary = ?, covered_until = ?, updated_at = ?"
                " WHERE id = 1",
                (summary, covered, now),
            )
            if cur.rowcount == 0:
                self._conn.execute(
                    "INSERT INTO context_summary (id, summary, covered_until, updated_at)"
                    " VALUES (1, ?, ?, ?)",
                    (summary, covered, now),
                )
            self._conn.commit()
        return {"summary": summary, "covered_until": covered, "updated_at": now}

    def turns_before(self, covered_until: int, keep_recent: int,
                     limit: int | None = None) -> list[dict[str, Any]]:
        """返回 ``id > covered_until`` 且**不在最近 ``keep_recent`` 条之内**的
        对话，按 id 正序——即「摘要还没覆盖到、又不属于最近窗口」的旧对话，
        交给摘要器。保留集合先取最近 keep_recent 条的 id 再排除（不依赖 id 连续）。"""
        self._check_open()
        covered = max(0, int(covered_until))
        keep = max(0, int(keep_recent))
        with self._lock:
            keep_ids = {
                row["id"]
                for row in self._conn.execute(
                    "SELECT id FROM conversation ORDER BY id DESC LIMIT ?", (keep,)
                ).fetchall()
            }
            where = "id > ?"
            params: list[Any] = [covered]
            if keep_ids:
                where += " AND id NOT IN (" + ",".join("?" for _ in keep_ids) + ")"
                params.extend(sorted(keep_ids))
            sql = f"SELECT * FROM conversation WHERE {where} ORDER BY id ASC"
            if limit is not None:
                sql += " LIMIT ?"
                params.append(max(0, int(limit)))
            rows = self._conn.execute(sql, params).fetchall()
        return [_row_to_dict(row) for row in rows]

    # --- fact scan (0052：idle 隐式事实提取的水位线) ----------------------------

    def get_fact_scan(self) -> dict[str, Any]:
        """读隐式事实提取的水位线；无记录返回 ``{"scanned_until": 0,
        "updated_at": ""}``。表里永远最多一行（id=1）。"""
        self._check_open()
        with self._lock:
            row = self._conn.execute(
                "SELECT scanned_until, updated_at FROM fact_scan WHERE id = 1"
            ).fetchone()
        if row is None:
            return {"scanned_until": 0, "updated_at": ""}
        return {
            "scanned_until": int(row["scanned_until"]),
            "updated_at": row["updated_at"],
        }

    def set_fact_scan(self, scanned_until: int) -> dict[str, Any]:
        """写入隐式事实提取的水位线（UPSERT 到 id=1，永远只有一行）；返回写入后的 dict。

        ``scanned_until`` 是「隐式事实扫描已覆盖到的最后一条 conversation id」，
        下次 idle 从这里继续取对话；扫描失败时不推进，下次重试同一批，不会漏。"""
        self._check_open()
        try:
            covered = int(scanned_until)
        except (TypeError, ValueError):
            raise ValueError(f"scanned_until must be an integer, got {scanned_until!r}") from None
        now = _now()
        with self._lock:
            cur = self._conn.execute(
                "UPDATE fact_scan SET scanned_until = ?, updated_at = ? WHERE id = 1",
                (covered, now),
            )
            if cur.rowcount == 0:
                self._conn.execute(
                    "INSERT INTO fact_scan (id, scanned_until, updated_at) VALUES (1, ?, ?)",
                    (covered, now),
                )
            self._conn.commit()
        return {"scanned_until": covered, "updated_at": now}

    # --- persona (0043：人格文本 + 修订记录，永远最多一行 id=1) ----------------

    def get_persona(self) -> dict[str, Any]:
        """读人格文本；库里没有记录时**自动用 :data:`DEFAULT_PERSONA` 种子初始化**
        并返回 ``{"text", "revision", "updated_at"}``。幂等：重复读不重复插入、
        不加版本号。"""
        self._check_open()
        with self._lock:
            row = self._conn.execute(
                "SELECT text, revision, updated_at FROM persona WHERE id = 1"
            ).fetchone()
            if row is None:
                now = _now()
                self._conn.execute(
                    "INSERT INTO persona (id, text, revision, updated_at) VALUES (1, ?, 0, ?)",
                    (DEFAULT_PERSONA, now),
                )
                self._conn.commit()
                return {"text": DEFAULT_PERSONA, "revision": 0, "updated_at": now}
        return {"text": row["text"], "revision": int(row["revision"]), "updated_at": row["updated_at"]}

    def set_persona(self, text: str, *, log_revision: bool = True) -> dict[str, Any]:
        """写入人格文本并把 ``revision`` 加一；``log_revision=True``（默认）时
        追加一条 ``persona_revision`` 日志（供 ``persona_revisions_since`` 统计
        「今天改了几次」）。返回写入后的 ``{"text", "revision", "updated_at"}``。"""
        self._check_open()
        if not isinstance(text, str) or not text.strip():
            raise ValueError("persona text must be a non-empty string")
        now = _now()
        with self._lock:
            row = self._conn.execute("SELECT revision FROM persona WHERE id = 1").fetchone()
            if row is None:
                revision = 1
                self._conn.execute(
                    "INSERT INTO persona (id, text, revision, updated_at) VALUES (1, ?, 1, ?)",
                    (text, now),
                )
            else:
                revision = int(row["revision"]) + 1
                self._conn.execute(
                    "UPDATE persona SET text = ?, revision = ?, updated_at = ? WHERE id = 1",
                    (text, revision, now),
                )
            if log_revision:
                self._conn.execute(
                    "INSERT INTO persona_revision (revision, created_at, turn_id) VALUES (?, ?, ?)",
                    (revision, now, self._max_turn_id()),
                )
            self._conn.commit()
        return {"text": text, "revision": revision, "updated_at": now}

    def persona_revisions_since(self, iso_ts: str) -> int:
        """统计 ``iso_ts``（含）之后的修订次数——每日上限用「今天 00:00」。
        时间戳为空/非法时返回 0（绝不抛：进化侧只拿它做闸门）。"""
        self._check_open()
        cutoff = str(iso_ts or "").strip()
        if not cutoff:
            return 0
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS n FROM persona_revision WHERE created_at >= ?", (cutoff,)
            ).fetchone()
        return int(row["n"])

    def stats(self) -> dict[str, int]:
        self._check_open()
        with self._lock:
            counts = {
                name: self._conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"]
                for name, table in (
                    ("index_nodes", "index_node"),
                    ("memories", "memory"),
                    ("hits", "hit_log"),
                    ("agent_jobs", "agent_job"),
                    ("conversations", "conversation"),
                )
            }
        return counts


def _like_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _like_prefix(path: str) -> str:
    """LIKE pattern matching every descendant of ``path`` ("a" -> "a/%")."""
    return _like_escape(path) + "/%"


def _row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return None if row is None else {key: row[key] for key in row.keys()}


def _memory_row(row: sqlite3.Row | None) -> dict[str, Any] | None:
    """memory row dict with ``action_json``/``expression`` replaced by their
    deserialized forms (``action`` / ``expression``; NULL stays None)."""
    data = _row_to_dict(row)
    if data is not None:
        data["action"] = _load_action(data.pop("action_json"))
        data["expression"] = _load_expression(data.pop("expression", None))
    return data
