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
