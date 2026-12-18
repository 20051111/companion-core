"""Opt-in hard facts on the pager's SQLite connection; callers own transactions."""

from __future__ import annotations

import json
import sqlite3
import uuid
from collections.abc import Sequence
from dataclasses import dataclass


HARD_FACT_KINDS = ("日程约定", "短期状态", "明确属性变更")


@dataclass(frozen=True, slots=True)
class HardFact:
    fact_id: str
    kind: str
    text: str
    status: str
    target_time: int | None
    valid_until: int | None
    reminded: int
    created_at: int
    updated_at: int
    source_msg_ids: tuple[int, ...]


_COLUMNS = """
    kind TEXT NOT NULL CHECK (kind IN ('日程约定', '短期状态', '明确属性变更')),
    text TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('active', 'invalidated')),
    target_time INTEGER,
    valid_until INTEGER,
    reminded INTEGER NOT NULL DEFAULT 0 CHECK (reminded IN (0, 1)),
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    source_msg_ids TEXT NOT NULL
"""
_FIELDS = "fact_id, kind, text, status, target_time, valid_until, reminded, created_at, updated_at, source_msg_ids"


_FTS_INSERT = "INSERT INTO hard_facts_fts(rowid, fact_id, text) VALUES (NEW.rowid, NEW.fact_id, NEW.text);"
_FTS_DELETE = "DELETE FROM hard_facts_fts WHERE rowid = OLD.rowid;"
_FTS_TRIGGERS = {
    "hard_facts_fts_insert": f"AFTER INSERT ON hard_facts BEGIN {_FTS_INSERT} END",
    "hard_facts_fts_delete": f"AFTER DELETE ON hard_facts BEGIN {_FTS_DELETE} END",
    "hard_facts_fts_update": f"""AFTER UPDATE ON hard_facts
        WHEN OLD.text IS NOT NEW.text OR OLD.fact_id IS NOT NEW.fact_id OR OLD.rowid IS NOT NEW.rowid
        BEGIN {_FTS_DELETE} {_FTS_INSERT} END""",
}


def _init_fts(conn: sqlite3.Connection) -> bool:
    try:
        conn.execute("""CREATE VIRTUAL TABLE IF NOT EXISTS hard_facts_fts
            USING fts5(fact_id UNINDEXED, text, tokenize='trigram')""")
        indexed = conn.execute("SELECT COUNT(*) FROM hard_facts_fts").fetchone()[0]
    except sqlite3.OperationalError as exc:
        if str(exc) not in ("no such module: fts5", "no such tokenizer: trigram"):
            raise
        # A database moved from a capable SQLite build must remain writable.
        for name in _FTS_TRIGGERS:
            conn.execute(f"DROP TRIGGER IF EXISTS {name}")
        return False

    existing = {row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'trigger' AND tbl_name = 'hard_facts'"
    )}
    for name, body in _FTS_TRIGGERS.items():
        conn.execute(f"CREATE TRIGGER IF NOT EXISTS {name} {body}")
    # Missing triggers can mean offline edits even when the counts still agree.
    if not existing.issuperset(_FTS_TRIGGERS) or indexed != conn.execute("SELECT COUNT(*) FROM hard_facts").fetchone()[0]:
        conn.execute("DELETE FROM hard_facts_fts")
        conn.execute("""INSERT INTO hard_facts_fts(rowid, fact_id, text)
            SELECT rowid, fact_id, text FROM hard_facts""")
    return True


def _decode(row: tuple | sqlite3.Row) -> HardFact:
    return HardFact(*row[:-1], source_msg_ids=tuple(json.loads(row[-1])))


def _epoch(value: int) -> int:
    if type(value) is not int:
        raise ValueError("expected integer epoch seconds")
    return value


def _limit(value: int) -> int:
    if type(value) is not int or value < 0:
        raise ValueError("limit must be a non-negative integer")
    return value


