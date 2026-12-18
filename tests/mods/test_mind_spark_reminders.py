"""C7d 提醒筛选与送达账本离线单测：固定时钟 + 只读事实视图，零真实数据与外部服务。"""
from __future__ import annotations

import json
from types import MappingProxyType

import pytest

from mods.mind_spark.reminders import (
    Delivery,
    ReminderCandidate,
    ReminderLedger,
    select_candidates,
)

HOUR = 3600.0
NOW = 1_700_000_000.0
TEXT = '下午三点和导师开会'


def fact(fact_id='f1', text=TEXT, *, target=NOW + HOUR, reminded=0, status='active'):
    return MappingProxyType({
        'fact_id': fact_id,
        'text': text,
        'target_time': target,
        'reminded': reminded,
        'status': status,
    })


def ledger(tmp_path):
    return ReminderLedger(tmp_path / 'mind_spark')


def delivered(tmp_path, fact_id='f1', text=TEXT, target=NOW + HOUR, reminded_at=NOW):
    store = ledger(tmp_path)
    assert store.record_success(ReminderCandidate(fact_id, text, target), reminded_at)
    return store


def test_empty_or_invalid_view_yields_nothing():
    assert select_candidates((), now=NOW) == ()
    assert select_candidates([], now=NOW) == ()
    assert select_candidates((fact(),), now=True) == ()
    assert select_candidates((fact(),), now=NOW, window_hours=float('inf')) == ()


def test_window_bounds_are_inclusive_and_sorted():
    rows = (fact('far', target=NOW + 24 * HOUR + 1), fact('late', target=NOW + 24 * HOUR),
            fact('past', target=NOW - 1), fact('edge', target=NOW))
    result = select_candidates(rows, now=NOW, window_hours=24)
    assert [item.fact_id for item in result] == ['edge', 'late']
    assert result[0] == ReminderCandidate('edge', TEXT, NOW)
    assert not any(item.followup for item in result)


def test_reminded_and_invalidated_are_skipped():
    rows = (fact('done', reminded=1), fact('dead', status='invalidated'), fact('live'))
    assert [item.fact_id for item in select_candidates(rows, now=NOW)] == ['live']


def test_invalid_entries_are_isolated():
    rows = ('not-a-mapping',
            MappingProxyType({'fact_id': '   ', 'text': TEXT, 'target_time': NOW + HOUR,
                              'reminded': 0, 'status': 'active'}),
            fact('blank', text='   '),
            fact('badtime', target=float('nan')),
            fact('boolreminded', reminded=False),
            fact('live'))
    assert [item.fact_id for item in select_candidates(rows, now=NOW)] == ['live']


def test_same_id_keeps_earliest_and_conflicting_row_blocks():
    rows = (fact('dup', target=NOW + 2 * HOUR), fact('dup', target=NOW + HOUR),
            fact('other', target=NOW + 3 * HOUR))
    result = select_candidates(rows, now=NOW)
    assert [(item.fact_id, item.target_time) for item in result] == [('dup', NOW + HOUR), ('other', NOW + 3 * HOUR)]
    assert select_candidates((fact('dup'), fact('dup', reminded=1)), now=NOW) == ()


def test_text_is_preserved_and_view_is_not_mutated():
    raw = '  下午三点和导师开会  '
    row = fact('f1', text=raw)
    rows = (row,)
    before = dict(row)
    result = select_candidates(rows, now=NOW)
    assert result[0].text == raw
    assert dict(row) == before
    assert rows == (row,)


def test_dedup_only_after_successful_record(tmp_path):
    store = ledger(tmp_path)
    rows = (fact('f1'),)
    assert [item.fact_id for item in store.candidates(rows, now=NOW)] == ['f1']
    assert [item.fact_id for item in store.candidates(rows, now=NOW)] == ['f1']
    assert not store.path.exists()
    assert not store.record_success(ReminderCandidate('f1', TEXT, NOW + HOUR), float('nan'))
    assert store.record_success(ReminderCandidate('f1', TEXT, NOW + HOUR), NOW)
    assert store.candidates(rows, now=NOW) == ()
    assert json.loads(store.path.read_text(encoding='utf-8')) == {
        'f1': {'text': TEXT, 'target_time': NOW + HOUR, 'reminded_at': NOW, 'followed_up_at': None}
    }
    assert not store.record_success(ReminderCandidate('f1', TEXT, NOW + HOUR), NOW + 60)
    assert store.get('f1') == Delivery(TEXT, NOW + HOUR, NOW)


