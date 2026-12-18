"""离线门禁：只传快照和合成双边行，不加载其它 Mod。"""
from datetime import datetime

import pytest

from mods.mind_spark.gates import ENTER_SLEEP, WAKE, WIND_DOWN, check_gate
from mods.mind_spark.params import Params
from mods.mind_spark.state import OpenLoop, SparkState


def at(hour, day=12):
    return datetime(2026, 5, day, hour).timestamp()


def chat(start, *texts):
    return tuple(dict(msg_id=i + 1, ts=start + i, role='assistant' if i % 2 else 'user', text=text)
                 for i, text in enumerate(texts))


TODAY = chat(at(14), '项目完成了', '恭喜呀')
LAST_NIGHT = chat(at(21, 11), '明天再聊', '好呀')


@pytest.mark.parametrize('event', ['', 'spark_signal', WIND_DOWN, ENTER_SLEEP, WAKE])
def test_unanswered_always_wins_even_after_timeout(event):
    state = SparkState()
    state.mark_sent(at(9, 11))
    state.outcome_settled = True
    blocked = check_gate(state, TODAY, at(18), event=event, force=True, has_anchor=True,
                         mood={'clinginess': '贴近'}, payload={'has_pending': True})
    assert not blocked.allowed and blocked.reason == 'awaiting_reply'
    assert state.awaiting_reply
    assert state.observe_user(5)
    assert check_gate(state, TODAY, at(18)).allowed


def test_default_window_without_any_peer():
    params = Params(online_start_hour=9, online_end_hour=21)
    for hour in (8, 21):
        assert check_gate(SparkState(), (), at(hour), params, force=True).reason == 'offline'
    for hour in (9, 20):
        result = check_gate(SparkState(), (), at(hour), params)
        assert result.allowed and result.scene == 'normal'
    assert check_gate(SparkState(), (), at(22), params, sleep={'state': 'AWAKE'}).allowed


@pytest.mark.parametrize(('sleep', 'reason'), [
    ({'state': 'SLEEPING'}, 'sleeping'),
    ({'state': 'WINDING_DOWN'}, 'winding_down'),
    ({'state': 'AWAKE', 'wind_down_start': at(20)}, 'winding_down'),
    ({'state': 'AWAKE', 'hard_limit': at(22), 'planned_wake': at(7, 13)}, 'hard_limit'),
])
def test_no_new_topics_or_reminder_bypass(sleep, reason):
    result = check_gate(SparkState(), TODAY, at(22), sleep=sleep, mood={'clinginess': '贴近'},
                        event='spark_signal', payload={'scene': 'goodnight', 'strong': True}, force=True)
    assert not result.allowed and result.reason == reason and result.scene == 'normal'


def test_wind_event_and_expired_plan():
    assert check_gate(SparkState(), TODAY, at(22), event=WIND_DOWN).reason == 'winding_down'
    plan = {'state': 'AWAKE', 'hard_limit': at(23, 11), 'planned_wake': at(7)}
    assert check_gate(SparkState(), (), at(8), sleep=plan).allowed


@pytest.mark.parametrize('mood', [{'mood': '闷', 'clinginess': '贴近'}, {'mood': '暖', 'clinginess': '收着'}])
@pytest.mark.parametrize('event', ['spark_signal', ENTER_SLEEP, WAKE])
def test_negative_feedback_converges(mood, event):
    result = check_gate(SparkState(), TODAY, at(18), mood=mood, event=event, has_anchor=True, force=True)
    assert not result.allowed and result.reason == 'withdrawn'


def test_both_sides_reset_conversation_wait_and_minimum_interval_is_hard():
    now = at(18)
    rows = chat(now - 60, '还在吗', '在呀')
    state = SparkState()
    for window, remaining in [(rows[:1], 660), (rows, 661)]:
        result = check_gate(state, window, now)
        assert not result.allowed and result.reason == 'conversation'
        assert result.cooldown_seconds == remaining
        assert check_gate(state, window, now + remaining).allowed
        assert check_gate(state, window, now, force=True).allowed
    state.mark_sent(at(17))
    state.observe_user(1)
    for force in (True, False):
        result = check_gate(state, rows, now, force=force)
        assert not result.allowed and result.reason == 'proactive_interval'
        assert result.cooldown_seconds == 7200
    assert check_gate(state, rows, at(20)).allowed


def test_goodnight_is_closure_only_and_requires_today():
    sleep = {'state': 'SLEEPING', 'hard_limit': at(23)}
    result = check_gate(SparkState(), TODAY, at(23), sleep=sleep, event=ENTER_SLEEP)
    assert result.allowed and result.scene == 'goodnight'
    assert not check_gate(SparkState(), TODAY, at(23), sleep=sleep).allowed
    for window in ((), LAST_NIGHT, TODAY[:1], TODAY[1:]):
        assert check_gate(SparkState(), window, at(23), sleep=sleep, event=ENTER_SLEEP).reason == 'no_chat_today'


@pytest.mark.parametrize(('rows', 'payload'), [
    (TODAY, {'suppress_goodnight': True}), (TODAY, {'bilateral_farewell': True}),
    (chat(at(21), '晚安啦', '好梦'), {}),
])
def test_skip_duplicate_farewell(rows, payload):
    result = check_gate(SparkState(), rows, at(22), event=ENTER_SLEEP, payload=payload, force=True)
    assert not result.allowed and result.reason == 'farewell'


@pytest.mark.parametrize(('sleep', 'payload'), [
    ({}, {'has_pending': True}), ({}, {'pending_count': 2}), ({}, {'defer_proactive': True}),
    ({'state': 'WAKING_UP'}, {}), ({'state': 'AWAKE', 'has_pending': True}, {'has_pending': False}),
])
def test_catchup_before_morning(sleep, payload):
    result = check_gate(SparkState(), LAST_NIGHT, at(8), event=WAKE, payload=payload, sleep=sleep,
                        mood={'mood': '暖'}, has_anchor=True, force=True)
    assert not result.allowed and result.reason == 'catchup'


def test_morning_needs_recent_contact_and_context():
    state = SparkState()
    assert check_gate(state, (), at(8), event=WAKE, has_anchor=True).reason == 'no_recent_chat'
    assert check_gate(state, LAST_NIGHT, at(8), event=WAKE).reason == 'no_morning_anchor'
    for kwargs in ({'mood': {'mood': '暖'}}, {'mood': {'clinginess': '贴近'}}, {'has_anchor': True}):
        result = check_gate(state, LAST_NIGHT, at(8), event=WAKE, **kwargs)
        assert result.allowed and result.scene == 'morning'
    active = chat(at(20, 11), '猜猜结果', '过了？', '对！', '恭喜！')
    assert check_gate(state, active, at(8), event=WAKE).allowed
    state.open_loops.append(OpenLoop('面试', '明早面试', at(8), at(10)))
    assert check_gate(state, LAST_NIGHT, at(8), event=WAKE).allowed
    assert not check_gate(state, LAST_NIGHT, at(10), event=WAKE).allowed
