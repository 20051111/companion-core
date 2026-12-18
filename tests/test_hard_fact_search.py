"""C7c Stage 2：硬事实 FTS5 trigram 全文检索契约测试（纯离线）。

全部使用 ``tmp_path`` 内的独立 SQLite 与 Stage 1 已交付的 :class:`HardFactStore` 公开 API，
零真实网络 / LLM / embedding，零触碰真实 ``memory/`` 与 ``data/``。钉死本 Stage 契约：

1. ``search(query, *, limit=8, now=..., timezone_name=...)`` 只返回 ``status='active'`` 的
   当前行；更新后旧文本消失、失效后彻底屏蔽（含只存在于归档里的旧文本）、重新激活后恢复；
2. 限量、去重与稳定顺序（同一查询重复调用、重开数据库后顺序一致）；
3. 重开数据库后索引仍在；绕过写入器直接落库的历史存量行也能被检索到（回填）；
4. 中文召回特性：SQLite trigram 对两字查询不召回，业务层必须做两字字面补偿；三字正常匹配；
   空白与单字查询不召回。

SQLite 自身能力（fts5 / trigram）不可用时，探针类用例按实际能力 ``skip``，其余用例仍走业务层
契约，不依赖网络、模型或生产数据。
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import datetime

import pytest

from app.hard_facts import HardFact, HardFactStore


NOW = 1765121400
HOUR = 3600
DAY = 86400

_INSERT_SQL = """
    INSERT INTO hard_facts (fact_id, kind, text, status, target_time, valid_until,
                            reminded, created_at, updated_at, source_msg_ids)
    VALUES (?, ?, ?, 'active', NULL, NULL, 0, ?, ?, ?)
