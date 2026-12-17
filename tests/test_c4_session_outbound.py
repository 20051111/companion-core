"""C4'：真实轮询、助手记账和私有媒体出口的离线端到端契约。"""

import base64
import logging
from contextlib import contextmanager
from dataclasses import replace
from threading import Event
from unittest.mock import Mock, call

import pytest

from app.capabilities import MEDIA_OUT_IMAGE
from app.core import CoreError
from app.media import MediaLibrary
from app.memory_pager import estimate_media_tokens
from app.mod_host import OutboundMessage
from app.session import TurnCoordinator
from tests.test_c4_host_media import make_host  # noqa: F401
from tests.test_c4_media_service import _fake_av, _png, _wav  # noqa: F401
from tests.test_c4_outbound_host import _generate
from tests.test_session import _background, _build_core, _wait_for


@contextmanager
def _session(root, host, *, media=True, library=None, dispatch=None):
    with _build_core(root, ('正常回复', '下一轮'), media_enabled=media) as core:
        core.config = replace(core.config, output=replace(core.config.output, strip_bubbles=True))
        core.pager._media_library = library
        users, replies, errors = [], [], []
        coordinator = TurnCoordinator(
            core, host=host, media_library=library, base_window=10,
            on_user_message=users.append, on_reply=replies.append, on_error=errors.append,
        )
        if dispatch is not None:
            coordinator._on_outbound_media = dispatch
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


def _assert_private(data, *markers):
    for payload in (_png(), _wav()):
        assert payload not in data
        assert base64.b64encode(payload) not in data
    for marker in ('base64', 'rkey', 'invalid.example', *markers):
        assert marker.encode() not in data


def test_mixed_poll_commits_finished_replies_once_and_only_charges_user_media(
    tmp_path, make_host, monkeypatch, caplog,
):
    host, image, audio, draw, voice = _generate(make_host())
    memory = tmp_path / 'memory'
    library = MediaLibrary(memory)
    index = memory / 'media/index.jsonl'
    before = index.read_bytes()
    refs = (audio, image, audio)
    group = (OutboundMessage('  图文  ', refs), OutboundMessage('文本输入'), OutboundMessage('语音', (audio,)))
    hook = Mock(side_effect=[(group,), ()])
    monkeypatch.setattr(host, 'call_hook', hook)
    delivered = []

    def dispatch(text, paths):
        delivered.append((text, paths, _rows(core)[-1]))

    with _session(tmp_path, host, library=library, dispatch=dispatch) as (core, coordinator, users, replies):
        commit = Mock(wraps=core.commit)
        monkeypatch.setattr(core, 'commit', commit)
        _turn(coordinator)
        assert hook.call_args_list == [call('poll_outbound')]
        # C6b：纯文本出站是一条已完成的 assistant 回复，绝不伪造 user 行。
        assert users == ['触发'] and replies == ['文本输入', '正常回复']
        assert core.client.calls == 1 and not core.client.rich_calls
        # 出站文本不得成为本轮输入：请求文本只含真实用户消息。
        assert core.client.call_log[0][2].endswith('触发')
        assert '文本输入' not in core.client.call_log[0][2]
        assert commit.call_count == 4
        assert commit.call_args_list[:3] == [
            call(None, '  图文  ', media_refs=list(refs)), call(None, '文本输入'),
            call(None, '语音', media_refs=[audio]),
        ]
        assert _rows(core) == [
            ('user', '触发', ()), ('assistant', '图文', refs), ('assistant', '文本输入', ()),
            ('assistant', '语音', (audio,)), ('assistant', '正常回复', ()),
        ]
        assert delivered == [
            ('图文', refs, ('assistant', '图文', refs)),
            ('语音', (audio,), ('assistant', '语音', (audio,))),
        ]
        assert core.stats()['window_tokens'] == sum(core.pager._estimator(text) for _, text, _ in _rows(core))
        prefix = core.raw_log.path.read_bytes()
        _turn(coordinator, '看图', [image])
        assert core.client.calls == 2 and replies == ['文本输入', '正常回复', '下一轮']
        assert _rows(core)[5:] == [('user', '看图', (image,)), ('assistant', '下一轮', ())]
        weight = estimate_media_tokens(library.lookup_many([image])[image])
        assert weight > 0
        assert core.stats()['window_tokens'] == weight + sum(core.pager._estimator(t) for _, t, _ in _rows(core))
        system, history, elements, question = core.client.rich_calls[0]
        assert elements == ({'kind': 'image', 'data': _png(), 'mime': 'image/png'},)
        assert system == core.context_builder.system_instruction
        assert any('图文' in item['text'] for item in history)
        # 出站文本作为真实 assistant 历史存在，而不是被伪装成用户输入。
        assert any(
            item['role'] == 'assistant' and item['text'] == '文本输入' for item in history
        )
        assert not any(item['role'] == 'user' and '文本输入' in item['text'] for item in history)
        _assert_private(repr((system, history, question, core.client.call_log)).encode(), image, audio)
        raw = core.raw_log.path.read_bytes()
        assert raw.startswith(prefix)
        _assert_private(raw + caplog.text.encode())
    assert index.read_bytes() == before
    assert (memory / image).read_bytes() == _png() and (memory / audio).read_bytes() == _wav()
    draw.assert_called_once_with('画图')
    voice.assert_called_once_with('朗读')


