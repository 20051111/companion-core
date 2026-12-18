from dataclasses import replace
from datetime import datetime

import pytest

from mods.mind_spark import engine
from mods.mind_spark.analysis import Line
from mods.mind_spark.gates import ENTER_SLEEP, WAKE
from mods.mind_spark.intake import SignalInbox
from mods.mind_spark.state import OpenLoop, SparkState, SparkStore

NOW = datetime(2026, 5, 12, 12).timestamp()
ROWS = (Line(1, NOW - 7200, 'user', '上午有个面试'), Line(2, NOW - 3600, 'assistant', '祝顺利'))
DAY = engine.Moment(NOW, ROWS)
FACT = '下午有暴雨预警'
PASS = {'verdict': {'authentic': True, 'natural': True, 'necessary': True}}


def inbox_with_signal(state, **extras):
    inbox = SignalInbox()
    assert inbox.receive(dict(source='fake', fact=FACT, cooldown_label='rain',
                              generated_at=NOW, ttl_seconds=600, **extras), state, NOW)
    return inbox


def loop():
    return OpenLoop('loop:1:面试', ROWS[0].text, NOW - 60, NOW + 3600)


def test_no_peers_one_echo_only_after_success_and_persistent_fuse(tmp_path):
    state = SparkState(open_loops=[loop()])
    inbox = inbox_with_signal(state)
    pending = engine.prepare(state, inbox, DAY)
    assert pending.scene == 'echo' and not pending.brief
    assert all(row.text in pending.prompt for row in ROWS)
    ready = engine.finish(state, inbox, DAY, pending, PASS)
    assert ready.brief and ROWS[0].text in ready.brief and FACT not in ready.brief
    assert not engine.settle(state, inbox, pending, {'status': 'ok'}, NOW)
    assert not engine.settle(state, inbox, ready, {'status': 'failed'}, NOW)
    assert state.open_loops == [loop()] and not state.awaiting_reply
    assert engine.settle(state, inbox, ready, {'status': 'ok'}, NOW)
    assert not state.open_loops and not state.cooldowns
    store = SparkStore(tmp_path)
    store.save(state, NOW)
    restored = store.load(NOW)
    for event in ('', WAKE, ENTER_SLEEP):
        assert engine.prepare(restored, inbox, DAY, event=event, force=True).reason == 'awaiting_reply'
    assert engine.poll_unanswered(restored, NOW + 7200).payload['outcome'] == 'unanswered'
    assert engine.prepare(restored, inbox, replace(DAY, now=NOW + 14400)).reason == 'awaiting_reply'
    assert not engine.observe_user_message(restored, 1, 'user', NOW + 14400).unlocked
    late = engine.observe_user_message(restored, 3, 'user', NOW + 14400, positive=True)
    assert late.unlocked and not late.event_name


def test_sleep_not_bypassed_by_reminder_metadata_or_warmth():
    state = SparkState()
    inbox = inbox_with_signal(state, kind='strong', scene='routine_keeper', bypass_sleep=True)
    asleep = replace(DAY, mood={'clinginess': '贴近'}, sleep={'state': 'SLEEPING'})
    blocked = engine.prepare(state, inbox, asleep, force=True)
    assert blocked.reason == 'sleeping' and not blocked.prompt
    assert inbox.pending(state, NOW) and not state.cooldowns
    assert engine.prepare(state, inbox, replace(asleep, sleep={'hard_limit': NOW})).reason == 'hard_limit'


@pytest.mark.parametrize('role', ['user', 'assistant'])
def test_already_discussed_and_closed_filtered_before_judging(role):
    state = SparkState(open_loops=[loop()])
    inbox = inbox_with_signal(state)
    rows = ROWS + (Line(3, NOW - 2400, 'user', '面试取消了'), Line(4, NOW - 1800, role, FACT))
    blocked = engine.prepare(state, inbox, replace(DAY, window=rows))
    assert blocked.reason == 'already_mentioned' and not blocked.prompt
    assert not state.open_loops and not state.awaiting_reply