"""


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "hard_fact_search.db"


@pytest.fixture
def conn(db_path):
    # isolation_level=None：自动提交，事务完全由调用方显式控制（与 Stage 1 一致）。
    with closing(sqlite3.connect(db_path, isolation_level=None)) as connection:
        connection.row_factory = sqlite3.Row
        yield connection


@pytest.fixture
def facts(conn):
    return HardFactStore(conn)


def _add(store, text, *, fact_id=None, kind="短期状态", now=NOW,
         target_time=None, valid_until=None, source_msg_ids=(1,)):
    return store.upsert(
        fact_id=fact_id, kind=kind, text=text, target_time=target_time,
        valid_until=valid_until, source_msg_ids=list(source_msg_ids), now=now,
    )


def _ids(result) -> list[str]:
    assert isinstance(result, list)
    assert all(isinstance(fact, HardFact) for fact in result)
    return [fact.fact_id for fact in result]


# ---------------------------------------------------------------- 命中 / 更新 / 失效


def test_search_returns_active_hard_facts(facts):
    hit = _add(facts, "周六上午去体检", kind="日程约定", target_time=NOW + DAY)
    _add(facts, "今天在出差")

    result = facts.search("体检")
    assert _ids(result) == [hit.fact_id]
    assert result[0].text == "周六上午去体检"
    assert result[0].status == "active"
    assert result[0] == facts.get(hit.fact_id)
    # 未命中的事实不出现。
    assert facts.search("爬山") == []


def test_search_follows_updated_text_and_drops_old_text(facts):
    created = _add(facts, "周六上午体检", kind="日程约定", target_time=NOW + DAY)
    _ids_before = _ids(facts.search("体检"))
    assert _ids_before == [created.fact_id]

    updated = facts.upsert(
        fact_id=created.fact_id, kind="日程约定", text="周六上午九点复查",
        target_time=NOW + DAY, source_msg_ids=[1, 2], now=NOW + HOUR,
    )
    assert _ids(facts.search("体检")) == []  # 旧文本已从索引消失
    assert _ids(facts.search("复查")) == [updated.fact_id]
    assert facts.search("复查")[0].text == "周六上午九点复查"


def test_search_hides_invalidated_facts_including_archive_text(facts, conn):
    created = _add(facts, "周日下午三点开会", kind="日程约定", target_time=NOW + DAY)
    facts.invalidate(created.fact_id, now=NOW + HOUR)

    # 当前行为 invalidated，归档里仍留有旧文本：两者都不得被检索出来。
    assert facts.get(created.fact_id).status == "invalidated"
    assert conn.execute(
        "SELECT COUNT(*) FROM hard_fact_archive WHERE fact_id = ? AND status = 'active'",
        (created.fact_id,),
    ).fetchone()[0] >= 1
    assert facts.search("开会") == []
    assert facts.search("三点") == []


def test_search_keeps_active_facts_when_a_sibling_is_invalidated(facts):
    kept = _add(facts, "周五晚上八点一起看电影", kind="日程约定", target_time=NOW + DAY)
    dropped = _add(facts, "周五晚上八点一起看话剧", kind="日程约定", target_time=NOW + DAY)
    facts.invalidate(dropped.fact_id, now=NOW + HOUR)

    assert _ids(facts.search("周五晚")) == [kept.fact_id]


def test_search_finds_reactivated_fact(facts):
    created = _add(facts, "这周在加班")
    facts.invalidate(created.fact_id, now=NOW + HOUR)
    assert facts.search("加班") == []

    revived = facts.upsert(fact_id=created.fact_id, kind="短期状态", text="这周还在加班",
                           source_msg_ids=[1], now=NOW + 2 * HOUR)
    assert revived.status == "active"
    assert _ids(facts.search("加班")) == [created.fact_id]
    assert facts.search("加班")[0].updated_at == NOW + 2 * HOUR


# ---------------------------------------------------------------- 自然语言召回


FRIDAY = int(datetime.fromisoformat("2026-12-18T12:00:00+08:00").timestamp())
WEDNESDAY = int(datetime.fromisoformat("2026-12-23T15:00:00+08:00").timestamp())
SEARCH_CLOCK = {"now": FRIDAY, "timezone_name": "Asia/Shanghai"}


@pytest.fixture(params=[False, True], ids=["default", "without-fts"])
def search_store(request, conn, monkeypatch):
    if request.param:
        monkeypatch.setattr("app.hard_facts._init_fts", lambda conn: False)
    store = HardFactStore(conn)
    if request.param:
        assert not store.fts_available
    return store


def test_search_next_wednesday_afternoon_beyond_upcoming(search_store):
    store = search_store
    meeting = _add(store, "评审会", kind="日程约定", target_time=WEDNESDAY, now=FRIDAY)
    _add(store, "体检", kind="日程约定", target_time=WEDNESDAY - 6 * HOUR, now=FRIDAY)
    _add(store, "取车", kind="日程约定", target_time=WEDNESDAY + DAY, now=FRIDAY)
    cancelled = _add(store, "复诊", kind="日程约定", target_time=WEDNESDAY, now=FRIDAY - HOUR)
    store.invalidate(cancelled.fact_id, now=FRIDAY)

    assert store.upcoming(now=FRIDAY) == []
    assert _ids(store.search("下周三下午我要干嘛？", **SEARCH_CLOCK)) == [meeting.fact_id]
    assert store.search("下周二下午我要干嘛？", **SEARCH_CLOCK) == []
    assert store.search("下周三晚上我要干嘛？", **SEARCH_CLOCK) == []


def test_search_review_keywords_and_natural_question(search_store):
    store = search_store
    meeting = _add(store, "评审会", kind="日程约定", target_time=WEDNESDAY, now=FRIDAY)
    _add(store, "预约体检", now=FRIDAY)
    for query in ("评审", "评审会", "我的评审会是什么时候？"):
        assert _ids(store.search(query, **SEARCH_CLOCK)) == [meeting.fact_id]
    assert store.search("我的航班是什么时候？", **SEARCH_CLOCK) == []
    store.invalidate(meeting.fact_id, now=FRIDAY)
    assert store.search("我的评审会是什么时候？", **SEARCH_CLOCK) == []


def test_search_time_and_keyword_hits_share_one_stable_limit(facts):
    meetings = [
        _add(facts, f"项目{index}评审会", kind="日程约定", now=FRIDAY,
             target_time=WEDNESDAY + index * 60)
        for index in range(10)
    ]
    query = "下周三下午有哪些评审会？"
    hits = _ids(facts.search(query, **SEARCH_CLOCK))
    assert len(hits) == len(set(hits)) == 8
    assert set(hits) <= {meeting.fact_id for meeting in meetings}
    assert _ids(facts.search(query, **SEARCH_CLOCK)) == hits
    assert _ids(facts.search(query, limit=3, **SEARCH_CLOCK)) == hits[:3]
    assert facts.search(query, limit=0, **SEARCH_CLOCK) == []


# ---------------------------------------------------------------- 限量 / 去重 / 顺序


def test_search_limit_dedup_and_stable_order(facts):
    created = [
        _add(facts, f"第{index}次体检", now=NOW + index * HOUR)
        for index in range(5)
    ]
    doubled = _add(facts, "体检前先体检后复查", now=NOW + 10 * HOUR)

    everything = _ids(facts.search("体检"))
    assert len(everything) == len(set(everything)) == 6  # 同一事实命中多次也只出现一次
    assert set(everything) == {fact.fact_id for fact in created} | {doubled.fact_id}

    limited = _ids(facts.search("体检", limit=2))
    assert len(limited) == 2
    assert set(limited) <= set(everything)
    assert _ids(facts.search("体检", limit=2)) == limited  # 稳定顺序

    assert len(facts.search("体检", limit=50)) == 6


def test_search_order_is_stable_across_calls_and_reopen(facts, db_path):
    for index in range(4):
        _add(facts, f"搬家到海淀{index}号", kind="明确属性变更", now=NOW + index * HOUR)
    first = _ids(facts.search("搬家到"))
    assert first == _ids(facts.search("搬家到"))

    with closing(sqlite3.connect(db_path, isolation_level=None)) as reopened:
        reopened.row_factory = sqlite3.Row
        assert _ids(HardFactStore(reopened).search("搬家到")) == first


# ---------------------------------------------------------------- 重开 / 存量回填


def test_search_survives_reopen(db_path):
    with closing(sqlite3.connect(db_path, isolation_level=None)) as first:
        first.row_factory = sqlite3.Row
        store = HardFactStore(first)
        created = _add(store, "周日上午爬山", kind="日程约定", target_time=NOW + DAY)
        store.invalidate(created.fact_id, now=NOW + HOUR)
        alive = _add(store, "周日上午九点爬山", kind="日程约定", target_time=NOW + DAY)

    with closing(sqlite3.connect(db_path, isolation_level=None)) as second:
        second.row_factory = sqlite3.Row
        reopened = HardFactStore(second)
        assert _ids(reopened.search("爬山")) == [alive.fact_id]  # 失效行不会因重开复活


def test_search_backfills_rows_written_outside_the_writer(facts, conn):
    # 模拟存量数据：行由旧版本 / 外部导入直接落库，不经过 upsert 写入器。
    for index, text in enumerate(("去年冬天做过体检", "去年冬天搬过家")):
        conn.execute(
            _INSERT_SQL,
            (f"legacy-{index}", "短期状态", text, NOW, NOW,
             json.dumps([index + 1], separators=(",", ":"))),
        )

    rebuilt = HardFactStore(conn)  # 重新构造：索引必须补齐存量行
    assert _ids(rebuilt.search("体检")) == ["legacy-0"]
    assert _ids(rebuilt.search("搬过家")) == ["legacy-1"]
    assert rebuilt.search("体检")[0].source_msg_ids == (1,)


# ---------------------------------------------------------------- 中文召回特性


def test_search_two_char_query_uses_literal_compensation(facts):
    created = _add(facts, "周六上午去体检")
    # trigram 无法命中两字查询，业务层必须做字面补偿。
    assert _ids(facts.search("体检")) == [created.fact_id]
    assert _ids(facts.search("上午")) == [created.fact_id]
    assert facts.search("化验") == []  # 补偿不得带来误召回


def test_search_three_char_query_matches_normally(facts):
    created = _add(facts, "周六上午去体检")
    assert _ids(facts.search("上午去")) == [created.fact_id]
    assert _ids(facts.search("周六上")) == [created.fact_id]
    assert facts.search("周日上") == []


def test_search_blank_and_single_char_queries_do_not_recall(facts):
    _add(facts, "周六上午去体检")
    _add(facts, "今天在出差")

    assert facts.search("   ") == []
    assert facts.search("") == []
    assert facts.search("体") == []
    assert facts.search("出") == []


def test_sqlite_trigram_needs_three_characters_for_chinese(tmp_path):
    """实测本机 SQLite trigram：中文两字 MATCH 不召回，三字才召回。"""
    with closing(sqlite3.connect(tmp_path / "probe.db")) as probe:
        try:
            probe.execute("CREATE VIRTUAL TABLE probe USING fts5(body, tokenize='trigram')")
        except sqlite3.OperationalError as exc:  # 缺少 fts5 / trigram：按实际能力跳过
            pytest.skip(f"SQLite 不支持 fts5 trigram：{exc}")
        probe.execute("INSERT INTO probe(body) VALUES ('周六上午去体检')")

        def match(query: str) -> int:
            return probe.execute(
                "SELECT COUNT(*) FROM probe WHERE probe MATCH ?", (f'"{query}"',)
            ).fetchone()[0]

        assert match("体检") == 0  # 两字：trigram 无法召回
        assert match("上午") == 0
        assert match("上午去") == 1  # 三字：正常召回
        assert match("周六上") == 1
        assert match("周日上") == 0

        probe.execute("INSERT INTO probe(body) VALUES ('评审会')")
        assert match("评审") == 0
        assert match("评审会") == 1