def test_no_media_callback_falls_back_to_cleaned_reply(tmp_path, make_host, monkeypatch):
    host, image, *_ = _generate(make_host())
    monkeypatch.setattr(host, 'call_hook', Mock(return_value=((OutboundMessage('  插画  ', (image,)),),)))
    with _session(tmp_path, host) as (core, coordinator, users, replies):
        _turn(coordinator)
        assert users == ['触发'] and replies == ['插画', '正常回复']
        assert core.client.calls == 1
        assert _rows(core) == [('user', '触发', ()), ('assistant', '插画', (image,)), ('assistant', '正常回复', ())]


@pytest.mark.parametrize('failure', ['expired', 'commit', 'dispatch'])
def test_bad_envelope_warns_once_and_does_not_block_next_or_trigger(
    failure, tmp_path, make_host, monkeypatch, caplog,
):
    host, image, audio, *_ = _generate(make_host())
    group = (OutboundMessage('第一条', (image,)), OutboundMessage('第二条', (audio,)))
    monkeypatch.setattr(host, 'call_hook', Mock(return_value=(group,)))
    collect = host.collect_outbound

    def poll():
        messages = collect()
        if failure == 'expired':  # Valid when collected, stale before the coordinator commits it.
            (tmp_path / 'memory' / image).unlink()
        return messages

    monkeypatch.setattr(host, 'collect_outbound', poll)
    secret = 'sk-' + 'private' * 5
    detail = 'https://invalid.example/?' + 'rkey=' + secret + '&base64=' + base64.b64encode(_png()).decode()
    dispatch = Mock(side_effect=[RuntimeError(detail), None] if failure == 'dispatch' else None)
    with _session(tmp_path, host, dispatch=dispatch) as (core, coordinator, users, replies):
        original = core.commit

        def commit(ctx, reply, **kwargs):
            if failure == 'commit' and reply == '第一条':
                raise CoreError(detail)
            return original(ctx, reply, **kwargs)

        monkeypatch.setattr(core, 'commit', commit)
        caplog.clear()
        _turn(coordinator)
        first = [('assistant', '第一条', (image,))] if failure == 'dispatch' else []
        assert _rows(core) == [
            ('user', '触发', ()), *first, ('assistant', '第二条', (audio,)), ('assistant', '正常回复', ()),
        ]
        assert dispatch.call_args_list == [call(text, refs) for _, text, refs in first] + [call('第二条', (audio,))]
        assert users == ['触发'] and replies == ['正常回复'] and core.client.calls == 1
        warning, = [r for r in caplog.records if r.levelno >= logging.WARNING]
        assert warning.name == 'app.session' and warning.levelno == logging.WARNING
        assert warning.exc_info is None and warning.stack_info is None
        _assert_private(caplog.text.encode(), secret, image, audio, str(tmp_path), '第一条', '第二条')
        _assert_private(core.raw_log.path.read_bytes() + repr(core.client.call_log).encode(), secret)


