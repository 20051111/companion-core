import pytest

from mods.mind_spark.intake import SignalInbox, SparkSignal, parse_signal
from mods.mind_spark.params import Params
from mods.mind_spark.state import SparkState


@pytest.mark.parametrize('source, kind, label, fact, hours, category', [
    ('weather_sense', 'cliff_drop', 'weather:cliff_drop', '今日最高温下降 10℃', 6, '气象'),
    ('life_calendar', 'birthday', 'life_calendar:birthday', '今天是用户生日', 12, '日历'),
])
def test_publisher_payloads(source, kind, label, fact, hours, category):
    ttl = hours * 3600
    payload = {
        'signal': 'spark_signal', 'source': source, 'kind': kind, 'fact': fact,
        'cooldown_label': label, 'ttl_seconds': ttl, 'generated_at': 100,
        'expires_at': 100 + ttl,
        'timeliness': f'客观{category}事实，约 {hours} 小时内有效，过期即作废',
    }
    signal = parse_signal(payload, 100)
    assert signal == SparkSignal(source, fact, label, 100, 100 + ttl, kind)
    assert signal.ttl_seconds == ttl
    assert parse_signal(payload, 100 + ttl) is None


@pytest.fixture
def payload():
    return dict(source='new_source', fact=' 新专辑已发布 ', cooldown_label='album',
                generated_at=100, ttl_seconds=60, scene='music')


def test_unknown_source_cannot_override_fuse(payload):
    inbox = SignalInbox()
    state = SparkState(awaiting_reply=True)
    payload.update(force_send=True, bypass_fuse=True, draft='不应保存')
    assert inbox.receive(payload, state, 101)
    assert inbox.pending(state, 101) == ()
    assert not state.cooldowns
    state.awaiting_reply = False
    assert inbox.pending(state, 102) == (
        SparkSignal('new_source', '新专辑已发布', 'album', 100, 160, scene='music'),
    )


@pytest.mark.parametrize('change', [
    {'signal': 'other'}, {'source': ''}, {'fact': '  '}, {'fact': None},
    {'cooldown_label': 1}, {'generated_at': None}, {'generated_at': 101},
    {'ttl_seconds': None}, {'ttl_seconds': 0}, {'ttl_seconds': -1},
    {'ttl_seconds': True}, {'expires_at': float('nan')}, {'expires_at': '200'},
    {'expires_at': 100}, {'expires_at': 99},
])
def test_invalid_payload(payload, change):
    assert not SignalInbox().receive(payload | change, SparkState(), 100)


def test_expiry_uses_first_deadline(payload):
    assert parse_signal(None, 100) is None
    del payload['fact']
    assert parse_signal(payload, 100) is None
    payload.update(fact='发布', expires_at=130)
    assert parse_signal(payload, 130) is None
    payload['expires_at'] = 200
    assert parse_signal(payload, 160) is None
    del payload['ttl_seconds']
    assert parse_signal(payload, 199).ttl_seconds == 100
    assert parse_signal(payload, 200) is None


def test_pending_dedup_and_expiry_do_not_start_cooldown(payload):
    state = SparkState()
    inbox = SignalInbox()
    assert inbox.receive(payload, state, 100)
    old, = inbox.pending(state, 100)
    newer = payload | {'generated_at': 120}
    assert not inbox.receive(newer, state, 120)
    assert inbox.pending(state, 159) == (old,)
    assert inbox.pending(state, 160) == ()
    assert inbox.receive(newer, state, 160)
    assert not inbox.consume(old, state, Params(), 160)
    current, = inbox.pending(state, 160)
    assert inbox.discard(current)
    assert not inbox.pending(state, 160)
    assert not state.cooldowns


def test_consumption_cools_only_matching_label(payload):
    state = SparkState()
    params = Params(signal_cooldown_hours=2)
    inbox = SignalInbox()
    assert inbox.receive(payload, state, 100)
    assert inbox.receive(payload | {'cooldown_label': 'concert'}, state, 100)
    album, concert = inbox.pending(state, 101)
    assert inbox.consume(album, state, params, 102)
    assert not inbox.consume(album, state, params, 103)
    assert inbox.pending(state, 103) == (concert,)
    assert state.cooldowns == {'album': 7302}
    fresh = payload | {'source': 'another', 'generated_at': 7300}
    assert not inbox.receive(fresh, state, 7301)
    assert inbox.receive(fresh, state, 7302)


def test_bounded_inbox_rechecks_state_before_evaluation(payload):
    inbox = SignalInbox(limit=2)
    state = SparkState()
    for label in ('a', 'b', 'c'):
        assert inbox.receive(payload | {'cooldown_label': label}, state, 100)
    assert [s.cooldown_label for s in inbox.pending(state, 100)] == ['b', 'c']
    state.cooldowns['b'] = 200
    assert [s.cooldown_label for s in inbox.pending(state, 101)] == ['c']
    assert not inbox.pending(state, 160)
