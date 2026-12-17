"""C6b：缺少水位写入能力可退回内存模式，已有写入器的异常不可忽略。"""

import logging
from contextlib import closing
from threading import Event
from types import SimpleNamespace

import pytest

from app.mod_host import PENDING_INBOX_KEY
from app.session import TurnCoordinator


class _MemoryCore:
    def __init__(self):
        self.config = SimpleNamespace()
        self.pager = SimpleNamespace(evict=lambda: None)
        self.inputs = []
        self.events = []

    def ingest_user(self, text, media):
        self.inputs.append(text)
        return SimpleNamespace(msg_id=len(self.inputs))

    def prepare(self, text, *, mark_accessed, cancel, last_msg_id):
        self.events.append(('prepare', text, last_msg_id))
        return text

    def generate(self, ctx, *, cancel):
        return '答：' + ctx

    def commit(self, ctx, reply):
        self.events.append(('commit', ctx, reply))
        return reply


def _coordinator(core, errors, *, base_window=60, reject_first=True):
    def lifecycle(name, args):
        turn, *reply = args
        core.events.append((name, turn.text, *reply))

    def gate(turn):
        core.events.append(('gate', turn.text))
        return not reject_first or turn.msg_ids != (1,)

    return TurnCoordinator(
        core, base_window=base_window, gate=gate, lifecycle=lifecycle,
        on_reply=lambda reply: core.events.append(('on_reply', reply)),
        on_error=errors.append,
    )


@pytest.mark.parametrize('read_only_store', [False, True], ids=['no-store', 'no-set-state'])
def test_memory_inbox_drains_once_with_complete_callbacks(read_only_store, caplog):
    core = _MemoryCore()
    if read_only_store:
        core.store = SimpleNamespace(get_state=lambda key: None)
    errors = []
    expected = []
    with caplog.at_level(logging.WARNING, logger='app.session'), closing(_coordinator(core, errors)) as turns:
        for msg_id, (text, prompt) in enumerate([
            ('积压', None), ('继续', '积压\n继续'), ('下一轮', '下一轮'),
        ], start=1):
            turns.submit(text)
            turns.barrier()
            expected.extend([('on_turn_start', text), ('gate', text)])
            if prompt is not None:
                reply = '答：' + prompt
                expected.extend([
                    ('prepare', prompt, msg_id), ('commit', prompt, reply),
                    ('on_turn_end', text, reply), ('on_reply', reply),
                ])
            assert errors == []
            assert core.events == expected
    assert core.inputs == ['积压', '继续', '下一轮']
    assert not [r for r in caplog.records if r.name == 'app.session' and r.levelno >= logging.WARNING]


@pytest.mark.parametrize('read_only_store', [False, True], ids=['no-store', 'no-set-state'])
@pytest.mark.parametrize('backlog', [False, True], ids=['empty', 'pending'])
def test_memory_inbox_commits_fifo_during_generation(read_only_store, backlog, caplog):
    generating = Event()
    release = Event()

    class BlockingCore(_MemoryCore):
        def generate(self, ctx, *, cancel):
            if not generating.is_set():
                generating.set()
                assert release.wait(5), '等待乙入队超时'
            return super().generate(ctx, cancel=cancel)

    core = BlockingCore()
    if read_only_store:
        core.store = SimpleNamespace(get_state=lambda key: None)
    errors = []
    with caplog.at_level(logging.WARNING, logger='app.session'), closing(
        _coordinator(core, errors, base_window=0, reject_first=backlog)
    ) as turns:
        try:
            if backlog:
                turns.submit('积压')
                assert turns._idle.wait(5), '旧积压尚未被闸门拦截'
            turns.submit('甲')
            assert generating.wait(5), '甲未进入生成阶段'
            turns.submit('乙')
        finally:
            release.set()
        assert turns._idle.wait(5), '甲乙两轮未完成'

    assert errors == []
    assert core.inputs == (['积压'] if backlog else []) + ['甲', '乙']
    expected = [('on_turn_start', '积压'), ('gate', '积压')] if backlog else []
    for msg_id, (text, prompt) in enumerate([
        ('甲', '积压\n甲' if backlog else '甲'), ('乙', '乙'),
    ], start=2 if backlog else 1):
        reply = '答：' + prompt
        expected.extend([
            ('on_turn_start', text), ('gate', text), ('prepare', prompt, msg_id),
            ('commit', prompt, reply), ('on_turn_end', text, reply), ('on_reply', reply),
        ])
    assert core.events == expected
    assert not [r for r in caplog.records if r.name == 'app.session' and r.levelno >= logging.WARNING]


def test_existing_writer_attribute_error_is_retried_and_reported(caplog):
    writes = []

    def set_state(key, value):
        writes.append((key, value))
        # 方法内部的 AttributeError 不能与缺少 set_state 属性混为一谈。
        raise AttributeError('writer backend unavailable')

    core = _MemoryCore()
    core.store = SimpleNamespace(get_state=lambda key: None, set_state=set_state)
    errors = []
    with caplog.at_level(logging.WARNING, logger='app.session'), closing(_coordinator(core, errors)) as turns:
        turns.submit('积压')
        turns.barrier()
    assert writes == [(PENDING_INBOX_KEY, '1')] * 2
    assert core.events == [('on_turn_start', '积压'), ('gate', '积压')]
    assert errors == []
    assert [r.getMessage() for r in caplog.records if r.name == 'app.session'] == [
        'pending inbox watermark not saved',
    ]
