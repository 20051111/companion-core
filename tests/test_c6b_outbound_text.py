"""C6b：纯文本出站经生产链路落 assistant 行并分发，绝不伪造 user 行。

覆盖（真实 TurnCoordinator + 真实 ModHost，worker 线程走 ``_poll_outbound`` 生产链路）：
- 纯文本出站不再经 ``submit()``：不产生 user 行、不触发 ``on_user_message``；
- 正式落 assistant 行并经 ``on_reply`` 分发到当前活跃端，``raw_logs`` 只增不改；
- 不进 ``system_instruction``、不作为本轮输入进入请求文本；
- cancel 已置位时不提交不派发；
- 提交 / 派发失败恰 1 条脱敏日志，后续消息与主链路不受影响；
- 关闭态（host 为 None / 宿主禁用 / 无出站）主链路输出与 ``raw_logs`` 逐字节不变、
  零额外 IO、零日志。
"""

import logging
from contextlib import contextmanager
from dataclasses import replace
from threading import Event
from unittest.mock import Mock, call

import pytest

from app.core import CoreError
from app.media import MediaLibrary
from app.mod_host import OutboundMessage
from app.session import TurnCoordinator
from tests.test_c4_host_media import make_host  # noqa: F401
from tests.test_session import _background, _build_core, _wait_for


@contextmanager
def _session(root, host, *, on_reply=None):
    """真实协调器 + 真实宿主；base_window=10 保证轮询与提交顺序确定。"""
    with _build_core(root, ('正常回复', '下一轮'), media_enabled=True) as core:
        users, replies, errors = [], [], []
        coordinator = TurnCoordinator(
            core, host=host, base_window=10,
            on_user_message=users.append,
            on_reply=replies.append if on_reply is None else on_reply,
            on_error=errors.append,
        )
        try:
            yield core, coordinator, users, replies
        finally:
            _wait_for(coordinator.close)
        assert errors == []


def _turn(coordinator, text='触发', media=None):
    coordinator.submit(text, media)
    _wait_for(coordinator.barrier)


def _rows(core):
    return [(row.role, row.text, row.media_refs) for row in core.raw_log.read_all()]


def test_plain_text_outbound_commits_assistant_row_without_forging_a_user_row(
    tmp_path, make_host, monkeypatch, caplog,
):
    init = Mock(side_effect=AssertionError('unexpected media IO'))
    monkeypatch.setattr(MediaLibrary, '__init__', init)
    host = make_host()
    text = '  纯文本出站\r\n🙂\t'
    hook = Mock(return_value=((OutboundMessage(text),),))
    monkeypatch.setattr(host, 'call_hook', hook)

    with _session(tmp_path, host) as (core, coordinator, users, replies):
        # Commit owns cleanup; storage and dispatch must both use its returned value.
        core.config = replace(core.config, output=replace(core.config.output, strip_bubbles=True))
        committed = []
        original_commit = core.commit

        def commit(ctx, reply, **kwargs):
            result = original_commit(ctx, reply, **kwargs)
            if ctx is None:
                committed.append(result)
            return result

        monkeypatch.setattr(core, 'commit', commit)
        submit = Mock(wraps=coordinator.submit)
        monkeypatch.setattr(coordinator, 'submit', submit)
        caplog.clear()
        caplog.set_level(logging.DEBUG, logger='app.session')
        caplog.set_level(logging.DEBUG, logger='app.mod_host')

        _turn(coordinator)

        # 出站文本绝不排成用户消息：submit 只被真实用户输入调用一次。
        assert submit.call_args_list == [call('触发', None)]
        assert users == ['触发']
        assert hook.call_args_list == [call('poll_outbound')]
        # 正式落清洗后的 assistant 行，且排在主链路回复之前。
        expected, = committed
        assert expected == '纯文本出站\r\n🙂'
        assert _rows(core) == [
            ('user', '触发', ()), ('assistant', expected, ()), ('assistant', '正常回复', ()),
        ]
        # 分发到当前活跃端（纯文本走 on_reply，不借私有媒体通道）。
        assert replies == [expected, '正常回复']
        assert coordinator._on_outbound_media is None
        assert core.client.calls == 1 and not core.client.rich_calls
        # 绝不进静态头，也绝不成为本轮输入；它只是之后的真实历史。
        system, history, question = core.client.call_log[0]
        assert system == core.context_builder.system_instruction
        assert text not in system and text not in question and history == ()
        assert not caplog.records

        prefix = core.raw_log.path.read_bytes()
        hook.return_value = ()
        _turn(coordinator, '继续')
        assert hook.call_args_list == [call('poll_outbound'), call('poll_outbound')]
        assert core.client.calls == 2
        assert core.raw_log.path.read_bytes().startswith(prefix)  # 只增不改
        assert _rows(core)[3:] == [('user', '继续', ()), ('assistant', '下一轮', ())]
        assert users == ['触发', '继续']
        assert replies == [expected, '正常回复', '下一轮']
    init.assert_not_called()


