"""SQLite-backed storage for episodic memories and system state."""

from __future__ import annotations

import logging
import re
import sqlite3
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


_MEMORY_CHANNEL_COLUMNS = (
    "channel TEXT NOT NULL DEFAULT 'event'",
    "chunk_id TEXT",
    "ts INTEGER",
    "aliases TEXT NOT NULL DEFAULT '[]'",
    "term TEXT",
)
_MEMORY_CHANNEL_SCHEMA = ",\n    ".join(_MEMORY_CHANNEL_COLUMNS)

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
"""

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
        self._conn: sqlite3.Connection | None = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(self.path, check_same_thread=False)
            self._conn.row_factory = sqlite3.Row
            self._conn.execute("PRAGMA journal_mode=WAL")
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
        return Memory(
            id=row["id"], fact_text=row["fact_text"],
            embedding=np.frombuffer(row["embedding"], dtype=np.float32).copy(),
            category=row["category"], importance=row["importance"],
            created_at=row["created_at"], last_accessed=row["last_accessed"],
            access_count=row["access_count"],
            channel=row["channel"], chunk_id=row["chunk_id"],
            ts=row["ts"], aliases=row["aliases"], term=row["term"],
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
        row = self._require_open().execute("SELECT * FROM memories WHERE id = ?", (memory_id,)).fetchone()
        return None if row is None else self._row_to_memory(row)

    def all_memories(self) -> list[Memory]:
        rows = self._require_open().execute("SELECT * FROM memories ORDER BY created_at ASC, id ASC").fetchall()
        return [self._row_to_memory(row) for row in rows]

    def count(self) -> int:
        row = self._require_open().execute("SELECT COUNT(*) FROM memories").fetchone()
        return int(row[0])

    def update_fact(self, memory_id: str, fact_text: str, embedding: np.ndarray | None = None) -> None:
        conn = self._require_open()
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
        try:
            with conn:
                if conn.execute(query, params).rowcount != 1:
                    raise StoreError(f"memory not found: {memory_id}")
        except sqlite3.Error as exc:
            raise StoreError(f"cannot update memory: {exc}") from exc

    def mark_accessed(self, memory_ids: Sequence[str], *, accessed_at: int | None = None) -> None:
        conn = self._require_open()
        timestamp = self._clock() if accessed_at is None else accessed_at
        if isinstance(timestamp, bool) or not isinstance(timestamp, int):
            raise StoreError("accessed_at must be an integer")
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
        conn = self._require_open()
        try:
            conn.execute("DELETE FROM memories WHERE id = ?", (memory_id,))
            conn.commit()
        except sqlite3.Error as exc:
            conn.rollback()
            raise StoreError(f"cannot delete memory: {exc}") from exc

    def get_state(self, key: str) -> str | None:
        if not isinstance(key, str) or not key:
            raise StoreError("state key must be a non-empty string")
        row = self._require_open().execute("SELECT value FROM system_state WHERE key = ?", (key,)).fetchone()
        return None if row is None else row[0]

    def set_state(self, key: str, value: str) -> None:
        if not isinstance(key, str) or not key:
            raise StoreError("state key must be a non-empty string")
        if not isinstance(value, str):
            raise StoreError("state value must be a string")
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
        conn = self._require_open()
        try:
            conn.execute("INSERT OR REPLACE INTO system_state (key, value) VALUES ('active_cursor_id', ?)", (str(k),))
            conn.commit()
        except sqlite3.Error as exc:
            conn.rollback()
            raise StoreError(f"cannot set active cursor: {exc}") from exc

    def get_active_cursor(self) -> int:
        row = self._require_open().execute("SELECT value FROM system_state WHERE key = 'active_cursor_id'").fetchone()
        if row is None:
            return 0
        try:
            return int(row[0])
        except (TypeError, ValueError) as exc:
            raise StoreError("stored active cursor is invalid") from exc

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def __enter__(self) -> "Store":
        self._require_open()
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        self.close()
