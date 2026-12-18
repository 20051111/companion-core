"""C7e：CLI/QQ 的真实装配、共享日结窗口和默认关闭态回归。"""

import sys
from contextlib import closing
from dataclasses import replace
from datetime import timedelta
from threading import Event, current_thread
from types import SimpleNamespace

import pytest

from app import cli_chat, deterministic_state, qq_bot
from app.async_worker import AsyncWorker
from app.config import PathsCfg, load_config
from app.embedder import FakeEmbedder
from app.llm import FakeClient
from app.mod_host import ModHost
from tests.test_c4_host_media import local_mods
from tests.test_c7e_host_binding import PROBE
from tests.test_c7e_state_cleanup import physical_key, rows
from tests.test_profile_settlement import ADD, ORIGINAL, env
from tests.test_session import _build_core


@pytest.fixture
def runtime(tmp_path, env, local_mods, example_yaml_path, monkeypatch):
    local_mods('alpha', PROBE)
    local_mods('beta', PROBE)
    (env.user.parent / 'SOUL.md').write_text('静态角色', encoding='utf-8')
    cfg = load_config(example_yaml_path, repo_root=tmp_path)
    cfg = replace(
        cfg, paths=PathsCfg(str(env.user.parent), str(tmp_path / 'queue.db')),
        mod_host=replace(cfg.mod_host, enabled=True),
        models=replace(cfg.models, main_chat_thinking_effort='none'),
    )
    monkeypatch.setattr(deterministic_state, 'C7E_ENABLED', True)
    assert not cli_chat.v8_enabled(cfg)
    monkeypatch.setattr(cli_chat, 'load_config', lambda path: cfg)
    monkeypatch.setattr(cli_chat, '_default_client_factory', lambda *a, **kw: FakeClient(['照常回复']))
    monkeypatch.setattr(cli_chat, 'build_fallback_client', lambda cfg: None)
    monkeypatch.setattr(cli_chat, 'AgyCliClient', lambda **kw: FakeClient(['[]']))
    monkeypatch.setattr(cli_chat, 'OpenAICompatClient', lambda **kw: FakeClient(['[]']))
    core = cli_chat.build_core(tmp_path / 'config.yaml', embedder=FakeEmbedder(8))
    host = core.mod_host
    host._clock = lambda: env.clock.now.timestamp()
    try:
        yield core, sys.modules['mods.alpha'].handle, sys.modules['mods.beta'].handle
    finally:
        host.close()
        core.store.close()


def test_cli_shared_window_does_not_block_turn_and_drains_on_stop(runtime, env, monkeypatch):
    core, alpha, beta = runtime
    host = core.mod_host
    env.enqueue(ADD)
    assert alpha.write_state('example', 'obsolete', True, expires_at=1)
    assert not alpha.request_settlement()
    assert host._daily_settlement is None

    started, release = Event(), Event()
    callers = []
    commit = AsyncWorker._commit_memory

    def paused_commit(worker):
        callers.append(current_thread())
        started.set()
        assert release.wait(5)
        commit(worker)

    monkeypatch.setattr(AsyncWorker, '_commit_memory', paused_commit)
    cli_chat.AsyncWorker(core)
    try:
        assert alpha.request_settlement()
        assert started.wait(5)
        assert callers[0] is not current_thread()
        assert not beta.request_settlement()
        assert physical_key('example', 'obsolete') not in rows(core.config.paths.db_path)
        assert core.handle_turn('还在吗') == ['照常回复']
        assert env.user.read_bytes() == ORIGINAL
    finally:
        release.set()

    service = host._daily_settlement
    assert service.wait(timeout=5)
    assert env.git.head == ORIGINAL
    assert env.user.read_bytes() == ORIGINAL + f'- {ADD.entry}\n'.encode()
    assert env.queue.pending() == []
    assert not beta.request_settlement()
    core.lifecycle('on_process_stop', ())
    assert host._daily_settlement is None
    env.clock.now += timedelta(days=1)
    assert not service.request_settlement()
    assert not alpha.write_state('example', 'after_stop', True)
    assert not beta.request_settlement()


def test_qq_failed_commit_keeps_batch_and_user_file(runtime, env, monkeypatch):
    core, alpha, _ = runtime
    env.enqueue(ADD)
    pending = env.queue.pending()
    assert [item.delta for item in pending] == [ADD]
    env.git.fail_commit = True
    env.git.head = b'old revision'

    def run():
        assert alpha.request_settlement()
        return 0

    monkeypatch.setattr(qq_bot, 'load_config', lambda path: SimpleNamespace(qq=SimpleNamespace(enabled=True)))
    monkeypatch.setattr(qq_bot, 'build_core', lambda: core)
    monkeypatch.setattr(qq_bot, '_configure_logging', lambda cfg: None)
    monkeypatch.setattr(qq_bot, 'QQGateway', lambda *a: SimpleNamespace(run=run))
    monkeypatch.setattr(qq_bot, 'start_idle_digest', lambda *a, **kw: Event())
    monkeypatch.setattr(AsyncWorker, 'start', lambda self: None)
    monkeypatch.setattr(AsyncWorker, 'stop', lambda self: None)
    assert qq_bot.main() == 0
    assert core.mod_host._daily_settlement is None
    assert not alpha.request_settlement()
    assert env.git.staged == ORIGINAL
    assert env.git.head == b'old revision'
    assert env.user.read_bytes() == ORIGINAL
    assert env.queue.pending() == pending


def test_default_off_preserves_reply_static_head_and_append_bytes(tmp_path, local_mods):
    local_mods('probe', PROBE)
    with _build_core(tmp_path, ['收到', '再见']) as core:
        core.config = replace(core.config, mod_host=replace(core.config.mod_host, enabled=True))
        with closing(ModHost(tmp_path, core.config)) as host:
            core.mod_host = host
            cli_chat.AsyncWorker(core)
            assert sys.modules['mods.probe'].handle is None
            assert host._settlement_backup is None
            head = '<soul>\n静态角色\n</soul>\n<user_profile>\n静态档案\n</user_profile>'
            expected = b''
            for index, (text, reply) in enumerate([('你好', '收到'), ('回见', '再见')]):
                assert core.handle_turn(text) == [reply]
                assert core.client.call_log[-1][0].encode() == head.encode()
                for offset, (role, body) in enumerate([('user', text), ('assistant', reply)], 1):
                    expected += (
                        f'{{"msg_id":{index * 2 + offset},"ts":1765121400,"role":"{role}",'
                        f'"text":"{body}","media_refs":[]}}\n'
                    ).encode()
                assert core.raw_log.path.read_bytes() == expected