def test_poll_error_redacts_formatted_exception_and_preserves_both_turns(tmp_path, caplog):
    secret = 'sk-' + 'private' * 5
    query_value = 'temporary-' + 'access' * 3
    url = 'https://invalid.example/media?rkey=' + query_value
    payload = base64.b64encode(_png()).decode()
    host = Mock()
    host.collect_outbound.side_effect = [RuntimeError(f'{secret} {url} data:image/png;base64,{payload}'), ()]

    with _session(tmp_path, host) as (core, coordinator, users, replies):
        caplog.clear()
        _turn(coordinator)
        _turn(coordinator, '继续')
        assert host.collect_outbound.call_count == core.client.calls == 2
        assert users == ['触发', '继续'] and replies == ['正常回复', '下一轮']
        assert _rows(core) == [
            ('user', '触发', ()), ('assistant', '正常回复', ()),
            ('user', '继续', ()), ('assistant', '下一轮', ()),
        ]
        record, = [r for r in caplog.records if r.levelno >= logging.WARNING]
        assert record.name == 'app.session' and record.levelno == logging.ERROR
        assert record.getMessage() == 'Outbound poll failed' and record.exc_info
        formatted = logging.Formatter().formatException(record.exc_info)
        _assert_private((caplog.text + formatted).encode(), secret, query_value)
        _assert_private(core.raw_log.path.read_bytes() + repr(core.client.call_log).encode(), secret, query_value)


def test_abort_after_collect_skips_commit_and_delivery(tmp_path, make_host, monkeypatch):
    host, image, *_ = _generate(make_host())
    monkeypatch.setattr(host, 'call_hook', Mock(return_value=((OutboundMessage('取消', (image,)),),)))
    collect = host.collect_outbound
    ready, release = Event(), Event()

    def poll():
        messages = collect()
        if messages:
            ready.set()
        assert release.wait(5)
        return messages

    monkeypatch.setattr(host, 'collect_outbound', poll)
    dispatch = Mock()
    with _session(tmp_path, host, dispatch=dispatch) as (core, coordinator, users, replies):
        coordinator.submit('触发')
        coordinator.flush()
        try:
            assert ready.wait(5)
            aborted = _background(lambda: coordinator.barrier(abort=True))
            assert coordinator._cancel.wait(5)
        finally:
            release.set()
        aborted.result(timeout=5)
        assert _rows(core) == [('user', '触发', ())]
        assert users == ['触发'] and not replies and core.client.calls == 0
        dispatch.assert_not_called()


@pytest.mark.parametrize('enabled,media', [(False, True), (True, False), (True, True)])
def test_text_only_matches_baseline_without_media_io_or_logs(
    enabled, media, tmp_path, make_host, monkeypatch, caplog,
):
    init = Mock(side_effect=AssertionError('unexpected media IO'))
    monkeypatch.setattr(MediaLibrary, '__init__', init)
    host = make_host(enabled=enabled, media=media)
    factory = Mock()
    if not (enabled and media):
        assert host.backend_registry.register(MEDIA_OUT_IMAGE, factory)
    text = '  原文\r\n🙂\t'
    hook = Mock(return_value=((OutboundMessage(text),),))
    monkeypatch.setattr(host, 'call_hook', hook)
    dispatch = Mock()
    results = []
    for name, current in [('baseline', None), ('actual', host)]:
        root = tmp_path / name
        root.mkdir()
        with _session(root, current, media=media, dispatch=dispatch) as (core, coordinator, users, replies):
            caplog.clear()
            caplog.set_level(logging.DEBUG, logger='app.session')
            caplog.set_level(logging.DEBUG, logger='app.mod_host')
            coordinator.submit('触发')
            if current is None and enabled:
                # C6b：纯文本出站是一条已完成的 assistant 回复，绝不排成 user 行。
                # 基线用一次显式 assistant 提交复现同一落盘顺序，逐字节对齐。
                core.commit(None, text)
            _wait_for(coordinator.barrier)
            rows = _rows(core)
            # 出站文本绝不触发 on_user_message，也绝不产生 user 行。
            assert users == ['触发']
            assert not any(role == 'user' and text in row_text for role, row_text, _ in rows)
            if enabled:
                assert [role for role, _, _ in rows] == ['user', 'assistant', 'assistant']
                assert rows[0][1] == '触发' and rows[2][1] == '正常回复'
                assert rows[1][1] == text.strip()
                # 已提交的出站文本分发到当前活跃端；基线无宿主，故不派发。
                assert replies == (['正常回复'] if current is None else [rows[1][1], '正常回复'])
            else:
                assert [role for role, _, _ in rows] == ['user', 'assistant']
                assert replies == ['正常回复']
            assert core.client.calls == 1
            results.append((core.raw_log.path.read_bytes(), core.client.call_log, core.stats()))
            assert not caplog.records
    assert results[0] == results[1]
    assert hook.call_count == int(enabled)
    dispatch.assert_not_called()
    init.assert_not_called()
    factory.assert_not_called()
    assert not (tmp_path / 'memory').exists()
