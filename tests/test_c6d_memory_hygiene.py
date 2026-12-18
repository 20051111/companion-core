"""C6d② 内核记忆卫生：过期/失效记忆归档与召回隔离。

全部离线、``tmp_path`` 隔离、FakeEmbedder、零真实网络 / LLM / embedding、零触碰真实
``memory/`` 与 ``data/``。钉死本 Stage 的契约：

1. 清扫开关不落配置，完全由 ``archive_expired(enabled=...)`` 显式入参驱动；缺省（关闭）时
   是纯空操作：不写库、召回结果与提纯去重结果与「从不调用」的基线一致；
2. 开启后只有「event 通道 + 已过期 + 重要度不高于阈值」的行被归档，``archived_at`` /
   ``archive_reason`` 落旁挂表；近期行、glossary 行、高重要度行保持活跃；
3. 归档行不再出现在 ``active_memories()`` 与 ``Retriever.search()`` 命中中，也不会被提纯去重
   扫描或 glossary 词条 upsert 扫描复活；
4. ``restore_memories()`` 可恢复，恢复后重新可召回；
5. 老库兼容：``memories`` 表结构与基线逐列一致（归档标记存旁挂表 ``memory_archive``），旧
   schema 建库后 ``Store`` 正常打开、既有行可读、归档 API 可用；
6. 非法参数（空 id 列表、非整数时间、未知 id 等）抛 ``StoreError``，且同批事务整体回滚。
"""

from __future__ import annotations

import sqlite3
from contextlib import closing

import numpy as np
import pytest

from app.config import load_config
from app.embedder import FakeEmbedder
from app.llm import FakeClient
from app.memory_pager import MemoryPager
from app.rawlog import RawLog
from app.retrieval import Retriever
from app.store import Store, StoreError

NOW = 1765121400
DAY = 86400
DIM = 8
FACT = "用户喜欢喝拿铁"
TERM = "晨间盘点"

_OLD_MEMORIES_SCHEMA = """
CREATE TABLE memories (
    id TEXT PRIMARY KEY,
    fact_text TEXT NOT NULL,
    embedding BLOB NOT NULL,
    category TEXT DEFAULT 'fact',
    importance INTEGER DEFAULT 3,
    created_at INTEGER NOT NULL,
    last_accessed INTEGER NOT NULL,
    access_count INTEGER DEFAULT 0,
    channel TEXT NOT NULL DEFAULT 'event',
    chunk_id TEXT,
    ts INTEGER,
    aliases TEXT NOT NULL DEFAULT '[]',
    term TEXT
);
"""


def _archive_rows(store):
    """Rows of the side table, empty while nothing was ever archived."""
    conn = store._conn
    assert conn is not None
    return [
        tuple(row) for row in conn.execute(
            "SELECT memory_id, archived_at, archive_reason FROM memory_archive ORDER BY memory_id"
        )
    ]


def _clock() -> int:
    return NOW


def _world(root, example_yaml_path):
    """Build an isolated store / retriever / pager triple under ``root``."""
    root.mkdir(parents=True, exist_ok=True)
    cfg = load_config(example_yaml_path, repo_root=root)
    store = Store(root / "episodic.db", categories=cfg.pager.categories, clock=_clock)
    embedder = FakeEmbedder(DIM)
    retriever = Retriever(
        store=store, embedder=embedder, retrieval_cfg=cfg.retrieval, clock=_clock,
    )
    pager = MemoryPager(
        raw_log=RawLog(root / "raw_logs.jsonl", clock=_clock),
        store=store, embedder=embedder, client=FakeClient(["[]"]),
        config=cfg, clock=_clock, purify_instruction="提纯指令（单测占位）",
    )
    return cfg, store, embedder, retriever, pager


def _seed(store, embedder, *, text, memory_id, age_days=0, channel="event",
          importance=3, term=None, aliases="[]"):
    created_at = NOW - age_days * DAY
    return store.insert(
        text, embedder.embed([text])[0],
        category="fact", importance=importance, memory_id=memory_id,
        created_at=created_at, channel=channel, term=term, aliases=aliases,
    )


def _rows(store):
    return [
        (
            m.id, m.fact_text, m.category, m.importance, m.created_at, m.last_accessed,
            m.access_count, m.channel, m.chunk_id, m.ts, m.aliases, m.term,
            m.archived_at, m.archive_reason,
        )
        for m in store.all_memories()
    ]


