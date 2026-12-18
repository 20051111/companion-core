"""C7d 提醒只走普通主动裁决；无宿主、模型或生产数据访问。"""
from dataclasses import replace
from datetime import datetime

import pytest

from mods.mind_spark import engine
from mods.mind_spark.analysis import Line
from mods.mind_spark.gates import ENTER_SLEEP, WAKE
from mods.mind_spark.intake import SignalInbox
from mods.mind_spark.reminders import ReminderCandidate, ReminderLedger
from mods.mind_spark.state import SparkState

NOW = datetime(2026, 5, 12, 12).timestamp()
ROWS = (Line(1, NOW - 7200, 'user', '看了本书'), Line(2, NOW - 3600, 'assistant', '哪一本？'))
DAY = engine.Moment(NOW, ROWS)
FACT = ReminderCandidate('a', '下午三点面试', NOW + 10800)
AFTER = replace(FACT, followup=True, target_time=NOW - 90000)
PASS = {'verdict': {'authentic': True, 'natural': True, 'necessary': True}}


@pytest.mark.parametrize('item', [FACT, AFTER])
@pytest.mark.parametrize('moment,reason', [
    (replace(DAY, sleep={'state': 'SLEEPING'}), 'sleeping'),
    (replace(DAY, sleep={'state': 'WINDING_DOWN'}), 'winding_down'),
    (replace(DAY, sleep={'has_pending': True}), 'catchup'),
    (replace(DAY, mood={'clinginess': '收着'}), 'withdrawn'),
    (replace(DAY, mood={'clinginess_value': 0.1}), 'cold_mood'),
    (replace(DAY, window=(replace(ROWS[0], ts=NOW),)), 'conversation'),
])
def test_absolute_gates_before_judging(item, moment, reason):
    blocked = engine.prepare(SparkState(), SignalInbox(), moment, reminders=(item,))
    assert blocked.reason == reason and not blocked.prompt and not blocked.brief
    fused = engine.prepare(SparkState(awaiting_reply=True), SignalInbox(), moment, reminders=(item,))
    assert fused.reason == 'awaiting_reply' and not fused.prompt


@pytest.mark.parametrize('kwargs', [{'event': WAKE}, {'event': ENTER_SLEEP}, {'force': True}])
def test_no_special_scene_borrows_reminders(kwargs):
    result = engine.prepare(SparkState(), SignalInbox(), DAY, reminders=(FACT,), **kwargs)
    assert result == engine.prepare(SparkState(), SignalInbox(), DAY, **kwargs)
    assert FACT.text not in result.prompt


@pytest.mark.parametrize('role', ['assistant', 'user'])
def test_discussed_fact_skipped_and_actual_origin_preserved(role):
    moment = replace(DAY, window=ROWS + (Line(3, NOW - 1800, role, FACT.text + '，知道了'),))
    state, inbox = SparkState(), SignalInbox()
    blocked = engine.prepare(state, inbox, moment, reminders=(FACT,))
    assert blocked.reason == 'already_mentioned' and not blocked.prompt
    other = ReminderCandidate('b', '今晚有课', NOW + 20000)
    pending = engine.prepare(state, inbox, moment, reminders=(FACT, other))
    assert pending.origin is other and not pending.candidate.fresh
    assert all(row.text in pending.prompt for row in moment.window)


@pytest.mark.parametrize('field', ['authentic', 'natural', 'necessary', None])
def test_veto_suppresses_only_same_phase(field):
    state, inbox = SparkState(), SignalInbox()
    pending = engine.prepare(state, inbox, DAY, reminders=(FACT,))
    verdict = {'verdict': {**PASS['verdict'], field: False}} if field else None
    rejected = engine.finish(state, inbox, DAY, pending, verdict, reminders=(FACT,))
    assert rejected.reason == 'vetoed' and not rejected.brief
    assert engine.prepare(state, inbox, DAY, reminders=(FACT,)).reason == 'repeat'
    followup = engine.prepare(state, inbox, DAY, reminders=(AFTER,))
    assert followup.prompt and followup.candidate.key != pending.candidate.key
    assert not state.awaiting_reply and not state.cooldowns


def test_finish_requires_same_live_fact_and_context():
    state, inbox = SparkState(), SignalInbox()
    pending = engine.prepare(state, inbox, DAY, reminders=(FACT,))
    assert pending.prompt and not pending.brief
    changed = replace(DAY, window=ROWS + (Line(3, NOW - 1800, 'assistant', '找到了吗？'),))
    for moment, latest in [
        (DAY, ()), (DAY, (replace(FACT, target_time=NOW + 2000),)),
        (DAY, (replace(FACT, text='改到四点'),)), (DAY, (AFTER,)),
        (changed, (FACT,)), (replace(DAY, sleep={'state': 'SLEEPING'}), (FACT,)),
    ]:
        assert not engine.finish(state, inbox, moment, pending, PASS, reminders=latest).brief
    assert not state.notes and not state.awaiting_reply


@pytest.mark.parametrize('item', [FACT, AFTER])
def test_brief_only_quotes_fact_never_worker_invention(item):
    state, inbox = SparkState(), SignalInbox()
    pending = engine.prepare(state, inbox, DAY, reminders=(item,))
    result = {**PASS, 'draft': '面试通过了，恭喜！'}
    ready = engine.finish(state, inbox, DAY, pending, result, reminders=(item,))
    assert ready.origin is item and not ready.prompt and ready.reason == 'ready'
    assert ready.brief.endswith('原始事实：' + item.text)
    assert '我记得你说过' in ready.brief and '不是用户新陈述' in ready.brief
    assert '不得补写细节、推断结果' in ready.brief and result['draft'] not in ready.brief
    assert all(row.text not in ready.brief for row in ROWS)


def test_only_successful_origin_is_recorded_across_restart(tmp_path):
    state, inbox = SparkState(), SignalInbox()
    ledger = ReminderLedger(tmp_path)
    facts = (dict(fact_id=FACT.fact_id, text=FACT.text, target_time=FACT.target_time,
                  status='active', reminded=0),)
    items = ledger.candidates(facts, now=NOW)
    pending = engine.prepare(state, inbox, DAY, reminders=items)
    ready = engine.finish(state, inbox, DAY, pending, PASS, reminders=items)
    assert not engine.settle(state, inbox, ready, {'status': 'failed'}, NOW)
    assert ledger.candidates(facts, now=NOW) == (FACT,)
    assert engine.settle(state, inbox, ready, {'status': 'ok'}, NOW)
    assert state.awaiting_reply and not state.cooldowns
    assert ledger.record_success(ready.origin, NOW)
    assert not ReminderLedger(tmp_path).candidates(facts, now=NOW)
    assert facts[0]['reminded'] == 0
