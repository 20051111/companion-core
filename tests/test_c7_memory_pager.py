"""Offline C7 dispatch through MemoryPager eviction and pending replay."""

import json
import logging
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app import purify_v8
from app.config import load_config
from app.embedder import FakeEmbedder
from app.hard_facts import HardFactStore
from app.llm import FakeClient
from app.memory_pager import Boundary, MemoryPager, PagerError
from app.profile_queue import ProfileQueue
from app.profile_writer import ProfileDelta
from app.rawlog import RawLog
from app.store import Store


NOW = int(datetime.fromisoformat('2026-12-18T09:10:11+08:00').timestamp())
HARD = dict(route='hard_fact', action='upsert', kind='日程约定', text='复诊',
            target_time='2026-12-19T09:10:11+08:00')
PROFILE = dict(route='profile', section='Current_Context', action='add', entry='早睡')
EVENT = dict(route='episode', channel='event', category='fact', importance=3, fact='用户已搬家', ts='')
GLOSSARY = dict(route='episode', channel='glossary', category='fact', importance=3, fact='', ts='',
                term='盘点', aliases=['复盘'], definition='每日回顾')
MIXED = [HARD, PROFILE, EVENT]
MATERIAL = '[user] 我搬家了\n[assistant] 好的'


@pytest.fixture
def rig(tmp_path, example_yaml_path, monkeypatch):
    cfg = load_config(example_yaml_path, repo_root=tmp_path)
    cfg = replace(cfg, timezone='Asia/Shanghai', paths=replace(cfg.paths, memory_dir=str(tmp_path)))

    def clock():
        return NOW

    user = tmp_path / 'USER.md'
    user.write_bytes(b'[Current_Context]\n')
    raw = RawLog(tmp_path / 'raw_logs.jsonl', clock=clock)
    for _ in range(3):
        raw.append('user', '我搬家了')
        raw.append('assistant', '好的')
    store = Store(tmp_path / 'episodic.db', categories=cfg.pager.categories, clock=clock)
    embedder = FakeEmbedder(dim=8)
    embed = Mock(wraps=embedder.embed)
    monkeypatch.setattr(embedder, 'embed', embed)

    def build(*batches, backend='agy_cli', enable=True):
        # 显式布尔开关：正式配置字段优先，不再依赖模块常量回退。
        config = replace(cfg, c7_enabled=enable,
                         purify_backend=replace(cfg.purify_backend, kind=backend, max_attempts=1))
        client = FakeClient([json.dumps(batch, ensure_ascii=False) for batch in batches])
        pager = MemoryPager(raw_log=raw, store=store, embedder=embedder, client=client,
                            config=config, clock=clock, purify_instruction='test instruction',
                            probe=lambda: False)
        # Isolate dispatch embeddings from the boundary scorer's own vector requests.
        monkeypatch.setattr(pager, 'find_boundary', lambda rows: Boundary(2, 1.0, rows[1].msg_id))
        return pager, client

    try:
        yield SimpleNamespace(build=build, store=store, embed=embed, user=user, raw=raw)
    finally:
        store.close()


def _archive(result):
    return json.loads(Path(result.backup_path).read_text(encoding='utf-8'))


def _assert_mixed(rig, result):
    archive = _archive(result)
    sources = tuple(row['msg_id'] for row in archive['messages'])
    assert len(sources) == 2
    records = {item['route']: item for item in archive['facts']}
    assert records.keys() == {'hard_fact', 'profile', 'episode'}
    conn = rig.store._require_open()
    fact, = HardFactStore(conn).list_active()
    assert fact.fact_id == records['hard_fact']['fact_id']
    assert (fact.text, fact.target_time, fact.source_msg_ids) == ('复诊', NOW + 86400, sources)
    queued, = ProfileQueue(conn).pending()
    assert queued.delta == ProfileDelta('Current_Context', 'add', '早睡')
    assert queued.source_msg_ids == sources
    assert rig.user.read_bytes() == b'[Current_Context]\n'
    assert rig.store.count() == 1
    memory = rig.store.get(records['episode']['inserted_id'])
    assert memory.channel == 'event' and memory.fact_text.endswith(EVENT['fact'])
    rig.embed.assert_called_once_with([memory.fact_text])