def test_plain_text_outbound_is_byte_exact_when_cleanup_is_disabled(tmp_path, make_host, monkeypatch):
    init = Mock(side_effect=AssertionError('unexpected media IO'))
    monkeypatch.setattr(MediaLibrary, '__init__', init)
    host = make_host()
    text = '  纯文本出站\r\n🙂\t'
    monkeypatch.setattr(host, 'call_hook', Mock(return_value=((OutboundMessage(text),),)))

    with _session(tmp_path, host) as (core, coordinator, users, replies):
        assert not any((
            core.config.output.strip_bubbles,
            core.config.output.collapse_inner_newlines,
            core.config.output.drop_lone_pipes,
            core.config.output.drop_cjk_inner_spaces,
            core.config.output.drop_trailing_reminder,
            core.config.output.strip_rich_media,
        ))
        _turn(coordinator)

        assert _rows(core) == [
            ('user', '触发', ()), ('assistant', text, ()), ('assistant', '正常回复', ()),
        ]
        assert replies == [text, '正常回复']
        assert users == ['触发'] and core.client.calls == 1
        assert core.client.call_log[0][2].endswith('\n触发')
    init.assert_not_called()


def test_cancelled_poll_neither_commits_nor_dispatches_plain_text(tmp_path, make_host, monkeypatch):
    host = make_host()
    group = ((OutboundMessage('取消文本'),),)
    polls = []

    def hook(name):
        # Only the first poll yields an outbound message; every later poll stays empty
        # (a counter, not a side_effect list, so extra polls can never raise StopIteration).
        polls.append(name)
        return group if len(polls) == 1 else ()

    hook_mock = Mock(side_effect=hook)
    monkeypatch.setattr(host, 'call_hook', hook_mock)
    collect = host.collect_outbound
    ready, release = Event(), Event()

    def poll():
        messages = collect()
        if messages:
            ready.set()
        assert release.wait(5)
        return messages

    monkeypatch.setattr(host, 'collect_outbound', poll)
    with _session(tmp_path, host) as (core, coordinator, users, replies):
        coordinator.submit('触发', None)
        coordinator.flush()
        try:
            assert ready.wait(5)
            aborted = _background(lambda: coordinator.barrier(abort=True))
            assert coordinator._cancel.wait(5)
            cancel = coordinator._cancel
            assert cancel is not None
            assert not aborted.done()
        finally:
            release.set()
        assert coordinator._idle.wait(5)
        assert cancel.is_set() and not coordinator.is_busy()
        assert _rows(core) == [('user', '触发', ())]
        assert users == ['触发'] and not replies and core.client.calls == 0
        # 取消窗口内只有首轮取到该条出站，后续轮询为空，绝无第二条偷渡。
        assert polls and set(polls) == {'poll_outbound'}
        assert hook_mock.call_args_list[0] == call('poll_outbound')