class HardFactStore:
    def __init__(self, conn: sqlite3.Connection):
        self._conn = conn
        # executescript would implicitly commit a pending pager transaction.
        conn.execute(f"""CREATE TABLE IF NOT EXISTS hard_facts (
            fact_id TEXT PRIMARY KEY NOT NULL, {_COLUMNS})""")
        conn.execute(f"""CREATE TABLE IF NOT EXISTS hard_fact_archive (
            archive_id INTEGER PRIMARY KEY, fact_id TEXT NOT NULL, {_COLUMNS})""")
        conn.execute("CREATE INDEX IF NOT EXISTS hard_facts_upcoming ON hard_facts(status, target_time)")
        # Snapshot in the same statement as the mutation, even in autocommit mode.
        values = ", ".join(f"NEW.{name}" for name in _FIELDS.split(", "))
        for event in ("INSERT", "UPDATE"):
            conn.execute(f"""CREATE TRIGGER IF NOT EXISTS hard_facts_archive_{event}
                AFTER {event} ON hard_facts BEGIN
                    INSERT INTO hard_fact_archive ({_FIELDS}) VALUES ({values});
                END""")

        # Keep backfill and trigger installation atomic inside or outside a pager transaction.
        conn.execute("SAVEPOINT hard_facts_index")
        try:
            self._fts_available = _init_fts(conn)
        except Exception:
            conn.execute("ROLLBACK TO hard_facts_index")
            raise
        finally:
            conn.execute("RELEASE hard_facts_index")

    @property
    def fts_available(self) -> bool:
        return self._fts_available

    def search(self, query: str, *, limit: int = 8) -> list[HardFact]:
        """Find active facts containing a literal phrase, newest updates first."""
        query = query.strip()
        if not _limit(limit) or len(query) < 2:
            return []
        if self.fts_available and len(query) >= 3:
            # One quoted FTS phrase, not a user-supplied MATCH expression.
            needle = '"' + query.replace('"', '""') + '"'
            predicate = "fact_id IN (SELECT fact_id FROM hard_facts_fts WHERE hard_facts_fts MATCH ?)"
        else:
            # Two-character Chinese words do not yield any trigram tokens.
            needle = query
            predicate = "instr(lower(text), lower(?)) > 0"
        rows = self._conn.execute(
            f"""SELECT {_FIELDS} FROM hard_facts WHERE status = 'active' AND {predicate}
                ORDER BY updated_at DESC, fact_id LIMIT ?""", (needle, limit),
        )
        return [_decode(row) for row in rows]

    def get(self, fact_id: str) -> HardFact | None:
        row = self._conn.execute(
            f"SELECT {_FIELDS} FROM hard_facts WHERE fact_id = ?", (fact_id,)
        ).fetchone()
        return None if row is None else _decode(row)

    def _require(self, fact_id: str) -> HardFact:
        fact = self.get(fact_id)
        if fact is None:
            raise ValueError(f"unknown fact_id: {fact_id}")
        return fact

    def upsert(
        self, *, fact_id: str | None = None, kind: str, text: str,
        target_time: int | None = None, valid_until: int | None = None,
        source_msg_ids: Sequence[int], now: int,
    ) -> HardFact:
        if kind not in HARD_FACT_KINDS:
            raise ValueError("invalid hard fact kind")
        if not isinstance(text, str) or not text.strip():
            raise ValueError("hard fact text must not be empty")
        text = text.strip()
        _epoch(now)
        for timestamp in (target_time, valid_until):
            if timestamp is not None:
                _epoch(timestamp)
        if not source_msg_ids or any(type(mid) is not int for mid in source_msg_ids):
            raise ValueError("source_msg_ids must contain integer message IDs")
        ids = tuple(sorted(set(source_msg_ids)))
        encoded = json.dumps(ids, separators=(",", ":"))
        if fact_id is None:
            fact_id = uuid.uuid4().hex
            self._conn.execute(
                f"INSERT INTO hard_facts ({_FIELDS}) VALUES (?, ?, ?, 'active', ?, ?, 0, ?, ?, ?)",
                (fact_id, kind, text, target_time, valid_until, now, now, encoded),
            )
        else:
            old = self._require(fact_id)
            same_schedule = old.status == "active" and old.target_time == target_time and old.kind == kind
            if (same_schedule and old.text == text and old.valid_until == valid_until
                    and old.source_msg_ids == ids):
                return old
            self._conn.execute(
                """UPDATE hard_facts SET kind = ?, text = ?, status = 'active',
                   target_time = ?, valid_until = ?, reminded = ?, updated_at = ?,
                   source_msg_ids = ? WHERE fact_id = ?""",
                (kind, text, target_time, valid_until, old.reminded if same_schedule else 0,
                 now, encoded, fact_id),
            )
        return self._require(fact_id)

    def invalidate(self, fact_id: str, *, now: int) -> HardFact:
        self._conn.execute(
            """UPDATE hard_facts SET status = 'invalidated', updated_at = ?
               WHERE fact_id = ? AND status = 'active'""",
            (_epoch(now), fact_id),
        )
        return self._require(fact_id)

    def list_active(self, *, limit: int = 50) -> list[HardFact]:
        rows = self._conn.execute(
            f"""SELECT {_FIELDS} FROM hard_facts WHERE status = 'active'
                ORDER BY updated_at DESC, fact_id LIMIT ?""", (_limit(limit),)
        )
        return [_decode(row) for row in rows]

    def upcoming(self, *, now: int, horizon_hours: int = 48, limit: int = 8) -> list[HardFact]:
        rows = self._conn.execute(
            f"""SELECT {_FIELDS} FROM hard_facts WHERE status = 'active'
                AND (valid_until IS NULL OR valid_until > ?)
                AND target_time > ? AND target_time <= ?
                ORDER BY target_time, fact_id LIMIT ?""",
            (_epoch(now), now, now + horizon_hours * 3600, _limit(limit)),
        )
        return [_decode(row) for row in rows]
