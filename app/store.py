"""SQLite-backed storage for episodic memories and system state."""

from __future__ import annotations

import logging
import re
import sqlite3
import threading
import time
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import numpy as np

logger = logging.getLogger(__name__)


class StoreError(Exception):
    """Raised when a store operation cannot be completed."""


@dataclass(frozen=True, slots=True)
class Memory:
    """A stored memory; Memory.channel is its memory channel, not Hit.channel's recall channel."""

    id: str
    fact_text: str
    embedding: np.ndarray
    category: str
    importance: int
    created_at: int
    last_accessed: int
    access_count: int
    channel: str = "event"
    chunk_id: str | None = None
    ts: int | None = None
    aliases: str = "[]"
    term: str | None = None
    archived_at: int | None = None
    archive_reason: str | None = None


_MEMORY_CHANNEL_COLUMNS = (
    "channel TEXT NOT NULL DEFAULT 'event'",
    "chunk_id TEXT",
    "ts INTEGER",
    "aliases TEXT NOT NULL DEFAULT '[]'",
    "term TEXT",
)
_MEMORY_CHANNEL_SCHEMA = ",\n    ".join(_MEMORY_CHANNEL_COLUMNS)

# C6d②：过期/失效记忆归档。归档标记存旁挂表，memories 表结构与基线逐列一致
# （老库可读、老数据无旁挂行 = 未归档），读路径经 LEFT JOIN 填充 Memory.archived_at。
_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS system_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS memories (
    id TEXT PRIMARY KEY,
    fact_text TEXT NOT NULL,
    embedding BLOB NOT NULL,
    category TEXT DEFAULT 'fact',
    importance INTEGER DEFAULT 3,
    created_at INTEGER NOT NULL,
    last_accessed INTEGER NOT NULL,
    access_count INTEGER DEFAULT 0,
    {_MEMORY_CHANNEL_SCHEMA}
);
CREATE TABLE IF NOT EXISTS memory_archive (
    memory_id TEXT PRIMARY KEY,
    archived_at INTEGER NOT NULL,
    archive_reason TEXT
);
"""

_MEMORY_SELECT = (
    "SELECT m.*, a.archived_at AS archived_at, a.archive_reason AS archive_reason "
    "FROM memories AS m LEFT JOIN memory_archive AS a ON a.memory_id = m.id"
)

_FTS_CREATE = """
CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts
USING fts5(term, aliases, fact_text, id UNINDEXED, tokenize='trigram')
"""
_FTS_INSERT = """
    INSERT INTO memories_fts(rowid, term, aliases, fact_text, id)
    VALUES (new.rowid, coalesce(new.term, ''), coalesce(new.aliases, ''), new.fact_text, new.id);
