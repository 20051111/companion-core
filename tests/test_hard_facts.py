"""C7a Stage 1：独立硬事实存储（``app/hard_facts.py``）契约测试。

全部离线：``tmp_path`` 内的独立 SQLite、``sqlite3.Row``、固定时间，零真实网络 / LLM /
embedding，零触碰真实 ``memory/`` 与 ``data/``。钉死本 Stage 的契约：

1. ``HardFactStore(conn)`` 必须显式初始化才建表；不启用时 ``Store`` 不产生
   ``hard_facts`` / ``hard_fact_archive``，``memories`` 链路不受影响；
2. ``upsert`` 新建 / 同 ID 更新 / 未知 ID 拒绝；``invalidate`` 幂等且拒绝未知 ID；
3. ``hard_fact_archive`` 是只增的完整版本快照（插入与每次真实更新各留一行）；
4. 变更不自行提交：调用方事务回滚后事实行与归档行一并消失；构造也不得提交调用方事务；
5. ``list_active`` 限量且只返回 active；``upcoming`` 的时间边界、排序、过期与失效过滤；
6. 关闭连接重开后数据保留。
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing

import numpy as np
import pytest

from app.hard_facts import HARD_FACT_KINDS, HardFact, HardFactStore
from app.store import Store

NOW = 1765121400
HOUR = 3600
DAY = 86400

_FIELDS = (
    "fact_id, kind, text, status, target_time, valid_until, "
    "reminded, created_at, updated_at, source_msg_ids"
)


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "hard_facts.db"


@pytest.fixture
def conn(db_path):
    # isolation_level=None：自动提交，事务完全由调用方显式 BEGIN/ROLLBACK 控制。
    with closing(sqlite3.connect(db_path, isolation_level=None)) as connection:
        connection.row_factory = sqlite3.Row
        yield connection


@pytest.fixture
def facts(conn):
    return HardFactStore(conn)


def _archive(conn, fact_id=None):
    sql = f"SELECT archive_id, {_FIELDS} FROM hard_fact_archive"
    params: tuple = ()
    if fact_id is not None:
        sql += " WHERE fact_id = ?"
        params = (fact_id,)
    return conn.execute(sql + " ORDER BY archive_id", params).fetchall()


def _snapshot(row) -> tuple:
    """把归档行转成与 :class:`HardFact` 同序的可比较元组。"""
    return (*row[1:-1], tuple(json.loads(row["source_msg_ids"])))


def _as_tuple(fact: HardFact) -> tuple:
    return (
        fact.fact_id, fact.kind, fact.text, fact.status, fact.target_time,
        fact.valid_until, fact.reminded, fact.created_at, fact.updated_at,
        fact.source_msg_ids,
    )


def _table_names(conn) -> set[str]:
    return {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


# ---------------------------------------------------------------- 新建 / 更新


def test_upsert_creates_active_fact_with_spec_attributes(facts):
    fact = facts.upsert(
        kind="日程约定",
        text="  周五晚上八点一起看电影  ",
        target_time=NOW + DAY,
        valid_until=NOW + 2 * DAY,
        source_msg_ids=[7, 3, 7],
        now=NOW,
    )
    assert isinstance(fact, HardFact)
    assert fact.fact_id
    assert fact.kind == "日程约定"
    assert fact.text == "周五晚上八点一起看电影"
    assert fact.status == "active"
    assert fact.target_time == NOW + DAY
    assert fact.valid_until == NOW + 2 * DAY
    assert fact.reminded == 0
    assert fact.created_at == NOW
    assert fact.updated_at == NOW
    assert fact.source_msg_ids == (3, 7)
    assert facts.get(fact.fact_id) == fact
    # 新建不传 fact_id 时每次都发新 ID。
    other = facts.upsert(kind="短期状态", text="今天在出差", source_msg_ids=[9], now=NOW)
    assert other.fact_id != fact.fact_id


def test_upsert_updates_existing_fact_by_id(facts):
    created = facts.upsert(kind="日程约定", text="周六上午体检", target_time=NOW + DAY,
                           source_msg_ids=[1], now=NOW)
    updated = facts.upsert(fact_id=created.fact_id, kind="日程约定", text="周六上午九点体检",
                           target_time=NOW + DAY, valid_until=NOW + 3 * DAY,
                           source_msg_ids=[1, 2], now=NOW + HOUR)
    assert updated.fact_id == created.fact_id
    assert updated.text == "周六上午九点体检"
    assert updated.valid_until == NOW + 3 * DAY
    assert updated.source_msg_ids == (1, 2)
    assert updated.created_at == NOW  # 创建时间不变
    assert updated.updated_at == NOW + HOUR
    assert facts.get(created.fact_id) == updated


def test_upsert_reactivates_invalidated_fact(facts):
    created = facts.upsert(kind="短期状态", text="这周在加班", source_msg_ids=[1], now=NOW)
    facts.invalidate(created.fact_id, now=NOW + HOUR)
    revived = facts.upsert(fact_id=created.fact_id, kind="短期状态", text="这周还在加班",
                           source_msg_ids=[1], now=NOW + 2 * HOUR)
    assert revived.status == "active"
    assert revived.updated_at == NOW + 2 * HOUR
    assert [fact.fact_id for fact in facts.list_active()] == [created.fact_id]


def test_upsert_rejects_unknown_fact_id(facts):
    with pytest.raises(ValueError):
        facts.upsert(fact_id="missing", kind="短期状态", text="不存在的事实",
                     source_msg_ids=[1], now=NOW)
    assert facts.list_active() == []


def test_upsert_rejects_invalid_payload(facts, conn):
    with pytest.raises(ValueError):
        facts.upsert(kind="随便编的类别", text="x", source_msg_ids=[1], now=NOW)
    with pytest.raises(ValueError):
        facts.upsert(kind="短期状态", text="   ", source_msg_ids=[1], now=NOW)
    with pytest.raises(ValueError):
        facts.upsert(kind="短期状态", text="x", source_msg_ids=[], now=NOW)
    with pytest.raises(ValueError):
        facts.upsert(kind="短期状态", text="x", source_msg_ids=["1"], now=NOW)
    with pytest.raises(ValueError):
        facts.upsert(kind="短期状态", text="x", source_msg_ids=[1], now=NOW + 0.5)
    assert facts.list_active() == []
    assert _archive(conn) == []


def test_upsert_identical_repeat_is_noop(facts, conn):
    created = facts.upsert(kind="短期状态", text="今天在出差", valid_until=NOW + DAY,
                           source_msg_ids=[4], now=NOW)
    again = facts.upsert(fact_id=created.fact_id, kind="短期状态", text="今天在出差",
                         valid_until=NOW + DAY, source_msg_ids=[4], now=NOW + HOUR)
    assert again == created  # 内容未变：updated_at 不推进、归档不新增
    assert len(_archive(conn, created.fact_id)) == 1


# ---------------------------------------------------------------- 失效


def test_invalidate_marks_fact_and_is_idempotent(facts, conn):
    created = facts.upsert(kind="日程约定", text="明天下午三点开会", target_time=NOW + DAY,
                           source_msg_ids=[1], now=NOW)
    first = facts.invalidate(created.fact_id, now=NOW + HOUR)
    assert first.status == "invalidated"
    assert first.updated_at == NOW + HOUR
    assert first.created_at == NOW
    archive_count = len(_archive(conn, created.fact_id))

    second = facts.invalidate(created.fact_id, now=NOW + 2 * HOUR)
    assert second == first  # 重复失效幂等：状态与 updated_at 都不再变化
    assert len(_archive(conn, created.fact_id)) == archive_count
    assert facts.list_active() == []
    assert facts.get(created.fact_id).status == "invalidated"


def test_invalidate_rejects_unknown_fact_id(facts):
    with pytest.raises(ValueError):
        facts.invalidate("missing", now=NOW)


# ---------------------------------------------------------------- 只增归档


def test_archive_keeps_full_append_only_snapshots(facts, conn):
    created = facts.upsert(kind="日程约定", text="周日上午爬山", target_time=NOW + DAY,
                           source_msg_ids=[1], now=NOW)
    updated = facts.upsert(fact_id=created.fact_id, kind="日程约定", text="周日上午九点爬山",
                           target_time=NOW + DAY, source_msg_ids=[1, 2], now=NOW + HOUR)
    facts.invalidate(created.fact_id, now=NOW + 2 * HOUR)

    rows = _archive(conn, created.fact_id)
    assert len(rows) == 3  # 插入 + 更新 + 失效，各留一行完整快照
    assert _snapshot(rows[0]) == _as_tuple(created)
    assert _snapshot(rows[1]) == _as_tuple(updated)
    assert _snapshot(rows[2]) == _as_tuple(facts.get(created.fact_id))
    # 快照列齐全（含 status / reminded / created_at / source_msg_ids）。
    assert set(rows[0].keys()) >= set(_FIELDS.replace(" ", "").split(","))
    # 当前行仍是最新版本，归档不回写事实表。
    assert facts.get(created.fact_id).status == "invalidated"


def test_archive_is_append_only_across_facts(facts, conn):
    first = facts.upsert(kind="短期状态", text="A", source_msg_ids=[1], now=NOW)
    second = facts.upsert(kind="短期状态", text="B", source_msg_ids=[2], now=NOW)
    assert len(_archive(conn, first.fact_id)) == 1
    assert len(_archive(conn, second.fact_id)) == 1
    assert len(_archive(conn)) == 2


# ---------------------------------------------------------------- 事务归属


def test_caller_rollback_discards_fact_and_archive(facts, conn):
    conn.execute("BEGIN")
    fact = facts.upsert(kind="日程约定", text="回滚后不该存在", target_time=NOW + DAY,
                        source_msg_ids=[1], now=NOW)
    assert facts.get(fact.fact_id) is not None
    conn.rollback()
    assert facts.get(fact.fact_id) is None
    assert _archive(conn) == []
    assert facts.list_active() == []


def test_constructor_does_not_commit_caller_transaction(db_path):
    with closing(sqlite3.connect(db_path, isolation_level=None)) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute("CREATE TABLE pending (x INTEGER)")
        connection.execute("BEGIN")
        connection.execute("INSERT INTO pending VALUES (1)")
        HardFactStore(connection)  # 建表不得隐式提交调用方在途事务
        connection.rollback()
        assert connection.execute("SELECT COUNT(*) FROM pending").fetchone()[0] == 0
        assert "hard_facts" not in _table_names(connection)


def test_constructor_is_idempotent(facts, conn):
    created = facts.upsert(kind="短期状态", text="重开也不丢", source_msg_ids=[1], now=NOW)
    reopened = HardFactStore(conn)
    assert reopened.get(created.fact_id) == created


# ---------------------------------------------------------------- active 清单


def test_list_active_limits_and_orders(facts):
    ids = []
    for index in range(5):
        fact = facts.upsert(kind="短期状态", text=f"状态{index}", source_msg_ids=[index],
                            now=NOW + index * HOUR)
        ids.append(fact.fact_id)
    assert [fact.fact_id for fact in facts.list_active()] == list(reversed(ids))  # updated_at DESC
    assert [fact.fact_id for fact in facts.list_active(limit=2)] == list(reversed(ids))[:2]
    assert facts.list_active(limit=0) == []

    facts.invalidate(ids[-1], now=NOW + 10 * HOUR)
    active = [fact.fact_id for fact in facts.list_active(limit=50)]
    assert ids[-1] not in active
    assert active == list(reversed(ids[:-1]))


def test_list_active_rejects_bad_limit(facts):
    with pytest.raises(ValueError):
        facts.list_active(limit=-1)


# ---------------------------------------------------------------- 近期约定


def test_upcoming_window_boundaries_and_order(facts):
    inside = facts.upsert(kind="日程约定", text="窗口内", target_time=NOW + 2 * HOUR,
                          source_msg_ids=[1], now=NOW)
    edge = facts.upsert(kind="日程约定", text="窗口边界", target_time=NOW + 48 * HOUR,
                        source_msg_ids=[2], now=NOW)
    past = facts.upsert(kind="日程约定", text="已过去", target_time=NOW,
                        source_msg_ids=[3], now=NOW)
    beyond = facts.upsert(kind="日程约定", text="超出窗口", target_time=NOW + 48 * HOUR + 1,
                          source_msg_ids=[4], now=NOW)
    no_target = facts.upsert(kind="短期状态", text="无目标时间", source_msg_ids=[5], now=NOW)

    result = facts.upcoming(now=NOW)
    assert [fact.fact_id for fact in result] == [inside.fact_id, edge.fact_id]  # target_time ASC
    assert past.fact_id not in {fact.fact_id for fact in result}  # target_time > now 严格
    assert beyond.fact_id not in {fact.fact_id for fact in result}
    assert no_target.fact_id not in {fact.fact_id for fact in result}

    narrow = facts.upcoming(now=NOW, horizon_hours=1)
    assert [fact.fact_id for fact in narrow] == []


def test_upcoming_limit_and_filters(facts):
    ids = []
    for index in range(4):
        fact = facts.upsert(kind="日程约定", text=f"约定{index}", target_time=NOW + (index + 1) * HOUR,
                            source_msg_ids=[index], now=NOW)
        ids.append(fact.fact_id)
    assert [fact.fact_id for fact in facts.upcoming(now=NOW, limit=2)] == ids[:2]

    expired = facts.upsert(kind="日程约定", text="已过期", target_time=NOW + HOUR,
                           valid_until=NOW, source_msg_ids=[9], now=NOW)
    still_valid = facts.upsert(kind="日程约定", text="未过期", target_time=NOW + HOUR,
                               valid_until=NOW + 1, source_msg_ids=[10], now=NOW)
    facts.invalidate(ids[0], now=NOW)

    result = {fact.fact_id for fact in facts.upcoming(now=NOW, limit=50)}
    assert expired.fact_id not in result  # valid_until <= now 视为过期
    assert still_valid.fact_id in result
    assert ids[0] not in result  # 失效记录不出现
    assert set(ids[1:]) <= result


def test_upcoming_rejects_bad_arguments(facts):
    with pytest.raises(ValueError):
        facts.upcoming(now=NOW, limit=-1)
    with pytest.raises(ValueError):
        facts.upcoming(now="now")


# ---------------------------------------------------------------- 持久化 / 默认关闭


def test_reopen_keeps_facts_and_archive(db_path):
    with closing(sqlite3.connect(db_path, isolation_level=None)) as first:
        first.row_factory = sqlite3.Row
        store = HardFactStore(first)
        created = store.upsert(kind="明确属性变更", text="搬家到海淀", source_msg_ids=[1], now=NOW)
        store.invalidate(created.fact_id, now=NOW + HOUR)

    with closing(sqlite3.connect(db_path, isolation_level=None)) as second:
        second.row_factory = sqlite3.Row
        reopened = HardFactStore(second)
        fact = reopened.get(created.fact_id)
        assert fact is not None
        assert fact.status == "invalidated"
        assert fact.text == "搬家到海淀"
        assert fact.updated_at == NOW + HOUR
        assert len(_archive(second, created.fact_id)) == 2
        assert reopened.list_active() == []


def test_store_without_opt_in_creates_no_hard_fact_tables(tmp_path):
    path = tmp_path / "episodic.db"
    vector = np.array([1.0, 0.0], dtype=np.float32)
    with Store(path, categories=("fact",)) as store:
        identifier = store.insert("基线记忆", vector)
        assert store.count() == 1
        assert store.get(identifier).fact_text == "基线记忆"

    with closing(sqlite3.connect(path)) as connection:
        names = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type IN ('table', 'trigger', 'index')"
            )
        }
    assert "hard_facts" not in names
    assert "hard_fact_archive" not in names
    assert not any(name.startswith("hard_facts") for name in names)
    assert "memories" in names

    with Store(path, categories=("fact",)) as reopened:
        assert reopened.count() == 1  # memories 链路不受影响


def test_kind_enum_matches_spec():
    assert HARD_FACT_KINDS == ("日程约定", "短期状态", "明确属性变更")