def test_mixed_eviction_commits_three_routes(rig, caplog):
    pager, _ = rig.build(MIXED)
    with caplog.at_level(logging.INFO):
        result = pager.evict(force=True)
    assert result.reason == 'ok' and len(result.inserted_ids) == 1
    assert rig.store.get(result.inserted_ids[0]).fact_text.endswith(EVENT['fact'])
    _assert_mixed(rig, result)
    assert 'hard_fact=1 profile=1 episode=1 defer=0' in caplog.text


def test_mixed_hard_fact_and_glossary_batch_commits_each_route(rig, caplog):
    """hard_fact upsert and a glossary episode may share one batch and land in their own tables."""
    caplog.set_level(logging.INFO)
    pager, _ = rig.build([HARD, PROFILE, GLOSSARY])
    result = pager.evict(force=True)
    assert result.reason == 'ok' and not result.deferred
    assert pager.pending_count() == 0
    archive = _archive(result)
    assert archive['purify_error'] is None
    sources = tuple(row['msg_id'] for row in archive['messages'])
    assert len(sources) == 2
    records = {item['route']: item for item in archive['facts']}
    assert records.keys() == {'hard_fact', 'profile', 'episode'}
    conn = rig.store._require_open()
    fact, = HardFactStore(conn).list_active()
    assert fact.fact_id == records['hard_fact']['fact_id']
    assert (fact.text, fact.target_time, fact.source_msg_ids) == ('复诊', NOW + 86400, sources)
    queued, = ProfileQueue(conn).pending()
    assert queued.delta == ProfileDelta('Current_Context', 'add', '早睡')
    assert queued.source_msg_ids == sources
    assert rig.user.read_bytes() == b'[Current_Context]\n'
    assert rig.store.count() == 1
    memory = rig.store.get(records['episode']['inserted_id'])
    assert memory.channel == 'glossary'
    assert memory.fact_text == '词条：盘点｜别名：复盘｜定义：每日回顾'
    assert [row.channel for row in rig.store.all_memories()] == ['glossary']
    assert result.inserted_ids == (memory.id,)
    rig.embed.assert_called_once_with([memory.fact_text])
    assert 'hard_fact=1 profile=1 episode=1 defer=0' in caplog.text


def test_hard_update_then_invalidate_and_profile_only_skip_vectors(rig):
    conn = rig.store._require_open()
    facts = HardFactStore(conn)
    old = facts.upsert(kind='日程约定', text='原计划', source_msg_ids=[90], now=NOW - 60)
    conn.commit()
    pager, client = rig.build([dict(HARD, fact_id=old.fact_id)],
                              [dict(route='hard_fact', action='invalidate', fact_id=old.fact_id)],
                              [PROFILE])
    assert pager.evict(force=True).reason == 'ok'
    updated, = facts.list_active()
    assert (updated.fact_id, updated.text) == (old.fact_id, '复诊')
    assert pager.evict(force=True).reason == 'ok'
    assert facts.get(old.fact_id).status == 'invalidated'
    assert pager.evict(force=True).reason == 'ok'
    assert old.fact_id not in client.call_log[-1][2]
    queued, = ProfileQueue(conn).pending()
    assert queued.delta.entry == '早睡'
    assert rig.user.read_bytes() == b'[Current_Context]\n'
    assert rig.store.count() == 0
    rig.embed.assert_not_called()


def test_material_has_local_weekday_and_bounded_active_snapshot(rig):
    pager, client = rig.build([])
    conn = rig.store._require_open()
    facts = HardFactStore(conn)
    ids = [facts.upsert(kind='短期状态', text=f'状态{i}', source_msg_ids=[i + 1], now=NOW - 1).fact_id
           for i in range(purify_v8.ACTIVE_LIMIT + 2)]
    facts.invalidate(ids[0], now=NOW)
    conn.commit()
    assert pager.evict(force=True).reason == 'ok'
    context, material = client.call_log[0][2].split('\n\n', 1)
    assert material == MATERIAL
    assert '2026-12-18T09:10:11+08:00 星期五' in context
    rows = json.loads(context.split('现有 active 硬事实：', 1)[1])
    visible = {row['fact_id'] for row in rows}
    assert len(rows) == len(visible) == purify_v8.ACTIVE_LIMIT
    assert visible <= set(ids[1:])


