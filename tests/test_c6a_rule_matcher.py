"""CC-11: host-independent rule matching and turn windows."""

import logging
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from app.rule_matcher import RuleHit, RuleMatcher


@pytest.fixture
def matcher():
    return RuleMatcher()


def assert_hits(hits, *expected):
    assert isinstance(hits, tuple)
    assert all(isinstance(hit, RuleHit) for hit in hits)
    assert sorted((h.owner, h.rule_id, h.carried) for h in hits) == sorted(expected)


def test_rule_hit_three_argument_constructor_defaults_fragment_to_none():
    assert RuleHit('alpha', 'topic', False).fragment is None
    assert RuleHit('alpha', 'topic', True).fragment is None


def test_fragments_and_refreshed_windows_are_owner_local(matcher):
    assert matcher.register('alpha', 'topic', regexes=(r'编号[0-9]',), carry_turns=2)
    assert matcher.register('beta', 'topic', keywords=('a+b',), carry_turns=2)

    def scan(text):
        return sorted((h.owner, h.carried, h.fragment) for h in matcher.scan_turn(text))

    assert scan('查编号3和a+b。') == [('alpha', False, '编号3'), ('beta', False, 'a+b')]
    assert scan('继续') == [('alpha', True, None), ('beta', True, None)]
    assert scan('改查编号7。') == [('alpha', False, '编号7'), ('beta', True, None)]
    assert scan('继续') == [('alpha', True, None)]
    assert scan('然后') == [('alpha', True, None)]
    assert scan('结束') == []


def test_one_turn_collects_all_owners_once_per_rule(matcher):
    assert matcher.register('alpha', 'shared', keywords=('红', '红色'), carry_turns=1)
    assert matcher.register('beta', 'shared', keywords=('蓝',))
    assert matcher.register('alpha', 'number', regexes=(r'编号[0-9]',))
    hits = matcher.scan_turn('红色、红色、蓝，编号3')
    assert_hits(hits, ('alpha', 'shared', False), ('beta', 'shared', False),
                ('alpha', 'number', False))
    with pytest.raises(AttributeError):
        hits[0].carried = True
    assert_hits(matcher.scan_turn('蓝'), ('alpha', 'shared', True), ('beta', 'shared', False))
    assert matcher.scan_turn('继续') == ()


@pytest.mark.parametrize('literal', ['.*', '[', 'a+b', '(a+)+$', r'\d', '甲|乙'])
def test_keywords_are_substrings_not_regexes(matcher, literal):
    assert matcher.register('alpha', 'literal', keywords=(literal,))
    assert matcher.preview('甲 aab 123 aaa') == ()
    assert_hits(matcher.preview(f'前{literal}后'), ('alpha', 'literal', False))


def test_each_rule_runs_once_and_a_broken_pattern_is_isolated(matcher, monkeypatch):
    calls = []

    class FakePatterns:
        def __init__(self, *, keywords, regexes):
            self.name, = keywords

        def matches(self, text):
            calls.append((self.name, text))
            if self.name == 'broken':
                raise ValueError('pattern failure')
            return True

    monkeypatch.setattr('app.rule_matcher.compile_patterns', FakePatterns)
    for name in ('broken', 'first', 'second'):
        assert matcher.register(name, 'topic', keywords=(name,))
    assert_hits(matcher.scan_turn('本轮'), ('first', 'topic', False), ('second', 'topic', False))
    assert sorted(calls) == [('broken', '本轮'), ('first', '本轮'), ('second', '本轮')]


@pytest.mark.parametrize('method', ['scan_turn', 'preview', 'scan_history'])
def test_first_match_searches_once_even_on_miss_or_error(matcher, monkeypatch, method):
    calls = []

    class CountingPatterns:
        def __init__(self, *, keywords, regexes):
            self.name, = keywords

        def first_match(self, text):
            calls.append((self.name, 'first_match', text))
            if self.name == 'broken':
                raise ValueError('pattern failure')
            return self.name if self.name in text else None

        def matches(self, text):
            calls.append((self.name, 'matches', text))
            return self.name in text

    monkeypatch.setattr('app.rule_matcher.compile_patterns', CountingPatterns)
    names = ('broken', 'first', 'missing', 'second')
    for name in names:
        assert matcher.register(name, 'topic', keywords=(name,))
    text = 'first and second'
    if method == 'scan_history':
        hits, = matcher.scan_history([text])
    else:
        hits = getattr(matcher, method)(text)
    assert_hits(hits, ('first', 'topic', False), ('second', 'topic', False))
    assert {h.owner: h.fragment for h in hits} == {'first': 'first', 'second': 'second'}
    assert sorted(calls) == sorted((name, 'first_match', text) for name in names)


def test_only_direct_hits_restart_the_full_window(matcher):
    assert matcher.register('alpha', 'topic', keywords=('起点',), carry_turns=2)
    direct = ('alpha', 'topic', False)
    carried = ('alpha', 'topic', True)
    assert_hits(matcher.scan_turn('起点'), direct)
    assert_hits(matcher.scan_turn('然后'), carried)
    assert_hits(matcher.scan_turn('起点'), direct)
    assert_hits(matcher.scan_turn('然后'), carried)
    assert_hits(matcher.scan_turn('再然后'), carried)
    assert matcher.scan_turn('结束') == ()


