"""M7 包入口：按 ModHost 绑定顺序注入假句柄，不启动真实队列。"""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml

import mods.mind_spark as spark
from mods.mind_spark.vocab import RULE_IDS


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(spark, '__file__', str(tmp_path / 'mods/mind_spark/__init__.py'))
    monkeypatch.setattr(spark, '_runtime', None)
    yield
    spark.on_process_stop()


def test_disabled_template_and_inactive_hooks(repo_root, tmp_path):
    template = repo_root / 'config/mods/mind_spark.example.yaml'
    config = yaml.safe_load(template.read_text(encoding='utf-8'))
    assert config['module'] == spark.__name__ and config['enabled'] is False
    spark.on_event('spark_signal', {})
    spark.on_turn_start(None)
    spark.on_turn_end(None, '')
    assert spark.dynamic_blocks(None) == spark.scheduled_jobs() == ()
    assert spark.exposed_state() == {} and spark._runtime is None
    assert not (tmp_path / 'modsdata').exists()


def bind():
    host = Mock()
    host.active_window.return_value = ()
    host.peer_state.return_value = {}
    spark.bind_background_client_factory(host.factory)
    spark.bind_view(host)
    spark.bind_peer(host)
    spark.bind_commands(host.command)
    spark.bind_host_turn(host)
    spark.bind_rules(host)
    spark.bind_fast_worker(host.submit)
    assert {call.kwargs['rule_id'] for call in host.register.call_args_list} == RULE_IDS
    name, handler = host.command.call_args.args
    assert name == '/spark' and host.command.call_args.kwargs['usage'] == spark.USAGE
    return host, handler


def test_bind_start_tick_command_stop_and_restart(tmp_path):
    host, command = bind()
    rt = spark._runtime
    assert rt.view is rt.peer is rt.host_turn is rt.rules is host
    assert rt.factory is host.factory and rt.submit is host.submit
    assert spark.scheduled_jobs() == () and not (tmp_path / 'modsdata').exists()
    spark.on_process_start()
    assert (tmp_path / 'modsdata/mind_spark/params.yaml').is_file()
    assert '未回复熔断' in command('status')
    assert spark.exposed_state()['awaiting_reply'] is False
    ((interval, tick),) = spark.scheduled_jobs()
    assert interval == rt.params.tick_seconds
    host.active_window.reset_mock()
    tick()
    assert host.active_window.called
    host.factory.assert_not_called()
    host.request_proactive.assert_not_called()

    spark.on_process_stop()
    assert not rt.active and spark._runtime is None
    assert {call.args[0] for call in host.unregister.call_args_list} == RULE_IDS
    assert spark.scheduled_jobs() == () and spark.exposed_state() == {}
    _, new_command = bind()
    spark.on_process_start()
    assert spark._runtime is not rt and '未回复熔断' in new_command('status')
    assert '未激活' in command('status')
    host.active_window.reset_mock()
    tick()
    host.active_window.assert_not_called()


def test_turn_and_event_forwarding(monkeypatch):
    rt = Mock()
    monkeypatch.setattr(spark, '_runtime', rt)
    turn = SimpleNamespace(msg_ids=(7,), text='明天汇报')
    hits = (SimpleNamespace(rule_id='mind_spark_plan', carried=False),)
    spark.on_rule_hits(turn, hits)
    spark.on_turn_start(turn)
    rt.dynamic_blocks.return_value = ('仅动态提示',)
    assert spark.dynamic_blocks(turn) == ('仅动态提示',)
    spark.on_turn_end(turn, '收到')
    spark.on_event('spark_signal', {'fact': '有雨'})
    rt.on_rule_hits.assert_called_once_with(turn, hits)
    rt.on_turn_start.assert_called_once_with(turn)
    rt.dynamic_blocks.assert_called_once_with(turn)
    rt.on_turn_end.assert_called_once_with(turn, '收到')
    rt.on_event.assert_called_once_with('spark_signal', {'fact': '有雨'})


def test_hook_failures_are_logged_and_isolated(monkeypatch, caplog):
    rt = Mock()
    for name in ('on_event', 'dynamic_blocks', 'scheduled_jobs', 'exposed_state', 'stop'):
        getattr(rt, name).side_effect = RuntimeError('unavailable')
    monkeypatch.setattr(spark, '_runtime', rt)
    spark.on_event('spark_signal', {})
    assert spark.dynamic_blocks(None) == spark.scheduled_jobs() == ()
    assert spark.exposed_state() == {}
    spark.on_process_stop()
    assert spark._runtime is None and 'mind_spark' in caplog.text


def test_failed_start_releases_rules(monkeypatch):
    host, command = bind()
    monkeypatch.setattr(spark._runtime, 'start', Mock(side_effect=OSError()))
    spark.on_process_start()
    assert spark._runtime is None and '未激活' in command('status')
    assert {call.args[0] for call in host.unregister.call_args_list} == RULE_IDS