def _hit_ids(retriever, query):
    return [(hit.memory.id, hit.channel, round(hit.score, 9)) for hit in
            retriever.search(query, mark_accessed=False)]


def _store_facts(store, pager, facts, fact_ts=NOW):
    conn = store._conn
    assert conn is not None
    inserted, updated, _records = pager._store_facts(conn, facts, fact_ts)
    conn.commit()
    return inserted, updated


def _event_fact(fact=FACT):
    return {"channel": "event", "fact": fact, "category": "fact", "importance": 3, "ts": ""}


def _glossary_fact():
    return {
        "channel": "glossary", "fact": "", "category": "fact", "importance": 3, "ts": "",
        "term": TERM, "aliases": [], "definition": "用户为每天早晨回顾待办事项起的名字",
    }


# --------------------------------------------------------------------------- #
# 1) 关闭态：archive_expired() 纯空操作，召回与提纯去重与基线一致
# --------------------------------------------------------------------------- #


def test_closed_state_sweep_is_a_no_op_and_matches_baseline(tmp_path, example_yaml_path):
    baseline_cfg, baseline_store, baseline_embedder, baseline_retriever, baseline_pager = _world(
        tmp_path / "baseline", example_yaml_path,
    )
    off_cfg, off_store, off_embedder, off_retriever, off_pager = _world(
        tmp_path / "off", example_yaml_path,
    )
    try:
        # 清扫开关不落配置：模板与 schema 里没有该字段，缺省即关闭。
        assert not hasattr(baseline_cfg.pager, "memory_hygiene_enabled")
        assert not hasattr(off_cfg.pager, "memory_hygiene_enabled")

        for store, embedder, pager in (
            (baseline_store, baseline_embedder, baseline_pager),
            (off_store, off_embedder, off_pager),
        ):
            stamped = pager._stamp_date(FACT, NOW)
            _seed(store, embedder, text=stamped, memory_id="evt", age_days=400, importance=2)
            _seed(store, embedder, text="近期事件", memory_id="recent", age_days=1)

        before = _rows(off_store)
        assert off_pager.archive_expired() == ()
        assert off_pager.archive_expired(enabled=False) == ()
        assert _rows(off_store) == before
        assert _archive_rows(off_store) == []
        assert all(row[-2] is None and row[-1] is None for row in _rows(off_store))

        # 召回结果与基线逐项一致（含分数）。
        query = off_pager._stamp_date(FACT, NOW)
        assert _hit_ids(off_retriever, query) == _hit_ids(baseline_retriever, query)

        # 提纯去重结果与基线一致：命中的仍是那条活跃旧行。
        off_result = _store_facts(off_store, off_pager, [_event_fact()])
        baseline_result = _store_facts(baseline_store, baseline_pager, [_event_fact()])
        assert off_result[1] == baseline_result[1] == ["evt"]
        assert len(off_result[0]) == len(baseline_result[0]) == 0
    finally:
        baseline_store.close()
        off_store.close()


# --------------------------------------------------------------------------- #
# 2) 开启态：只归档过期、低重要度的 event 行
# --------------------------------------------------------------------------- #


def test_enabled_sweep_archives_only_expired_low_importance_events(tmp_path, example_yaml_path):
    _cfg, store, embedder, _retriever, pager = _world(tmp_path, example_yaml_path)
    try:
        _seed(store, embedder, text="过期低重要度", memory_id="expired_low", age_days=400, importance=2)
        _seed(store, embedder, text="过期临界重要度", memory_id="expired_edge", age_days=400, importance=3)
        _seed(store, embedder, text="近期事件", memory_id="recent", age_days=1, importance=2)
        _seed(store, embedder, text="词条行", memory_id="glossary", age_days=400,
              channel="glossary", importance=1, term=TERM)
        _seed(store, embedder, text="过期高重要度", memory_id="important", age_days=400, importance=5)

        archived = pager.archive_expired(enabled=True, expire_days=180, max_importance=3)
        assert sorted(archived) == ["expired_edge", "expired_low"]
        for memory_id in archived:
            memory = store.get(memory_id)
            assert memory.archived_at == NOW
            assert memory.archive_reason == "expired"
        for memory_id in ("recent", "glossary", "important"):
            memory = store.get(memory_id)
            assert memory.archived_at is None
            assert memory.archive_reason is None

        assert store.count() == 5
        assert {m.id for m in store.active_memories()} == {"recent", "glossary", "important"}

        # 幂等：已归档的行不会被再次扫描。
        assert pager.archive_expired(enabled=True, expire_days=180, max_importance=3) == ()
    finally:
        store.close()


