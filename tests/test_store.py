"""Stage 1 acceptance tests for the SQLite store."""

import logging
import sqlite3
from contextlib import closing
from itertools import count

import numpy as np
import pytest

from app.config import load_config
from app.rawlog import RawLog
from app.store import Store, StoreError, _SCHEMA


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "episodic.db"


@pytest.fixture
def fake_clock():
    return count(1765082340).__next__


@pytest.fixture
def categories(example_yaml_path, tmp_path):
    return load_config(example_yaml_path, repo_root=tmp_path).pager.categories


@pytest.fixture
def store(db_path, fake_clock, categories):
    with Store(db_path, categories=categories, clock=fake_clock) as opened:
        yield opened


@pytest.fixture
def vector():
    return np.array([1.0, 0.0], dtype=np.float32)


def _schema(db_path):
    with closing(sqlite3.connect(db_path)) as conn:
        return tuple(
            [row[1:] for row in conn.execute(f"PRAGMA table_info({table})")]
            for table in ("memories", "system_state")
        )


def test_schema_matches_architecture(store, db_path):
    assert _schema(db_path) == ([
        ("id", "TEXT", 0, None, 1),
        ("fact_text", "TEXT", 1, None, 0),
        ("embedding", "BLOB", 1, None, 0),
        ("category", "TEXT", 0, "'fact'", 0),
        ("importance", "INTEGER", 0, "3", 0),
        ("created_at", "INTEGER", 1, None, 0),
        ("last_accessed", "INTEGER", 1, None, 0),
        ("access_count", "INTEGER", 0, "0", 0),
        ("channel", "TEXT", 1, "'event'", 0),
        ("chunk_id", "TEXT", 0, None, 0),
        ("ts", "INTEGER", 0, None, 0),
        ("aliases", "TEXT", 1, "'[]'", 0),
        ("term", "TEXT", 0, None, 0),
    ], [
        ("key", "TEXT", 0, None, 1),
        ("value", "TEXT", 1, None, 0),
    ])
    with closing(sqlite3.connect(db_path)) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone() == ("wal",)


def test_schema_init_is_idempotent(db_path, categories, vector):
    with Store(db_path, categories=categories) as first:
        identifier = first.insert("original", vector)
        before_schema = _schema(db_path)
    with Store(db_path, categories=categories) as second:
        assert _schema(db_path) == before_schema
        assert second.count() == 1
        assert second.get(identifier).fact_text == "original"
        np.testing.assert_array_equal(second.get(identifier).embedding, vector)


@pytest.mark.parametrize("has_channel_columns", [False, True], ids=["v0.1", "B3.1"])
def test_legacy_schema_migration_is_idempotent(
    store, db_path, tmp_path, categories, vector, has_channel_columns,
):
    legacy_path = tmp_path / "legacy.db"
    old_rows = [
        ("old-a", "旧记忆", vector.tobytes(), "fact", 5, 100, 200, 4),
        ("old-b", "another", vector[::-1].tobytes(), "fact", 1, 300, 300, 0),
    ]
    with closing(sqlite3.connect(legacy_path)) as conn:
        conn.executescript("""
            CREATE TABLE system_state (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE memories (
                id TEXT PRIMARY KEY,
                fact_text TEXT NOT NULL,
                embedding BLOB NOT NULL,
                category TEXT DEFAULT 'fact',
                importance INTEGER DEFAULT 3,
                created_at INTEGER NOT NULL,
                last_accessed INTEGER NOT NULL,
                access_count INTEGER DEFAULT 0
            );
        """)
        conn.executemany("INSERT INTO memories VALUES (?, ?, ?, ?, ?, ?, ?, ?)", old_rows)
        if has_channel_columns:
            conn.executescript("""
                ALTER TABLE memories ADD COLUMN channel TEXT NOT NULL DEFAULT 'event';
                ALTER TABLE memories ADD COLUMN chunk_id TEXT;
                ALTER TABLE memories ADD COLUMN ts INTEGER;
                ALTER TABLE memories ADD COLUMN aliases TEXT NOT NULL DEFAULT '[]';
            """)
        conn.commit()

    fresh_path = tmp_path / "create-only.db"
    with closing(sqlite3.connect(fresh_path)) as conn:
        conn.executescript(_SCHEMA)
        fresh_info = conn.execute("PRAGMA table_info(memories)").fetchall()
    fresh_schema = _schema(db_path)
    for _ in range(3):  # Migrate, then close and reopen twice.
        with Store(legacy_path, categories=categories) as migrated:
            assert _schema(legacy_path) == fresh_schema
            assert migrated.count() == len(old_rows)
            for record in migrated.all_memories():
                assert (record.channel, record.chunk_id, record.ts, record.aliases, record.term) == (
                    "event", None, None, "[]", None,
                )
            with closing(sqlite3.connect(legacy_path)) as conn:
                migrated_info = conn.execute("PRAGMA table_info(memories)").fetchall()
                assert migrated_info == fresh_info
                assert [row[1] for row in migrated_info].count("term") == 1
                assert conn.execute(
                    "SELECT id, fact_text, embedding, category, importance, created_at, "
                    "last_accessed, access_count FROM memories ORDER BY id"
                ).fetchall() == old_rows