@pytest.mark.parametrize('field', ['authentic', 'natural', 'necessary', None])
def test_veto_or_missing_result_leaves_only_fact_and_suppresses_repeat(field):
    state = SparkState()
    inbox = inbox_with_signal(state)
    pending = engine.prepare(state, inbox, DAY)
    assert pending.scene == 'signal' and FACT in pending.prompt
    result = {'verdict': {**PASS['verdict'], field: False}} if field else None
    stopped = engine.finish(state, inbox, DAY, pending, result)
    assert stopped.reason == 'vetoed' and not stopped.brief
    assert [note.summary for note in state.notes] == [FACT]
    assert engine.prepare(state, inbox, DAY).reason == 'repeat'
    assert not state.cooldowns and not state.awaiting_reply


def test_refresh_after_worker_and_confirm_signal():
    state = SparkState()
    inbox = inbox_with_signal(state)
    pending = engine.prepare(state, inbox, DAY)
    new = replace(DAY, window=ROWS + (Line(3, NOW, 'user', '回来了'),))
    assert engine.finish(state, inbox, new, pending, PASS).reason == 'conversation'
    ready = engine.finish(state, inbox, DAY, pending, PASS)
    assert ready.scene == 'signal' and FACT in ready.brief and not ready.prompt
    assert inbox.pending(state, NOW) and not state.cooldowns
    assert engine.settle(state, inbox, ready, {'status': 'ok'}, NOW)
    assert state.cooldowns['rain'] > NOW and state.awaiting_reply
    assert engine.observe_user_message(state, 3, 'user', NOW + 60, positive=True).payload['outcome'] == 'engaged'
    assert not inbox.pending(state, NOW + 60)


def test_expiry_while_judging_cannot_authorize_a_different_candidate():
    state = SparkState()
    inbox = inbox_with_signal(state)
    pending = engine.prepare(state, inbox, DAY)
    assert not engine.finish(state, inbox, replace(DAY, now=NOW + 600), pending, PASS).brief
    assert not state.cooldowns and state.last_proactive_at is None


def test_wake_catchup_first_and_morning_uses_one_real_anchor():
    state = SparkState()
    inbox = inbox_with_signal(state)
    yesterday = tuple(replace(row, ts=row.ts - 14 * 3600) for row in ROWS)
    moment = replace(DAY, window=yesterday)
    assert engine.prepare(state, inbox, moment, event=WAKE, payload={'has_pending': True}).reason == 'catchup'
    pending = engine.prepare(state, inbox, moment, event=WAKE)
    assert pending.scene == 'goodmorning'
    assert not engine.finish(state, inbox, moment, pending, PASS, payload={'has_pending': True}).brief
    ready = engine.finish(state, inbox, moment, pending, PASS)
    assert FACT in ready.brief and engine.settle(state, inbox, ready, {'status': 'ok'}, NOW)
    assert state.cooldowns['rain'] > NOW


def test_sleep_event_only_closes_chat_and_never_repeats_farewell():
    state = SparkState(open_loops=[loop()])
    inbox = inbox_with_signal(state)
    moment = replace(DAY, sleep={'state': 'SLEEPING'})
    bye = tuple(replace(r, text='晚安') for r in ROWS)
    assert engine.prepare(state, inbox, replace(moment, window=bye), event=ENTER_SLEEP).reason == 'farewell'
    pending = engine.prepare(state, inbox, moment, event=ENTER_SLEEP)
    ready = engine.finish(state, inbox, moment, pending, PASS)
    assert ready.scene == 'goodnight' and FACT not in ready.brief
    assert engine.settle(state, inbox, ready, {'status': 'ok'}, NOW)
    assert state.open_loops == [loop()] and not state.cooldowns


def test_silence_needs_real_history_and_yields_to_specific_trigger():
    state = SparkState()
    inbox = SignalInbox()
    assert not engine.prepare(state, inbox, engine.Moment(NOW)).prompt
    quiet = replace(DAY, window=tuple(replace(r, ts=r.ts - 14 * 3600) for r in ROWS))
    pending = engine.prepare(state, inbox, quiet)
    assert pending.scene == 'silence' and ROWS[0].text in pending.prompt
    assert engine.prepare(state, inbox_with_signal(state), quiet).scene == 'signal'
