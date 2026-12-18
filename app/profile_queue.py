"""日结档案增量队列；建表及读写均使用调用方的连接和事务。"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable
from dataclasses import asdict, dataclass

from app.profile_writer import ProfileDelta


@dataclass(frozen=True)
class PendingProfileDelta:
    queue_id: int
    delta: ProfileDelta
    source_msg_ids: tuple[int, ...]
    created_at: int


class ProfileQueue:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn
        conn.execute("""
            CREATE TABLE IF NOT EXISTS profile_queue (
                queue_id INTEGER PRIMARY KEY,
                source_msg_ids TEXT NOT NULL,
                delta TEXT NOT NULL,
                created_at INTEGER NOT NULL,
                acknowledged INTEGER NOT NULL DEFAULT 0,
                UNIQUE (source_msg_ids, delta)
            )
        """)

    def enqueue(
        self, deltas: Iterable[ProfileDelta], *, source_msg_ids: Iterable[int], created_at: int,
    ) -> int:
        """按输入顺序保存已校验的增量，返回实际新增数。"""
        sources = json.dumps(sorted(set(source_msg_ids)))
        cursor = self.conn.executemany("""
            INSERT INTO profile_queue (source_msg_ids, delta, created_at)
            VALUES (?, ?, ?) ON CONFLICT (source_msg_ids, delta) DO NOTHING
        """, ((sources, json.dumps(asdict(d), ensure_ascii=False), created_at) for d in deltas))
        return cursor.rowcount

    def pending(self) -> list[PendingProfileDelta]:
        rows = self.conn.execute("""
            SELECT queue_id, delta, source_msg_ids, created_at FROM profile_queue
            WHERE acknowledged = 0 ORDER BY queue_id
        """)
        return [
            PendingProfileDelta(qid, ProfileDelta(**json.loads(delta)), tuple(json.loads(ids)), ts)
            for qid, delta, ids, ts in rows
        ]

    def ack(self, ids: Iterable[int]) -> int:
        """保留已确认记录的唯一键，避免提纯重试再次投递。"""
        cursor = self.conn.executemany("""
            UPDATE profile_queue SET acknowledged = 1
            WHERE queue_id = ? AND acknowledged = 0
        """, ((qid,) for qid in ids))
        return cursor.rowcount
