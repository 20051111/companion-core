import sqlite3
from contextlib import closing
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock
from xml.etree import ElementTree

import pytest

from app.context_builder import ContextBuilder, format_local_time
from app.hard_facts import HardFactStore
from app.host_turn import HostTurnRequest
from app.rawlog import RawLog


NOW = 1765082340
HORIZON = 48 * 3600


@pytest.fixture
def facts(tmp_path):
    with closing(sqlite3.connect(tmp_path / 'facts.db')) as conn:
        yield HardFactStore(conn)


@pytest.fixture
def args(tmp_path):
    (tmp_path / 'SOUL.md').write_text('soul', encoding='utf-8')
    (tmp_path / 'USER.md').write_text('profile', encoding='utf-8')
    retriever = Mock()
    retriever.search.return_value = [
        SimpleNamespace(channel='vector', memory=SimpleNamespace(id='v1', fact_text='向量记忆')),
        SimpleNamespace(channel='glossary', memory=SimpleNamespace(id='g1', fact_text='术语')),
    ]
    return dict(
        raw_log=RawLog(tmp_path / 'raw_logs.jsonl', clock=lambda: NOW),
        store=SimpleNamespace(get_active_cursor=lambda: 0), retriever=retriever,
        memory_dir=tmp_path, timezone_name='Asia/Shanghai', clock=lambda: NOW,
    )


def add(facts, text, offset=None, *, expires=None):
    return facts.upsert(
        kind='日程约定' if offset is not None else '短期状态', text=text,
        target_time=None if offset is None else NOW + offset, valid_until=expires,
        now=NOW - 60, source_msg_ids=(1,),
    )


def test_upcoming_window_limit_and_order(args, facts):
    add(facts, '已过去', -1)
    add(facts, '此刻', 0)
    add(facts, '窗口之外', HORIZON + 1)
    add(facts, '边界约定', HORIZON)
    builder = ContextBuilder(**args, hard_facts=facts)
    text = builder.build('你好').user_text
    assert '边界约定' in text
    assert all(label not in text for label in ('已过去', '此刻', '窗口之外'))
    for i in range(9, 0, -1):
        add(facts, f'约定{i}', i * 60)
    text = builder.build('你好').user_text
    block = text.split('<hard_facts>\n')[1].split('</hard_facts>')[0]
    assert [line.split()[-1] for line in block.splitlines()] == [f'约定{i}' for i in range(1, 9)]


def test_dynamic_only_deduplicated_and_unexpired(args, facts, tmp_path):
    args['raw_log'].append('assistant', '历史消息')
    args['raw_log'].append('user', '最新输入 &')
    path = tmp_path / 'raw_logs.jsonl'
    before = path.read_bytes()
    add(facts, '图书馆 <预约> & 还书', 3600)
    add(facts, '图书馆借阅证')
    add(facts, '图书馆过期', 300, expires=NOW)
    old = add(facts, '图书馆取消', 600)
    facts.invalidate(old.fact_id, now=NOW)
    baseline = ContextBuilder(**args).build('图书馆')
    ctx = ContextBuilder(**args, hard_facts=facts).build('图书馆')
    assert path.read_bytes() == before
    assert ctx.system_instruction == baseline.system_instruction
    assert ctx.history == baseline.history == [{'role': 'assistant', 'text': '历史消息'}]
    assert ctx.recalled_ids == ('v1', 'g1')
    stamp = format_local_time(NOW + 3600, 'Asia/Shanghai')
    block = (
        f'<hard_facts>\n- [{stamp}] 图书馆 &lt;预约&gt; &amp; 还书\n'
        '- 图书馆借阅证\n</hard_facts>\n'
    )
    assert ctx.user_text == baseline.user_text.replace('<turn_context>', block + '<turn_context>')
    assert ctx.user_text.endswith('最新输入 &amp;')
    assert '向量记忆' in ctx.user_text and '术语' in ctx.user_text