def test_fresh_create_schema_matches_initialized_store(store, db_path, tmp_path):
    fresh_path = tmp_path / "create-only.db"
    with closing(sqlite3.connect(fresh_path)) as conn:
        conn.executescript(_SCHEMA)
    assert _schema(fresh_path) == _schema(db_path)


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        (dict(channel="event", chunk_id="abc123", ts=1765121400, aliases='["x"]'),
         ("event", "abc123", 1765121400, '["x"]', None)),
        ({}, ("event", None, None, "[]", None)),
        (dict(channel="glossary", term="  火星 Mars  "),
         ("glossary", None, None, "[]", "  火星 Mars  ")),
    ],
)
def test_insert_memory_channel_fields(store, db_path, vector, kwargs, expected):
    identifier = store.insert("event", vector, **kwargs)
    record = store.get(identifier)
    assert (record.channel, record.chunk_id, record.ts, record.aliases, record.term) == expected
    with closing(sqlite3.connect(db_path)) as conn:
        assert conn.execute("SELECT term FROM memories WHERE id = ?", (identifier,)).fetchone() == (expected[-1],)


def test_category_enum_from_config(store, categories, tmp_path, vector):
    assert store.categories == categories
    identifier = store.insert("valid", vector, category="fact")
    assert store.get(identifier).category == "fact"
    with pytest.raises(StoreError):
        store.insert("invalid", vector, category="other")
    with Store(tmp_path / "restricted" / "episodic.db", categories=("fact",)) as restricted:
        with pytest.raises(StoreError):
            restricted.insert("invalid", vector, category="principle")


@pytest.mark.parametrize("categories", [(), ("fact", "fact")])
def test_categories_reject_empty_or_duplicates(db_path, categories):
    with pytest.raises(StoreError):
        Store(db_path, categories=categories)
    assert not db_path.exists()


def test_importance_bounds(store, vector):
    for importance in (1, 5):
        identifier = store.insert("valid", vector, importance=importance)
        assert store.get(identifier).importance == importance
    for importance in (0, 6, True):
        with pytest.raises(StoreError):
            store.insert("invalid", vector, importance=importance)
    assert store.count() == 2


def test_embedding_roundtrip(store, db_path):
    vector = np.random.default_rng(0).normal(size=1024).astype(np.float32)
    identifier = store.insert("vector", vector)
    with closing(sqlite3.connect(db_path)) as conn:
        blob, = conn.execute("SELECT embedding FROM memories WHERE id = ?", (identifier,)).fetchone()
    assert isinstance(blob, bytes)
    np.testing.assert_array_equal(np.frombuffer(blob, dtype=np.float32), vector)
    readback = store.get(identifier).embedding
    assert readback.dtype == np.float32
    assert readback.shape == (1024,)
    assert np.allclose(readback, vector, rtol=1e-6, atol=0)
    assert abs(np.linalg.norm(readback) - np.linalg.norm(vector)) <= 1e-6


@pytest.mark.parametrize("embedding", [np.zeros((1, 2)), np.array([]), None])
def test_embedding_rejects_bad_shape(store, embedding):
    with pytest.raises(StoreError):
        store.insert("invalid", embedding)
    assert store.count() == 0


def test_get_all_count_update_delete(store, vector):
    identifier = store.insert("before", vector, memory_id="z")
    store.insert("tie", vector, created_at=1765082340, memory_id="b")
    store.insert("earliest", vector, created_at=1, memory_id="c")
    assert store.count() == 3
    assert [m.id for m in store.all_memories()] == ["c", "b", "z"]
    record = store.get(identifier)
    assert record.id == "z"
    assert record.fact_text == "before"
    np.testing.assert_array_equal(record.embedding, vector)
    assert record.category == "fact"
    assert record.importance == 3
    assert record.created_at == record.last_accessed == 1765082340
    assert record.access_count == 0
    store.update_fact(identifier, "text only")
    np.testing.assert_array_equal(store.get(identifier).embedding, vector)
    replacement = np.array([0, 1], dtype=np.float64)
    store.update_fact(identifier, "after", replacement)
    updated = store.get(identifier)
    assert updated.fact_text == "after"
    np.testing.assert_array_equal(updated.embedding, replacement)
    assert updated.embedding.dtype == np.float32
    assert updated.created_at == record.created_at
    assert updated.last_accessed == record.last_accessed
    assert updated.access_count == record.access_count
    with pytest.raises(StoreError):
        store.update_fact("missing", "x")
    store.delete(identifier)
    assert store.count() == 2
    assert store.get(identifier) is None