"""
_FTS_DELETE = "DELETE FROM memories_fts WHERE rowid = old.rowid;"
_FTS_TRIGGERS = {
    "memories_fts_insert": f"AFTER INSERT ON memories BEGIN {_FTS_INSERT} END",
    "memories_fts_delete": f"AFTER DELETE ON memories BEGIN {_FTS_DELETE} END",
    "memories_fts_update": f"""
        AFTER UPDATE ON memories
        WHEN old.rowid IS NOT new.rowid OR old.id IS NOT new.id
            OR old.term IS NOT new.term OR old.aliases IS NOT new.aliases
            OR old.fact_text IS NOT new.fact_text
        BEGIN {_FTS_DELETE} {_FTS_INSERT} END
    """,
}


class Store:
    def __init__(
        self,
        path: str | Path,
        *,
        categories: Sequence[str],
        clock: Callable[[], int] | None = None,
    ):
        try:
            category_tuple = tuple(categories)
        except TypeError as exc:
            raise StoreError("categories must be a non-empty sequence") from exc
        if isinstance(categories, str) or any(
            not isinstance(category, str) or not category for category in category_tuple
        ):
            raise StoreError("categories must contain non-empty strings")
        if not category_tuple or len(set(category_tuple)) != len(category_tuple):
            raise StoreError("categories must be non-empty and unique")
        self.categories = category_tuple
        self._clock = clock if clock is not None else lambda: int(time.time())
        self.path = Path(path)
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(self.path, check_same_thread=False, timeout=15.0)
            self._conn.row_factory = sqlite3.Row
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA busy_timeout=15000")
            self._conn.executescript(_SCHEMA)
            self._conn.commit()
            existing_columns = {row["name"] for row in self._conn.execute("PRAGMA table_info(memories)")}
            for definition in _MEMORY_CHANNEL_COLUMNS:
                if definition.split(maxsplit=1)[0] not in existing_columns:
                    self._conn.execute(f"ALTER TABLE memories ADD COLUMN {definition}")
            self._conn.commit()
            self._fts_available = self._init_fts(self._conn)
        except (OSError, sqlite3.Error) as exc:
            self.close()
            raise StoreError(f"cannot initialize store: {exc}") from exc

    @staticmethod
    def _init_fts(conn: sqlite3.Connection) -> bool:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(_FTS_CREATE)
                # IF NOT EXISTS can succeed without opening an existing virtual table.
                indexed_count = conn.execute("SELECT COUNT(*) FROM memories_fts").fetchone()[0]
            except sqlite3.OperationalError as exc:
                if str(exc) not in ("no such module: fts5", "no such tokenizer: trigram"):
                    raise
                # A database copied from a capable build may still have triggers
                # that would make all memory writes fail on this SQLite build.
                for name in _FTS_TRIGGERS:
                    conn.execute(f"DROP TRIGGER IF EXISTS {name}")
                logger.warning("Memory FTS5 unavailable; using vector-only retrieval: %s", exc)
                return False

            triggers = {row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'trigger' AND tbl_name = 'memories'"
            )}
            for name, body in _FTS_TRIGGERS.items():
                conn.execute(f"CREATE TRIGGER IF NOT EXISTS {name} {body}")
            memory_count = conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0]
            # Rebuild even at equal counts if the index lost its triggers while offline.
            if indexed_count != memory_count or (indexed_count and not triggers.issuperset(_FTS_TRIGGERS)):
                conn.execute("DELETE FROM memories_fts")
                conn.execute(
                    "INSERT INTO memories_fts(rowid, term, aliases, fact_text, id) "
                    "SELECT rowid, coalesce(term, ''), coalesce(aliases, ''), fact_text, id FROM memories"
                )
        return True

    @property
    def fts_available(self) -> bool:
        """Whether SQLite could initialize the trigram FTS5 index."""
        return self._fts_available

    def fts_match_ids(self, query: str) -> set[str]:
        """Return memory IDs matching any literal trigram-capable query fragment."""
        if not self.fts_available:
            return set()
        terms = re.sub(r"[\W_]+", " ", query).split()
        match = " OR ".join(f'"{term}"' for term in terms if len(term) >= 3)
        if not match:
            return set()
        with self._lock:
            rows = self._require_open().execute("SELECT id FROM memories_fts WHERE memories_fts MATCH ?", (match,))
            return {row[0] for row in rows}

    @property
    def closed(self) -> bool:
        return self._conn is None

    def _require_open(self) -> sqlite3.Connection:
        if self._conn is None:
            raise StoreError("store is closed")
        return self._conn

    @staticmethod
    def _vector(value: np.ndarray) -> np.ndarray:
        try:
            vector = np.asarray(value, dtype=np.float32)
        except (TypeError, ValueError) as exc:
            raise StoreError("embedding must be a non-empty one-dimensional array") from exc
        if vector.ndim != 1 or vector.size == 0:
            raise StoreError("embedding must be a non-empty one-dimensional array")
        return vector

    def _row_to_memory(self, row: sqlite3.Row) -> Memory:
        columns = set(row.keys())
        return Memory(
            id=row["id"], fact_text=row["fact_text"],
            embedding=np.frombuffer(row["embedding"], dtype=np.float32).copy(),
            category=row["category"], importance=row["importance"],
            created_at=row["created_at"], last_accessed=row["last_accessed"],
            access_count=row["access_count"],
            channel=row["channel"], chunk_id=row["chunk_id"],
            ts=row["ts"], aliases=row["aliases"], term=row["term"],
            archived_at=row["archived_at"] if "archived_at" in columns else None,
            archive_reason=row["archive_reason"] if "archive_reason" in columns else None,
        )

    def insert(
        self,
        fact_text: str,
        embedding: np.ndarray,
        *,
        category: str = "fact",
        importance: int = 3,
        memory_id: str | None = None,
        created_at: int | None = None,
        channel: str = "event",
        chunk_id: str | None = None,
        ts: int | None = None,
        aliases: str = "[]",
        term: str | None = None,
    ) -> str:
        if category not in self.categories:
            raise StoreError(f"invalid category: {category!r}")
        if isinstance(importance, bool) or not isinstance(importance, int) or not 1 <= importance <= 5:
            raise StoreError("importance must be an integer from 1 to 5")
        if not isinstance(fact_text, str):
            raise StoreError("fact_text must be a string")
        vector = self._vector(embedding)
        timestamp = self._clock() if created_at is None else created_at
        if isinstance(timestamp, bool) or not isinstance(timestamp, int):
            raise StoreError("created_at must be an integer")
        identifier = memory_id if memory_id is not None else uuid.uuid4().hex
        with self._lock:
            conn = self._require_open()
            try:
                conn.execute(
                    "INSERT INTO memories (id, fact_text, embedding, category, importance, "
                    "created_at, last_accessed, access_count, channel, chunk_id, ts, aliases, term) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?)",
                    (identifier, fact_text, vector.tobytes(), category, importance, timestamp,
                     timestamp, channel, chunk_id, ts, aliases, term),
                )
                conn.commit()
            except sqlite3.Error as exc:
                conn.rollback()
                raise StoreError(f"cannot insert memory: {exc}") from exc
        return identifier

    def get(self, memory_id: str) -> Memory | None:
        with self._lock:
            row = self._require_open().execute(
                f"{_MEMORY_SELECT} WHERE m.id = ?", (memory_id,)
            ).fetchone()
        return None if row is None else self._row_to_memory(row)

    def all_memories(self) -> list[Memory]:
        with self._lock:
            rows = self._require_open().execute(
                f"{_MEMORY_SELECT} ORDER BY m.created_at ASC, m.id ASC"
            ).fetchall()
        return [self._row_to_memory(row) for row in rows]

    def active_memories(self) -> list[Memory]:
        """Return only non-archived rows, ordered exactly like :meth:`all_memories`."""
        with self._lock:
            rows = self._require_open().execute(
                f"{_MEMORY_SELECT} WHERE a.memory_id IS NULL ORDER BY m.created_at ASC, m.id ASC"
            ).fetchall()
        return [self._row_to_memory(row) for row in rows]

    @staticmethod
    def _validated_ids(memory_ids: Sequence[str]) -> list[str]:
        if isinstance(memory_ids, (str, bytes)) or not isinstance(memory_ids, Sequence):
            raise StoreError("memory_ids must be a non-empty sequence of strings")
        identifiers = list(memory_ids)
        if not identifiers:
            raise StoreError("memory_ids must be a non-empty sequence of strings")
        for memory_id in identifiers:
            if not isinstance(memory_id, str) or not memory_id:
                raise StoreError("memory_ids must contain non-empty strings")
        return identifiers

    def archive_memories(
        self,
        memory_ids: Sequence[str],
        *,
        archived_at: int | None = None,
        reason: str | None = None,
    ) -> None:
        """Mark rows archived in one transaction; archived rows leave recall and dedup scans."""
        identifiers = self._validated_ids(memory_ids)
        timestamp = self._clock() if archived_at is None else archived_at
        if isinstance(timestamp, bool) or not isinstance(timestamp, int):
            raise StoreError("archived_at must be an integer")
        if reason is not None and not isinstance(reason, str):
            raise StoreError("reason must be a string or None")
        with self._lock:
            conn = self._require_open()
            try:
                with conn:
                    for memory_id in identifiers:
                        if conn.execute("SELECT 1 FROM memories WHERE id = ?", (memory_id,)).fetchone() is None:
                            raise StoreError(f"memory not found: {memory_id}")
                        conn.execute(
                            "INSERT OR REPLACE INTO memory_archive (memory_id, archived_at, archive_reason) "
                            "VALUES (?, ?, ?)",
                            (memory_id, timestamp, reason),
                        )
            except sqlite3.Error as exc:
                raise StoreError(f"cannot archive memories: {exc}") from exc

    def restore_memories(self, memory_ids: Sequence[str]) -> None:
        """Clear archive marks in one transaction."""
        identifiers = self._validated_ids(memory_ids)
        with self._lock:
            conn = self._require_open()
            try:
                with conn:
                    for memory_id in identifiers:
                        if conn.execute("SELECT 1 FROM memories WHERE id = ?", (memory_id,)).fetchone() is None:
                            raise StoreError(f"memory not found: {memory_id}")
                        conn.execute("DELETE FROM memory_archive WHERE memory_id = ?", (memory_id,))
            except sqlite3.Error as exc:
                raise StoreError(f"cannot restore memories: {exc}") from exc

    def count(self) -> int:
        with self._lock:
            row = self._require_open().execute("SELECT COUNT(*) FROM memories").fetchone()
        return int(row[0])

    def update_fact(self, memory_id: str, fact_text: str, embedding: np.ndarray | None = None) -> None:
        if not isinstance(fact_text, str):
            raise StoreError("fact_text must be a string")
        params: tuple[object, ...]
        if embedding is None:
            query = "UPDATE memories SET fact_text = ? WHERE id = ?"
            params = (fact_text, memory_id)
        else:
            vector = self._vector(embedding)
            query = "UPDATE memories SET fact_text = ?, embedding = ? WHERE id = ?"
            params = (fact_text, vector.tobytes(), memory_id)
        with self._lock:
            conn = self._require_open()
            try:
                with conn:
                    if conn.execute(query, params).rowcount != 1:
                        raise StoreError(f"memory not found: {memory_id}")
            except sqlite3.Error as exc:
                raise StoreError(f"cannot update memory: {exc}") from exc

    def mark_accessed(self, memory_ids: Sequence[str], *, accessed_at: int | None = None) -> None:
        timestamp = self._clock() if accessed_at is None else accessed_at
        if isinstance(timestamp, bool) or not isinstance(timestamp, int):
            raise StoreError("accessed_at must be an integer")
        with self._lock:
            conn = self._require_open()
            try:
                with conn:
                    for memory_id in memory_ids:
                        cursor = conn.execute(
                            "UPDATE memories SET last_accessed = ?, access_count = access_count + 1 WHERE id = ?",
                            (timestamp, memory_id),
                        )
                        if cursor.rowcount != 1:
                            raise StoreError(f"memory not found: {memory_id}")
            except sqlite3.Error as exc:
                raise StoreError(f"cannot mark memories accessed: {exc}") from exc

    def delete(self, memory_id: str) -> None:
        with self._lock:
            conn = self._require_open()
            try:
                conn.execute("DELETE FROM memories WHERE id = ?", (memory_id,))
                conn.execute("DELETE FROM memory_archive WHERE memory_id = ?", (memory_id,))
                conn.commit()
            except sqlite3.Error as exc:
                conn.rollback()
                raise StoreError(f"cannot delete memory: {exc}") from exc

    def get_state(self, key: str) -> str | None:
        if not isinstance(key, str) or not key:
            raise StoreError("state key must be a non-empty string")
        with self._lock:
            row = self._require_open().execute("SELECT value FROM system_state WHERE key = ?", (key,)).fetchone()
        return None if row is None else row[0]

    def state_keys(self) -> tuple[str, ...]:
        """Read-only key list of the ``system_state`` table (no writes, no schema changes)."""
        with self._lock:
            rows = self._require_open().execute(
                "SELECT key FROM system_state ORDER BY key"
            ).fetchall()
        return tuple(str(row[0]) for row in rows)

    def set_state(self, key: str, value: str) -> None:
        if not isinstance(key, str) or not key:
            raise StoreError("state key must be a non-empty string")
        if not isinstance(value, str):
            raise StoreError("state value must be a string")
        with self._lock:
            conn = self._require_open()
            try:
                conn.execute("INSERT OR REPLACE INTO system_state (key, value) VALUES (?, ?)", (key, value))
                conn.commit()
            except sqlite3.Error as exc:
                conn.rollback()
                raise StoreError(f"cannot set state: {exc}") from exc

    def get_active_cursor_and_pending_floor(self) -> tuple[int, int]:
        """Return ``(active cursor, earliest unanswered input id)`` in a single query.

        The floor is the durable ``pending_inbox`` watermark written by the turn coordinator:
        the id of the first user row that has not been answered yet. Reading both keys in one
        statement keeps the eviction path at exactly one state query, so a build without any
        pending input pays no extra IO. A missing or unusable watermark means "no floor".
        """
        with self._lock:
            rows = self._require_open().execute(
                "SELECT key, value FROM system_state WHERE key IN ('active_cursor_id', 'pending_inbox')"
            ).fetchall()
        values = {key: value for key, value in rows}
        cursor = 0
        if "active_cursor_id" in values:
            try:
                cursor = int(values["active_cursor_id"])
            except (TypeError, ValueError) as exc:
                raise StoreError("stored active cursor is invalid") from exc
        floor = 0
        raw = values.get("pending_inbox")
        if raw is not None:
            try:
                floor = int(raw)
            except (TypeError, ValueError):
                floor = 0
        return cursor, floor if floor > 0 else 0

    def set_active_cursor(self, k: int) -> None:
        if isinstance(k, bool) or not isinstance(k, int) or k < 0:
            raise StoreError("active cursor must be a non-negative integer")
        with self._lock:
            conn = self._require_open()
            try:
                conn.execute("INSERT OR REPLACE INTO system_state (key, value) VALUES ('active_cursor_id', ?)", (str(k),))
                conn.commit()
            except sqlite3.Error as exc:
                conn.rollback()
                raise StoreError(f"cannot set active cursor: {exc}") from exc

    def get_active_cursor(self) -> int:
        with self._lock:
            row = self._require_open().execute("SELECT value FROM system_state WHERE key = 'active_cursor_id'").fetchone()
        if row is None:
            return 0
        try:
            return int(row[0])
        except (TypeError, ValueError) as exc:
            raise StoreError("stored active cursor is invalid") from exc

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    def __enter__(self) -> "Store":
        self._require_open()
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        self.close()
