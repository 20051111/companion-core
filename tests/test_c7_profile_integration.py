"""C7b: offline production binding, eviction and periodic settlement; no threads."""

import json
from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app import cli_chat, profile_settlement, qq_bot
from app.async_worker import AsyncWorker
from app.config import load_config
from app.embedder import FakeEmbedder
from app.hard_facts import HardFactStore
from app.llm import FakeClient
from app.memory_pager import Boundary, MemoryPager
from app.profile_queue import ProfileQueue
from app.rawlog import RawLog
from app.store import Store


@pytest.fixture
def assemble(tmp_path, example_yaml_path, monkeypatch):
    cfg = load_config(example_yaml_path, repo_root=tmp_path)
    paths = replace(cfg.paths, memory_dir=str(tmp_path), db_path=str(tmp_path / 'test.db'))
    now = int(datetime.fromisoformat('2026-12-18T03:30:00+08:00').timestamp())
    user = tmp_path / 'USER.md'
    user.write_bytes(b'[Current_Context]\n')
    raw = RawLog(tmp_path / 'raw_logs.jsonl', clock=lambda: now)
    with Store(paths.db_path, categories=cfg.pager.categories, clock=lambda: now) as store:
        def build(*batches, backend='agy_cli', enabled=True, adapter=cli_chat):
            # 显式布尔开关：正式配置字段优先，不再依赖模块常量回退。
            config = replace(cfg, paths=paths, timezone='Asia/Shanghai', c7_enabled=enabled,
                             purify_backend=replace(cfg.purify_backend, kind=backend, max_attempts=1))
            pager = MemoryPager(
                raw_log=raw, store=store, embedder=FakeEmbedder(dim=8),
                client=FakeClient([json.dumps(batch, ensure_ascii=False) for batch in batches] or ['[]']),
                config=config, clock=lambda: now, probe=lambda: False,
                purify_instruction=cli_chat._purify_instruction_for(config),
            )
            core = SimpleNamespace(config=config, pager=pager)
            commit = Mock(side_effect=user.read_bytes)
            monkeypatch.setattr(AsyncWorker, '_commit_memory', commit)
            assert qq_bot._bind_profile_backup is cli_chat._bind_profile_backup
            worker = adapter.AsyncWorker(core, is_busy=lambda: False)
            assert isinstance(worker, AsyncWorker)
            if adapter is qq_bot:
                qq_bot._bind_profile_backup(core, worker)
            return pager, commit

        yield build, store, raw, user


def test_openai_backend_with_c7_enabled_is_no_longer_closed(assemble):
    """2026-12-22：API 通道与 agy 等价，c7 开启时同样装配画像结算（不再是关闭态）。"""
    build, _store, _raw, _user = assemble
    pager, _commit = build(backend='openai', enabled=True)
    assert pager._commit_memory is not None


@pytest.mark.parametrize('adapter', [cli_chat, qq_bot], ids=['cli', 'qq'])
def test_mixed_eviction_settles_without_pending_archive_or_network(assemble, monkeypatch, adapter):
    build, store, raw, user = assemble
    for _ in range(3):
        raw.append('user', '搬家后要早睡')
        raw.append('assistant', '好的')
    profile = dict(route='profile', section='Current_Context', action='add', entry='早睡')
    pager, commit = build([
        dict(route='hard_fact', action='upsert', kind='短期状态', text='搬家中'),
        profile,
        dict(route='episode', channel='event', category='fact', importance=3, fact='用户已搬家', ts=''),
    ], [dict(profile, entry='早起')], adapter=adapter)
    monkeypatch.setattr(pager, 'find_boundary', lambda rows: Boundary(2, 1.0, rows[1].msg_id))
    original = user.read_bytes()
    backups = []

    def backup(path, callback):
        assert path == user.resolve()
        backups.append(callback())
        return len(backups) > 1

    monkeypatch.setattr(profile_settlement, '_backup', backup)
    assert pager.evict(force=True).reason == 'ok'
    conn = store._require_open()
    queue = ProfileQueue(conn)
    assert store.count() == 1 and HardFactStore(conn).list_active()[0].text == '搬家中'
    assert pager.pending_count() == 0 and len(queue.pending()) == 1
    commit.assert_not_called()
    assert pager.periodic_drain() == (0, 0)
    assert user.read_bytes() == original and len(queue.pending()) == 1
    assert pager.periodic_drain() == (0, 0)
    assert backups == [original, original] and queue.pending() == []
    assert user.read_bytes() == original + '- 早睡\n'.encode()
    assert pager.evict(force=True).reason == 'ok'
    assert pager.periodic_drain() == (0, 0)
    assert [row.delta.entry for row in queue.pending()] == ['早起']
    assert user.read_bytes() == original + '- 早睡\n'.encode()


@pytest.mark.parametrize('backend, enabled', [('agy_cli', False), ('openai', False)])
def test_closed_poll_has_no_profile_side_effects(assemble, backend, enabled):
    build, store, _, user = assemble
    original = user.read_bytes()
    pager, commit = build(backend=backend, enabled=enabled)
    assert pager.periodic_drain() == (0, 0)
    assert pager._client.calls == 0
    assert pager._commit_memory is None
    commit.assert_not_called()
    assert user.read_bytes() == original
    assert store._require_open().execute(
        "SELECT name FROM sqlite_master WHERE name='profile_queue'"
    ).fetchone() is None