def test_mark_accessed_increments(store, vector):
    id1 = store.insert("one", vector, created_at=1)
    id2 = store.insert("two", vector, created_at=2)
    id3 = store.insert("three", vector, created_at=3)
    store.mark_accessed([id1, id2], accessed_at=999)
    for identifier in (id1, id2):
        record = store.get(identifier)
        assert record.last_accessed == 999
        assert record.access_count == 1
    store.mark_accessed([id1])
    assert store.get(id1).last_accessed == 1765082340
    assert store.get(id1).access_count == 2
    with pytest.raises(StoreError):
        store.mark_accessed([id1, "missing"], accessed_at=1000)
    assert store.get(id1).last_accessed == 1765082340
    assert store.get(id1).access_count == 2
    assert store.get(id2).access_count == 1
    store.mark_accessed([id3], accessed_at=0)
    assert store.get(id3).last_accessed == 0


def test_cursor_boundaries(db_path, categories):
    with Store(db_path, categories=categories) as store:
        assert store.get_active_cursor() == 0
        store.set_active_cursor(2)
        assert store.get_active_cursor() == 2
        for invalid in (-1, True, "3"):
            with pytest.raises(StoreError):
                store.set_active_cursor(invalid)
    with Store(db_path, categories=categories) as reopened:
        assert reopened.get_active_cursor() == 2


def test_active_cursor_roundtrip_filters_log(store, tmp_path, fake_clock):
    log = RawLog(tmp_path / "raw_logs.jsonl", clock=fake_clock)
    records = [log.append("user", str(i)) for i in range(4)]
    for cursor, expected in [(0, records), (2, records[2:]), (4, [])]:
        store.set_active_cursor(cursor)
        assert log.active_window(store.get_active_cursor()) == expected


def test_context_manager_closes(db_path, categories):
    with Store(db_path, categories=categories) as store:
        assert not store.closed
    assert store.closed
    with pytest.raises(StoreError, match="closed"):
        store.count()


def test_no_print_no_third_party_logging(repo_root):
    source = (repo_root / "app" / "store.py").read_text(encoding="utf-8")
    assert all(token not in source for token in ("print(", "loguru", "structlog", "logbook"))


def test_fts_schema_and_trigram_tokenizer(store, vector):
    assert store.fts_available is True
    with pytest.raises(AttributeError):
        store.fts_available = False
    conn = store._conn
    (schema,) = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'memories_fts'"
    ).fetchone()
    assert schema.startswith("CREATE VIRTUAL TABLE")
    assert "USING fts5(term, aliases, fact_text, id UNINDEXED, tokenize='trigram')" in schema
    assert [row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'trigger' AND tbl_name = 'memories' ORDER BY name"
    )] == ["memories_fts_delete", "memories_fts_insert", "memories_fts_update"]

    identifier = store.insert("设备定义", vector, term="星际飞船")
    assert store.fts_match_ids("际飞船") == {identifier}
    assert not conn.execute(
        "SELECT id FROM memories_fts WHERE memories_fts MATCH ?", ('"飞船"',)
    ).fetchall()
    statements = []
    conn.set_trace_callback(statements.append)
    try:
        for query in ('飞船 * (^"火星")', "", "  "):
            assert store.fts_match_ids(query) == set()
    finally:
        conn.set_trace_callback(None)
    assert statements == []


def _assert_fts_synced(store):
    conn = store._conn
    assert [tuple(row) for row in conn.execute(
        "SELECT rowid, term, aliases, fact_text, id FROM memories_fts ORDER BY rowid"
    )] == [tuple(row) for row in conn.execute(
        "SELECT rowid, coalesce(term, ''), coalesce(aliases, ''), fact_text, id FROM memories ORDER BY rowid"
    )]