def test_outbound_commit_failure_warns_once_and_keeps_next_message_and_main_turn(
    tmp_path, make_host, monkeypatch, caplog,
):
    host = make_host()
    group = (OutboundMessage('第一条'), OutboundMessage('第二条'))
    monkeypatch.setattr(host, 'call_hook', Mock(return_value=(group,)))
    secret = 'sk-' + 'private' * 5
    detail = 'https://invalid.example/?' + 'rkey=' + secret

    with _session(tmp_path, host) as (core, coordinator, users, replies):
        original = core.commit

        def commit(ctx, reply, **kwargs):
            if reply == '第一条':
                raise CoreError(detail)
            return original(ctx, reply, **kwargs)

        monkeypatch.setattr(core, 'commit', commit)
        caplog.clear()
        _turn(coordinator)

        # 失败的那条不落盘、不派发；后续消息与主链路完全不受影响。
        assert _rows(core) == [
            ('user', '触发', ()), ('assistant', '第二条', ()), ('assistant', '正常回复', ()),
        ]
        assert replies == ['第二条', '正常回复']
        assert users == ['触发'] and core.client.calls == 1
        warning, = [record for record in caplog.records if record.levelno >= logging.WARNING]
        assert warning.name == 'app.session' and warning.levelno == logging.WARNING
        assert warning.getMessage() == 'Outbound commit failed'
        assert warning.exc_info is None and warning.stack_info is None
        for marker in (secret, 'rkey', 'invalid.example', '第一条', '第二条', str(tmp_path)):
            assert marker not in caplog.text


def test_outbound_dispatch_failure_warns_once_and_keeps_main_turn(
    tmp_path, make_host, monkeypatch, caplog,
):
    host = make_host()
    monkeypatch.setattr(host, 'call_hook', Mock(return_value=((OutboundMessage('出站文本'),),)))
    secret = 'sk-' + 'private' * 5
    detail = 'https://invalid.example/?' + 'rkey=' + secret
    delivered = []

    def on_reply(text):
        if text == '出站文本':
            raise RuntimeError(detail)
        delivered.append(text)

    with _session(tmp_path, host, on_reply=on_reply) as (core, coordinator, users, _):
        caplog.clear()
        _turn(coordinator)

        # 已提交的 assistant 行保留；主链路回复照常生成并派发。
        assert _rows(core) == [
            ('user', '触发', ()), ('assistant', '出站文本', ()), ('assistant', '正常回复', ()),
        ]
        assert delivered == ['正常回复']
        assert users == ['触发'] and core.client.calls == 1
        warning, = [record for record in caplog.records if record.levelno >= logging.WARNING]
        assert warning.name == 'app.session' and warning.levelno == logging.WARNING
        assert warning.getMessage() == 'Outbound dispatch failed'
        assert warning.exc_info is None and warning.stack_info is None
        for marker in (secret, 'rkey', 'invalid.example', '出站文本', str(tmp_path)):
            assert marker not in caplog.text


@pytest.mark.parametrize('case', ['no-outbound', 'disabled-host'])
def test_closed_state_keeps_main_chain_byte_identical_without_extra_io_or_logs(
    case, tmp_path, make_host, monkeypatch, caplog,
):
    init = Mock(side_effect=AssertionError('unexpected media IO'))
    monkeypatch.setattr(MediaLibrary, '__init__', init)
    enabled = case == 'no-outbound'
    host = make_host(enabled=enabled)
    hook = Mock(return_value=())
    monkeypatch.setattr(host, 'call_hook', hook)

    results = []
    for name, current in [('baseline', None), ('actual', host)]:
        root = tmp_path / name
        root.mkdir()
        with _session(root, current) as (core, coordinator, users, replies):
            caplog.clear()
            caplog.set_level(logging.DEBUG, logger='app.session')
            caplog.set_level(logging.DEBUG, logger='app.mod_host')
            _turn(coordinator)
            assert users == ['触发'] and replies == ['正常回复'] and core.client.calls == 1
            assert _rows(core) == [('user', '触发', ()), ('assistant', '正常回复', ())]
            results.append((core.raw_log.path.read_bytes(), core.client.call_log, core.stats()))
            assert not caplog.records
    assert results[0] == results[1]
    assert hook.call_count == int(enabled)
    init.assert_not_called()
