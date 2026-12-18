"""只使用内存对话、假 CC-11 句柄及 tmp_path 中的挂念池。"""
from types import SimpleNamespace

import pytest

from mods.mind_spark.analysis import (
    EXTRACT_TASK_CARD, build_extract_prompt, due_loops, parse_extract_result,
    remember_loop, screen_window,
)
from mods.mind_spark.params import Params
from mods.mind_spark.state import SparkState, SparkStore
from mods.mind_spark.vocab import RULE_SPECS

T = 1_700_000_000
TEXT = '今天下午 4 点有个汇报好紧张'
ANSWER = '我听着呢，慢慢说。'
NOW = T + 60 + 12 * 60


class FakeRules:
    def __init__(self):
        self.scans = []

    def scan_history(self, texts):
        self.scans.append(texts)
        return tuple(tuple(SimpleNamespace(rule_id=s['rule_id'], carried=False)
                           for s in RULE_SPECS if any(w in text for w in s['keywords']))
                     for text in texts)


def turn(text=TEXT, answer=ANSWER, mid=1, ts=T):
    return [SimpleNamespace(msg_id=mid, ts=ts, role='user', text=text),
            SimpleNamespace(msg_id=mid + 1, ts=ts + 60, role='assistant', text=answer)]


def result(**changes):
    return {'loop': dict({'msg_id': 1, 'evidence': TEXT, 'topic': '汇报', 'delay_minutes': 180}, **changes)}


def extract(rows, params=Params(), **changes):
    batch = screen_window(rows, FakeRules(), NOW, params)
    return parse_extract_result(result(**changes), batch, NOW, params)


def test_cooldown_and_incremental_bilateral_window():
    rules = FakeRules()
    rows = turn('我先忙', mid=1, ts=T - 5000) + turn(mid=3)
    params = Params(conversation_cooldown_minutes=15)
    assert screen_window(rows, rules, T + 959, params, cursor=2) is None
    assert screen_window(rows[:-1], rules, T + 960, params, cursor=2) is None
    assert not rules.scans
    batch = screen_window(rows, rules, T + 960, params, cursor=2)
    assert rules.scans == [[TEXT, ANSWER]]
    assert batch.candidates == (3,) and batch.end_id == 4
    prompt = build_extract_prompt(batch, params)
    assert TEXT in prompt and ANSWER in prompt and '我先忙' not in prompt
    assert EXTRACT_TASK_CARD['required'] == ['loop']
    assert screen_window(rows, rules, NOW, cursor=batch.end_id) is None
    assert screen_window(rows, rules, NOW, cursor=3) is None
    assert screen_window(rows, rules, T + 61, force=True).candidates == (1, 3)


@pytest.mark.parametrize('text', ['嗯嗯', '明天天气不错', '好想辞职', '真想吃火锅',
                                  '假如明天要面试', '开玩笑，我打算去面试', '明天的面试取消了'])
def test_no_request_for_chatter_or_assistant_only_clues(text):
    batch = screen_window(turn(text, TEXT), FakeRules(), NOW)
    assert batch.end_id == 2 and batch.candidates == ()
    assert build_extract_prompt(batch) is None
    assert parse_extract_result(result(msg_id=2), batch, NOW) is None


@pytest.mark.parametrize('bad', [None, [], {}, {'loop': []}, result(msg_id=True), result(msg_id=2),
                                 result(evidence='今天下午有个汇报'), result(evidence='汇报'),
                                 result(topic='面试'), result(delay_minutes='180'), result(delay_minutes=True),
                                 result(delay_minutes=-2), result(delay_minutes=0), result(delay_minutes=1800)])
def test_invalid_structured_output_or_unanchored_evidence(bad):
    batch = screen_window(turn(), FakeRules(), NOW)
    assert parse_extract_result(bad, batch, NOW) is None


def test_no_upstream_persist_due_once_and_no_replay(tmp_path):
    store = SparkStore(tmp_path)
    state = store.load(NOW)
    rows = turn()
    loop = extract(rows)
    assert loop.evidence == TEXT and loop.expires_at == T + 30 * 3600
    assert remember_loop(state, loop, NOW)
    store.save(state, NOW)
    state = store.load(NOW)
    due = T + 180 * 60
    assert not due_loops(state, rows, due - 1)
    assert due_loops(state, rows, due) == (loop,)
    assert due_loops(state, rows, due, consume=True) == (loop,)
    assert not due_loops(state, rows, due + 1, consume=True)
    assert not remember_loop(state, loop, due + 1)


@pytest.mark.parametrize(('text', 'reply'), [('汇报取消了', '知道了'), ('汇报很顺利', '太好了'),
                                            ('已经搞定了', '好'), ('回来啦', '汇报怎么样？')])
def test_close_during_extraction_or_before_echo(text, reply):
    rows = turn()
    latest = rows + turn(text, reply, 3, NOW)
    batch = screen_window(latest, FakeRules(), NOW + 1000)
    assert parse_extract_result(result(), batch, NOW + 1000) is None
    state = SparkState()
    loop = extract(rows)
    assert remember_loop(state, loop, NOW)
    assert not due_loops(state, latest, loop.due_at, consume=True)
    assert state.open_loops == []


def test_interruption_resumed():
    text = '我先去接电话，回来再聊'
    loop = extract(turn(text), evidence=text, topic='接电话')
    state = SparkState()
    assert remember_loop(state, loop, NOW)
    assert not due_loops(state, turn('我回来了', '继续吧', 3, NOW), loop.due_at)
    assert not state.open_loops


@pytest.mark.parametrize('hours', [24, 36])
def test_capacity_dedup_and_expiry_from_source_not_analysis(hours):
    params = Params(loop_limit=1, loop_ttl_hours=hours)
    state = SparkState()
    first = extract(turn(), params)
    assert remember_loop(state, first, NOW, params)
    later = turn(mid=3, ts=T + 1)
    batch = screen_window(later, FakeRules(), NOW + 1, params)
    repeated = parse_extract_result(result(msg_id=3), batch, NOW + 1, params)
    assert not remember_loop(state, repeated, NOW + 1, params)
    assert state.open_loops == [first]
    text = '我打算去面试'
    rows = turn(text, mid=5)
    second = extract(rows, params, msg_id=5, evidence=text, topic='面试')
    assert remember_loop(state, second, NOW + 2, params)
    assert state.open_loops == [second]
    expiry = T + hours * 3600
    assert second.expires_at == expiry
    assert not due_loops(state, rows, expiry, params)
    assert not state.open_loops
    assert not remember_loop(state, second, expiry, params)
    assert not build_extract_prompt(screen_window(rows, FakeRules(), expiry, params))
    assert parse_extract_result(result(msg_id=3), batch, expiry + 1, params) is None