def test_fts_tracks_all_memory_write_paths(store, vector):
    identifier = store.insert("遥测记录", vector, term="星际飞船", aliases='["巡航者"]', channel="glossary")
    _assert_fts_synced(store)
    for query in ("际飞船", "巡航者", "遥测记录"):
        assert store.fts_match_ids(query) == {identifier}

    store.update_fact(identifier, "轨道参数")
    _assert_fts_synced(store)
    assert store.fts_match_ids("遥测记录") == set()
    assert store.fts_match_ids("轨道参数") == {identifier}

    with store._conn:
        store._conn.execute(
            "UPDATE memories SET term = ?, aliases = ?, fact_text = ? WHERE id = ?",
            ("深空探测器", '["开拓者"]', "新任务简报", identifier),
        )
    _assert_fts_synced(store)
    for query in ("深空探测器", "开拓者", "任务简报"):
        assert store.fts_match_ids(query) == {identifier}
    assert store.fts_match_ids("际飞船 巡航者 轨道参数") == set()

    store.delete(identifier)
    _assert_fts_synced(store)
    assert store.fts_match_ids("深空探测器 开拓者 任务简报") == set()


def test_fts_backfills_preexisting_memories(db_path, categories, vector):
    with closing(sqlite3.connect(db_path)) as conn:
        conn.executescript(_SCHEMA)
        conn.execute(
            "INSERT INTO memories (id, fact_text, embedding, created_at, last_accessed) VALUES (?, ?, ?, ?, ?)",
            ("legacy", "往期归档", vector.tobytes(), 1, 1),
        )
        conn.commit()
        assert conn.execute("SELECT name FROM sqlite_master WHERE name = 'memories_fts'").fetchone() is None

    with Store(db_path, categories=categories) as reopened:
        assert reopened.fts_available
        _assert_fts_synced(reopened)
        assert reopened.fts_match_ids("往期归档") == {"legacy"}


def test_fts_rebuilds_when_counts_differ(db_path, categories, vector):
    with Store(db_path, categories=categories) as store:
        first = store.insert("星际飞船", vector)
        second = store.insert("深空探测器", vector)
        with store._conn:
            store._conn.execute("DELETE FROM memories_fts WHERE id = ?", (first,))
            store._conn.execute("UPDATE memories_fts SET fact_text = '错误文本' WHERE id = ?", (second,))

    with Store(db_path, categories=categories) as reopened:
        _assert_fts_synced(reopened)
        assert reopened.fts_match_ids("星际飞船 深空探测器") == {first, second}
        assert reopened.fts_match_ids("错误文本") == set()


@pytest.mark.parametrize("error", ["no such module: fts5", "no such tokenizer: trigram"])
@pytest.mark.parametrize("preindexed", [False, True], ids=["new-db", "existing-index"])
def test_fts_downgrades_when_sqlite_lacks_support(
    db_path, categories, vector, monkeypatch, caplog, error, preindexed,
):
    if preindexed:
        with Store(db_path, categories=categories) as store:
            store.insert("旧任务简报", vector, memory_id="existing")

    class LimitedConnection(sqlite3.Connection):
        def execute(self, sql, parameters=()):
            probing = (
                sql == "SELECT COUNT(*) FROM memories_fts" if preindexed
                else sql.lstrip().startswith("CREATE VIRTUAL TABLE")
            )
            if probing:
                raise sqlite3.OperationalError(error)
            return super().execute(sql, parameters)

    connect = sqlite3.connect
    with monkeypatch.context() as patch:
        patch.setattr(sqlite3, "connect", lambda *a, **kw: connect(*a, **kw, factory=LimitedConnection))
        with caplog.at_level("WARNING", logger="app.store"), Store(db_path, categories=categories) as store:
            assert store.fts_available is False
            assert store.fts_match_ids("任务简报") == set()
            conn = store._conn
            assert conn.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'").fetchall() == []
            assert (conn.execute(
                "SELECT name FROM sqlite_master WHERE name = 'memories_fts'"
            ).fetchone() is not None) == preindexed
            temporary = store.insert("普通记忆", vector)
            store.update_fact(temporary, "临时记忆")
            assert store.get(temporary).fact_text == "临时记忆"
            store.delete(temporary)
            assert store.count() == int(preindexed)
            if preindexed:
                store.update_fact("existing", "新事件通报")

    assert caplog.record_tuples == [
        ("app.store", logging.WARNING, f"Memory FTS5 unavailable; using vector-only retrieval: {error}")
    ]
    if preindexed:
        with Store(db_path, categories=categories) as reopened:
            _assert_fts_synced(reopened)
            assert reopened.fts_match_ids("旧任务简报") == set()
            assert reopened.fts_match_ids("新事件通报") == {"existing"}