@pytest.mark.parametrize('invalid', [
    dict(EVENT, route='unknown'),
    dict(PROFILE, section='Soul'),
    dict(HARD, channel='glossary', term='盘点', aliases=[], definition='每日回顾'),
], ids=['route', 'profile-section', 'dual-rule-item'])
def test_invalid_batch_defers_every_route_then_replays(rig, caplog, invalid):
    caplog.set_level(logging.INFO)
    pager, _ = rig.build([*MIXED, invalid], MIXED)
    result = pager.evict(force=True)
    assert result.deferred and pager.pending_count() == 1
    assert _archive(result)['pending'] is True and _archive(result)['facts'] == []
    conn = rig.store._require_open()
    assert HardFactStore(conn).list_active() == []
    assert ProfileQueue(conn).pending() == []
    assert rig.store.count() == 0
    rig.embed.assert_not_called()
    assert 'hard_fact=0 profile=0 episode=0 defer=1' in caplog.text
    assert pager.drain_pending() == (1, 0)
    assert pager.pending_count() == 0 and _archive(result)['pending'] is False
    assert rig.store.get_active_cursor_and_pending_floor()[0] == result.cut.cut_msg_id
    _assert_mixed(rig, result)
    assert 'hard_fact=1 profile=1 episode=1 defer=0' in caplog.text


def test_episode_embedding_failure_rolls_back_other_routes_and_cursor(rig):
    pager, _ = rig.build(MIXED)
    rig.embed.side_effect = RuntimeError('embedding unavailable')
    with pytest.raises(PagerError, match='embedding unavailable'):
        pager.evict(force=True)
    conn = rig.store._require_open()
    assert HardFactStore(conn).list_active() == []
    assert ProfileQueue(conn).pending() == []
    assert rig.store.count() == 0
    assert rig.store.get_active_cursor_and_pending_floor()[0] == 0


@pytest.mark.parametrize('backend,enable', [('agy_cli', False), ('openai', False)])
def test_default_keeps_legacy_material_and_storage(rig, backend, enable):
    legacy = {key: value for key, value in EVENT.items() if key != 'route'}
    pager, client = rig.build([legacy], backend=backend, enable=enable)
    before = rig.raw.path.read_bytes()
    result = pager.evict(force=True)
    assert result.reason == 'ok'
    assert client.call_log == [('test instruction', (), MATERIAL)]
    assert rig.raw.path.read_bytes() == before
    identifier, = result.inserted_ids
    assert rig.store.get(identifier).fact_text.endswith(legacy['fact'])
    record, = _archive(result)['facts']
    assert 'route' not in record and record['inserted_id'] == identifier
    assert rig.user.read_bytes() == b'[Current_Context]\n'


@pytest.mark.parametrize('backend', ['agy_cli', 'openai'])
def test_both_backends_enforce_the_v8_contract_when_enabled(rig, backend):
    """2026-12-22：agy 与 API 通道等价——c7 开启时旧材料（无 route）一律 defer，不落库。"""
    legacy = {key: value for key, value in EVENT.items() if key != 'route'}
    pager, _client = rig.build([legacy], backend=backend, enable=True)
    result = pager.evict(force=True)
    assert result.reason == 'deferred'
    assert rig.store.count() == 0


def test_evict_result_and_format_evict_report_c7_hard_fact_and_profile_counts(rig):
    """验收报告 4.5：v8 仅写入硬事实与画像时，EvictResult 与 /evict 回显必须呈现其计数。"""
    from app.cli_chat import format_evict

    pager, _ = rig.build([HARD, PROFILE])
    result = pager.evict(force=True)
    assert result.reason == 'ok'
    assert result.inserted_ids == () and result.updated_ids == ()
    assert result.hard_fact_count == 1 and result.profile_count == 1
    rendered = format_evict(result)
    assert 'inserted: 0; updated: 0; hard_facts: 1; profiles: 1; backup:' in rendered

    # 无硬事实/画像时（含关闭 C7 的旧路径）回显格式保持与基线一致。
    legacy = {key: value for key, value in EVENT.items() if key != 'route'}
    pager_legacy, _ = rig.build([legacy], enable=False)
    legacy_result = pager_legacy.evict(force=True)
    assert legacy_result.hard_fact_count == 0 and legacy_result.profile_count == 0
    legacy_rendered = format_evict(legacy_result)
    assert 'hard_facts:' not in legacy_rendered and 'profiles:' not in legacy_rendered
