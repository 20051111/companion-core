import sqlite3
from contextlib import closing

from app.profile_queue import ProfileQueue
from app.profile_writer import ProfileDelta


ADD = ProfileDelta('Current_Context', 'add', '住在北京')
UPDATE = ProfileDelta('Current_Context', 'update', '住在上海', previous='住在北京')
REMOVE = ProfileDelta('Current_Context', 'remove', '住在上海')


def test_queue_deduplicates_retries_and_preserves_delivery_order(tmp_path):
    db = tmp_path / 'queue.db'
    with closing(sqlite3.connect(db)) as conn:
        queue = ProfileQueue(conn)
        assert queue.pending() == []
        assert queue.enqueue([ADD, ADD], source_msg_ids=[1, 2], created_at=10) == 1
        assert queue.enqueue([ADD], source_msg_ids=[2, 1], created_at=20) == 0
        assert queue.enqueue([UPDATE, REMOVE], source_msg_ids=[3], created_at=10) == 2
        assert queue.enqueue([ADD], source_msg_ids=[4], created_at=9) == 1
        conn.commit()

    with closing(sqlite3.connect(db)) as conn:
        queue = ProfileQueue(conn)
        rows = queue.pending()
        assert [r.delta for r in rows] == [ADD, UPDATE, REMOVE, ADD]
        assert [r.source_msg_ids for r in rows] == [(1, 2), (3,), (3,), (4,)]
        assert [r.created_at for r in rows] == [10, 10, 10, 9]
        assert len({r.queue_id for r in rows}) == 4
        assert queue.ack(r.queue_id for r in rows[:2]) == 2
        assert queue.ack([rows[0].queue_id]) == 0
        assert queue.enqueue([ADD], source_msg_ids=[1, 2], created_at=30) == 0
        assert queue.pending() == rows[2:]


def test_queue_participates_in_caller_transaction(tmp_path):
    with closing(sqlite3.connect(tmp_path / 'queue.db')) as conn:
        conn.execute('CREATE TABLE batches (id INTEGER PRIMARY KEY)')
        conn.execute('INSERT INTO batches VALUES (1)')
        queue = ProfileQueue(conn)
        queue.enqueue([ADD], source_msg_ids=[1], created_at=10)
        conn.rollback()
        assert conn.execute('SELECT * FROM batches').fetchall() == []
        queue = ProfileQueue(conn)
        assert queue.pending() == []
        queue.enqueue([ADD], source_msg_ids=[1], created_at=10)
        conn.commit()
        original = queue.pending()
        assert len(original) == 1
        queue.ack([original[0].queue_id])
        queue.enqueue([UPDATE], source_msg_ids=[2], created_at=11)
        conn.rollback()
        assert queue.pending() == original