def test_replacement_clears_only_the_replaced_window(matcher):
    for owner in ('alpha', 'beta'):
        assert matcher.register(owner, 'topic', keywords=('旧',), carry_turns=1)
    assert_hits(matcher.scan_turn('旧'), ('alpha', 'topic', False), ('beta', 'topic', False))
    assert matcher.register('alpha', 'topic', keywords=('新',), carry_turns=0)
    assert_hits(matcher.scan_turn('继续'), ('beta', 'topic', True))
    assert_hits(matcher.preview('旧'), ('beta', 'topic', False))
    assert_hits(matcher.scan_turn('新'), ('alpha', 'topic', False))
    assert matcher.scan_turn('继续') == ()


@pytest.mark.parametrize('invalid', [
    {'regexes': ('[',)},
    {'regexes': ('安全', '(a+)+$')},
    {'regexes': ('(a|aa)+$',)},
    {'carry_turns': -1},
    {'carry_turns': True},
    {'carry_turns': 101},
    {'carry_turns': 1.5},
    {'carry_turns': '2'},
])
def test_invalid_registration_is_atomic_even_with_live_window(matcher, invalid):
    assert matcher.register('alpha', 'topic', keywords=('新',), **invalid) is False
    assert not matcher.has_rules
    assert matcher.register('alpha', 'topic', keywords=('旧',), carry_turns=1)
    assert_hits(matcher.scan_turn('旧'), ('alpha', 'topic', False))
    assert matcher.register('alpha', 'topic', keywords=('新',), **invalid) is False
    assert matcher.preview('新 安全') == ()
    assert_hits(matcher.scan_turn('继续'), ('alpha', 'topic', True))
    assert matcher.scan_turn('继续') == ()
    assert_hits(matcher.scan_turn('旧'), ('alpha', 'topic', False))


def test_unregister_and_clear_do_not_resurrect_windows(matcher):
    keys = [('alpha', 'one'), ('alpha', 'two'), ('beta', 'one')]
    for key in keys:
        assert matcher.register(*key, keywords=('开始',), carry_turns=2)
    assert matcher.has_rules
    assert_hits(matcher.scan_turn('开始'), *((o, r, False) for o, r in keys))
    assert matcher.unregister('alpha', 'one') is True
    assert matcher.unregister('alpha', 'one') is False
    assert_hits(matcher.preview('开始'), ('alpha', 'two', False), ('beta', 'one', False))
    matcher.unregister_owner('alpha')
    assert_hits(matcher.preview('开始'), ('beta', 'one', False))
    for key in keys[:2]:
        assert matcher.register(*key, keywords=('开始',), carry_turns=2)
    assert_hits(matcher.scan_turn('继续'), ('beta', 'one', True))
    matcher.clear()
    assert not matcher.has_rules
    assert matcher.register('beta', 'one', keywords=('开始',), carry_turns=2)
    assert matcher.scan_turn('继续') == ()


def test_preview_and_history_neither_consume_nor_seed_turns(matcher):
    assert matcher.register('alpha', 'topic', keywords=('甲乙',), carry_turns=1)
    assert matcher.register('beta', 'topic', keywords=('丙',), carry_turns=1)
    alpha = ('alpha', 'topic', False)
    beta = ('beta', 'topic', False)
    assert_hits(matcher.scan_turn('甲乙'), alpha)
    assert_hits(matcher.preview('丙'), beta)
    preview, = matcher.preview('前丙后')
    assert preview.fragment == '丙'
    rows = matcher.scan_history(iter(['甲', '乙', '甲乙丙', '丙', '无']))
    assert isinstance(rows, tuple)
    assert len(rows) == 5
    assert rows[:2] == ((), ())
    assert_hits(rows[2], alpha, beta)
    assert {h.owner: h.fragment for h in rows[2]} == {'alpha': '甲乙', 'beta': '丙'}
    assert_hits(rows[3], beta)
    assert rows[3][0].fragment == '丙'
    assert rows[4] == ()
    filtered = matcher.scan_history(['甲乙丙', '丙'], owner='alpha')
    assert len(filtered) == 2
    assert_hits(filtered[0], alpha)
    assert filtered[0][0].fragment == '甲乙'
    assert filtered[1] == ()
    assert_hits(matcher.scan_turn('继续'), ('alpha', 'topic', True))
    assert matcher.preview('无') == ()
    assert matcher.scan_turn('继续') == ()


def test_empty_matcher_short_circuits_without_logging(caplog):
    def unread_history():
        pytest.fail('empty matcher consumed history')
        yield '未读取'

    with caplog.at_level(logging.DEBUG):
        matcher = RuleMatcher()
        assert not matcher.has_rules
        assert matcher.scan_turn('任意') == ()
        assert matcher.preview('任意') == ()
        assert matcher.scan_history(unread_history()) == ()
        assert matcher.scan_history(unread_history(), owner='alpha') == ()
    assert not caplog.records


def test_concurrent_replacement_never_exposes_a_gap_or_duplicate(matcher):
    assert matcher.register('alpha', 'topic', keywords=('甲',))
    gate = Barrier(2, timeout=10)  # Deadlock guard, not a performance assertion.
    words = ('乙', '甲') * 16

    def replace():
        for word in words:
            gate.wait()
            assert matcher.register('alpha', 'topic', keywords=(word,))
            gate.wait()

    with ThreadPoolExecutor(max_workers=1) as pool:
        writer = pool.submit(replace)
        try:
            for word in words:
                gate.wait()
                # Either snapshot must match exactly once, regardless of scheduling.
                assert_hits(matcher.scan_turn('甲乙'), ('alpha', 'topic', False))
                gate.wait()
                assert_hits(matcher.preview(word), ('alpha', 'topic', False))
                assert matcher.preview('甲' if word == '乙' else '乙') == ()
            writer.result()
        finally:
            gate.abort()