def test_sweep_honours_explicit_thresholds(tmp_path, example_yaml_path):
    _cfg, store, embedder, _retriever, pager = _world(tmp_path, example_yaml_path)
    try:
        _seed(store, embedder, text="过期高重要度", memory_id="important", age_days=400, importance=5)
        _seed(store, embedder, text="过期低重要度", memory_id="low", age_days=400, importance=1)
        _seed(store, embedder, text="中期事件", memory_id="mid", age_days=100, importance=1)

        # 默认阈值（180 天 / 重要度 <= 3）：只命中 400 天的低重要度行。
        assert pager.archive_expired(enabled=True) == ("low",)
        # 显式放宽重要度阈值：400 天的高重要度行也可被归档。
        assert pager.archive_expired(enabled=True, expire_days=180, max_importance=5) == ("important",)
        # 显式收紧过期天数：100 天的行也算过期。
        assert pager.archive_expired(enabled=True, expire_days=50, max_importance=3) == ("mid",)
        assert {m.id for m in store.active_memories()} == set()
        assert sorted(row[0] for row in _archive_rows(store)) == ["important", "low", "mid"]
    finally:
        store.close()


def test_sweep_is_skipped_when_store_is_closed(tmp_path, example_yaml_path):
    _cfg, store, _embedder, _retriever, pager = _world(tmp_path, example_yaml_path)
    store.close()
    assert pager.archive_expired() == ()
    assert pager.archive_expired(enabled=True) == ()


# --------------------------------------------------------------------------- #
# 3) 归档行退出召回与提纯去重 / 词条 upsert 扫描
# --------------------------------------------------------------------------- #


def test_archived_rows_leave_recall_and_dedup_scans(tmp_path, example_yaml_path):
    _cfg, store, embedder, retriever, pager = _world(tmp_path, example_yaml_path)
    try:
        stamped = pager._stamp_date(FACT, NOW)
        _seed(store, embedder, text=stamped, memory_id="evt", age_days=10)
        _seed(store, embedder, text="词条行", memory_id="gloss", channel="glossary", term=TERM)

        assert "evt" in {hit.memory.id for hit in retriever.search(stamped, mark_accessed=False)}

        store.archive_memories(["evt", "gloss"], archived_at=NOW - 5, reason="manual")

        assert {m.id for m in store.active_memories()} == set()
        assert store.count() == 2
        assert "evt" not in {hit.memory.id for hit in retriever.search(stamped, mark_accessed=False)}
        assert "gloss" not in {hit.memory.id for hit in retriever.search(stamped, mark_accessed=False)}

        # 提纯去重扫描：与归档行完全同文本的事实必须插入新行，不得复活归档行。
        inserted, updated = _store_facts(store, pager, [_event_fact()])
        assert updated == []
        assert len(inserted) == 1
        assert inserted[0] != "evt"
        archived_row = store.get("evt")
        assert archived_row.archived_at == NOW - 5
        assert archived_row.archive_reason == "manual"
        assert archived_row.fact_text == stamped

        # 词条 upsert 扫描：同 term 的归档词条不得被覆盖复活。
        inserted_terms, updated_terms = _store_facts(store, pager, [_glossary_fact()])
        assert updated_terms == []
        assert len(inserted_terms) == 1
        assert inserted_terms[0] != "gloss"
        glossary_row = store.get("gloss")
        assert glossary_row.archived_at == NOW - 5
        assert glossary_row.fact_text == "词条行"
    finally:
        store.close()


# --------------------------------------------------------------------------- #
# 4) 恢复
# --------------------------------------------------------------------------- #


def test_restore_makes_memories_recallable_again(tmp_path, example_yaml_path):
    _cfg, store, embedder, retriever, pager = _world(tmp_path, example_yaml_path)
    try:
        stamped = pager._stamp_date(FACT, NOW)
        _seed(store, embedder, text=stamped, memory_id="evt", age_days=10)
        store.archive_memories(["evt"], archived_at=NOW - 5, reason="expired")
        assert {m.id for m in store.active_memories()} == set()

        store.restore_memories(["evt"])
        memory = store.get("evt")
        assert memory.archived_at is None
        assert memory.archive_reason is None
        assert [m.id for m in store.active_memories()] == ["evt"]
        assert "evt" in {hit.memory.id for hit in retriever.search(stamped, mark_accessed=False)}

        # 恢复后的行重新参与提纯去重。
        inserted, updated = _store_facts(store, pager, [_event_fact()])
        assert updated == ["evt"]
        assert inserted == []
    finally:
        store.close()