def test_restart_does_not_remind_again(tmp_path):
    delivered(tmp_path)
    restarted = ledger(tmp_path)
    assert restarted.available
    assert restarted.get('f1') == Delivery(TEXT, NOW + HOUR, NOW)
    assert restarted.candidates((fact('f1'),), now=NOW) == ()


def test_reset_restores_eligibility(tmp_path):
    store = delivered(tmp_path)
    assert store.reset()
    assert store.get('f1') is None
    assert [item.fact_id for item in store.candidates((fact('f1'),), now=NOW)] == ['f1']
    assert [item.fact_id for item in ledger(tmp_path).candidates((fact('f1'),), now=NOW)] == ['f1']


def test_followup_is_off_by_default(tmp_path):
    store = delivered(tmp_path)
    late = NOW + 30 * HOUR
    rows = (fact('f2', target=late + HOUR),)
    assert [item.fact_id for item in store.candidates(rows, now=late)] == ['f2']
    assert [item.fact_id for item in store.candidates(rows, now=late, followup_enabled=False)] == ['f2']


def test_followup_needs_past_target_and_its_own_cooldown(tmp_path):
    store = delivered(tmp_path)
    rows = (fact('f2', target=NOW + 31 * HOUR),)
    early = NOW + 2 * HOUR
    assert [item.fact_id for item in store.candidates(rows, now=early, followup_enabled=True)] == []
    late = NOW + 30 * HOUR
    long_cooldown = store.candidates(rows, now=late, followup_enabled=True, followup_cooldown_hours=48)
    assert [item.fact_id for item in long_cooldown] == ['f2']
    result = {item.fact_id: item for item in store.candidates(rows, now=late, followup_enabled=True)}
    assert set(result) == {'f1', 'f2'}
    assert result['f1'] == ReminderCandidate('f1', TEXT, NOW + HOUR, followup=True)


def test_followup_at_most_once_per_fact(tmp_path):
    store = delivered(tmp_path)
    late = NOW + 30 * HOUR
    rows = (fact('f2', target=late + HOUR),)
    assert not store.record_success(ReminderCandidate('f1', TEXT, NOW + HOUR, followup=True), NOW + HOUR)
    candidate = next(item for item in store.candidates(rows, now=late, followup_enabled=True)
                    if item.fact_id == 'f1')
    assert store.record_success(candidate, late)
    assert not store.record_success(candidate, late + HOUR)
    assert store.get('f1').followed_up_at == late
    assert [item.fact_id for item in store.candidates(rows, now=late + HOUR, followup_enabled=True)] == ['f2']


def test_empty_view_never_follows_up_from_history(tmp_path):
    store = delivered(tmp_path)
    late = NOW + 30 * HOUR
    assert store.candidates((), now=late, followup_enabled=True) == ()
    assert store.candidates((fact('dead', status='invalidated'),), now=late, followup_enabled=True) == ()


def test_rescheduled_fact_blocks_stale_followup(tmp_path):
    store = delivered(tmp_path)
    late = NOW + 30 * HOUR
    rows = (fact('f1', target=late + HOUR), fact('f2', target=late + 2 * HOUR))
    assert [item.fact_id for item in store.candidates(rows, now=late, followup_enabled=True)] == ['f2']


def test_unreadable_ledger_is_not_silently_reset(tmp_path, caplog):
    path = tmp_path / 'mind_spark' / 'reminders.json'
    path.parent.mkdir()
    path.write_text('{', encoding='utf-8')
    store = ReminderLedger(tmp_path / 'mind_spark')
    assert not store.available
    assert store.candidates((fact('f1'),), now=NOW) == ()
    assert not store.record_success(ReminderCandidate('f1', TEXT, NOW + HOUR), NOW)
    assert path.read_text(encoding='utf-8') == '{'
    assert 'mind_spark' in caplog.text
    assert store.reset() and store.available and store.get('f1') is None


def test_write_failure_keeps_in_process_dedup(tmp_path, caplog):
    store = ledger(tmp_path)
    occupied = tmp_path / 'occupied'
    occupied.touch()
    store.path = occupied / 'reminders.json'
    assert not store.record_success(ReminderCandidate('f1', TEXT, NOW + HOUR), NOW)
    assert store.get('f1') == Delivery(TEXT, NOW + HOUR, NOW)
    assert store.candidates((fact('f1'),), now=NOW) == ()
    assert 'mind_spark' in caplog.text


def test_invalid_delivery_snapshot_is_rejected():
    with pytest.raises(ValueError):
        Delivery(' ', NOW + HOUR, NOW)
    with pytest.raises(ValueError):
        Delivery(TEXT, NOW + HOUR, NOW, followed_up_at=float('inf'))