@pytest.mark.parametrize('catchup', [False, True])
def test_host_uses_same_query_as_vector(args, facts, catchup):
    if catchup:
        rows = [args['raw_log'].append('user', text) for text in ('明天', '开会')]
        request = HostTurnRequest(pending_ids=tuple(row.msg_id for row in rows))
        query = '明天\n开会'
    else:
        request = HostTurnRequest(brief='主动简报')
        query = request.brief
    add(facts, query + '相关事实')
    spy = Mock(wraps=facts)
    ctx = ContextBuilder(**args, hard_facts=spy).build_host_turn(request)
    args['retriever'].search.assert_called_once_with(query, mark_accessed=False)
    spy.search.assert_called_once_with(query, limit=8, now=NOW, timezone_name='Asia/Shanghai')
    assert ctx.user_text.index('相关事实') < ctx.user_text.index('<injected_blocks>')
    assert '相关事实' not in ctx.system_instruction


def test_next_wednesday_afternoon_recalled_only_in_dynamic_tail(args, facts):
    now = int(datetime.fromisoformat('2026-12-19T03:00:00+08:00').timestamp())
    target = now + 108 * 3600  # Wednesday 15:00 Shanghai, 07:00 UTC
    args['clock'] = lambda: now
    for label, offset in [('评审会', 0), ('上午体检', -6), ('次日聚餐', 24), ('已取消的培训', 1)]:
        fact = facts.upsert(
            kind='日程约定', text=label, target_time=target + offset * 3600,
            source_msg_ids=(1,), now=now - 60,
        )
        if label == '已取消的培训':
            facts.invalidate(fact.fact_id, now=now)
    assert facts.upcoming(now=now) == []
    query = '下周三下午我要干嘛？'
    baseline = ContextBuilder(**args).build(query)
    builder = ContextBuilder(**args, hard_facts=facts)
    ctx = builder.build(query)
    block = '<hard_facts>\n- [2026-12-23 15:00:00 星期三] 评审会\n</hard_facts>\n'
    assert ctx.user_text == baseline.user_text.replace('<turn_context>', block + '<turn_context>')
    assert ctx.system_instruction == baseline.system_instruction
    assert '<hard_facts>' not in builder.build('怎么做番茄炒蛋？').user_text


def test_escaped_block_budget_and_both_channel_limits(args, facts):
    for i in range(10):
        add(facts, f'近期{i} ' + '<&>' * 2000, i + 1)
        add(facts, f'图书馆{i} ' + '&<>' * 2000)
    ctx = ContextBuilder(**args, hard_facts=facts).build('图书馆')
    start = ctx.user_text.index('<hard_facts>')
    end = ctx.user_text.index('</hard_facts>\n') + len('</hard_facts>\n')
    block = ctx.user_text[start:end]
    assert len(block) <= 4096
    root = ElementTree.fromstring(block)
    assert len(root) == 0
    lines = root.text.strip().splitlines()
    assert len(lines) == 16
    assert all(f'近期{i} <&>' in line for i, line in enumerate(lines[:8]))
    assert all('图书馆' in line and '&<>' in line for line in lines[8:])
    assert all(line.endswith('…') for line in lines)


def test_empty_and_disabled_are_identical(args, facts):
    disabled = ContextBuilder(**args)
    enabled = ContextBuilder(**args, hard_facts=facts)
    baseline = disabled.build('测试')
    assert '<hard_facts>' not in baseline.user_text
    assert enabled.build('测试') == baseline
    request = HostTurnRequest(brief='测试')
    assert enabled.build_host_turn(request) == disabled.build_host_turn(request)
    add(facts, '测试事实', 60)
    assert disabled.build('测试') == baseline


@pytest.mark.parametrize('failed, remaining', [('upcoming', '查询命中'), ('search', '近期安排')])
def test_one_lookup_failure_keeps_other_channel(args, facts, caplog, failed, remaining):
    add(facts, '查询命中')
    add(facts, '近期安排', 60)
    spy = Mock(wraps=facts)
    getattr(spy, failed).side_effect = sqlite3.OperationalError('database is locked')
    ctx = ContextBuilder(**args, hard_facts=spy).build('查询')
    assert remaining in ctx.user_text and '向量记忆' in ctx.user_text
    assert 'hard fact' in caplog.text