def test_delete_clears_archive_marker(tmp_path, example_yaml_path):
    _cfg, store, embedder, _retriever, _pager = _world(tmp_path, example_yaml_path)
    try:
        _seed(store, embedder, text="事件", memory_id="evt")
        store.archive_memories(["evt"], archived_at=NOW, reason="manual")
        assert _archive_rows(store) == [("evt", NOW, "manual")]
        store.delete("evt")
        assert store.get("evt") is None
        assert _archive_rows(store) == []
    finally:
        store.close()


# --------------------------------------------------------------------------- #
# 5) 老库兼容：旧 schema 无旁挂表
# --------------------------------------------------------------------------- #


def test_legacy_database_without_archive_columns_still_works(tmp_path, example_yaml_path):
    db_path = tmp_path / "legacy.db"
    cfg = load_config(example_yaml_path, repo_root=tmp_path)
    vector = np.zeros(DIM, dtype=np.float32)
    vector[0] = 1.0
    with closing(sqlite3.connect(db_path)) as conn:
        conn.executescript(_OLD_MEMORIES_SCHEMA)
        conn.execute(
            "INSERT INTO memories (id, fact_text, embedding, category, importance, created_at, "
            "last_accessed, access_count, channel) VALUES (?, ?, ?, 'fact', 3, ?, ?, 0, 'event')",
            ("legacy", "老库里的旧记忆", vector.tobytes(), NOW - 400 * DAY, NOW - 400 * DAY),
        )
        conn.commit()

    store = Store(db_path, categories=cfg.pager.categories, clock=_clock)
    try:
        # memories 表结构与基线逐列一致：归档标记只在旁挂表里。
        conn = store._conn
        assert conn is not None
        columns = [row[1] for row in conn.execute("PRAGMA table_info(memories)")]
        assert columns == [
            "id", "fact_text", "embedding", "category", "importance", "created_at",
            "last_accessed", "access_count", "channel", "chunk_id", "ts", "aliases", "term",
        ]
        assert conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'memory_archive'"
        ).fetchone() is not None

        memory = store.get("legacy")
        assert memory is not None
        assert memory.fact_text == "老库里的旧记忆"
        assert memory.archived_at is None
        assert memory.archive_reason is None
        assert [m.id for m in store.active_memories()] == ["legacy"]
        assert _archive_rows(store) == []

        store.archive_memories(["legacy"], archived_at=NOW, reason="expired")
        assert store.get("legacy").archived_at == NOW
        assert [m.id for m in store.active_memories()] == []
        assert _archive_rows(store) == [("legacy", NOW, "expired")]

        store.restore_memories(["legacy"])
        assert [m.id for m in store.active_memories()] == ["legacy"]
        assert _archive_rows(store) == []
    finally:
        store.close()


# --------------------------------------------------------------------------- #
# 6) 非法参数
# --------------------------------------------------------------------------- #


def test_invalid_archive_arguments_raise_store_error(tmp_path, example_yaml_path):
    _cfg, store, embedder, _retriever, _pager = _world(tmp_path, example_yaml_path)
    try:
        _seed(store, embedder, text="事件", memory_id="evt")

        for bad_ids in ([], "evt", b"evt", [""]):
            with pytest.raises(StoreError):
                store.archive_memories(bad_ids)
            with pytest.raises(StoreError):
                store.restore_memories(bad_ids)

        for bad_time in ("now", 1.5, True, object()):
            with pytest.raises(StoreError):
                store.archive_memories(["evt"], archived_at=bad_time)

        with pytest.raises(StoreError):
            store.archive_memories(["evt"], reason=123)
        with pytest.raises(StoreError):
            store.archive_memories(["missing"])
        with pytest.raises(StoreError):
            store.restore_memories(["missing"])

        # 同批事务整体回滚：合法 id 不得因同批的未知 id 被部分归档。
        with pytest.raises(StoreError):
            store.archive_memories(["evt", "missing"])
        assert store.get("evt").archived_at is None
        assert [m.id for m in store.active_memories()] == ["evt"]
    finally:
        store.close()
