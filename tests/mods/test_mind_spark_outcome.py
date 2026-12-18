from types import SimpleNamespace

import pytest

from mods.mind_spark.outcome import (
    ON_PROACTIVE_OUTCOME, OUTCOME_ENGAGED, OUTCOME_UNANSWERED, OutcomeResult,
    confirm_delivery, observe_user_message, poll_unanswered,
)
from mods.mind_spark.params import Params
from mods.mind_spark.state import SparkState, SparkStore

NOW = 1_700_000_000


def test_only_successful_host_delivery_establishes_lock_and_user_baseline():
    state = SparkState(last_user_msg_id=4)
    assert confirm_delivery(state, SimpleNamespace(status='ok'), NOW, latest_user_msg_id=7)
    assert state.last_proactive_at == NOW
    assert state.awaiting_reply and not state.last_replied and not state.outcome_settled
    assert state.last_user_msg_id == 7

    # 重复或迟到的成功回执不得重置锁与超时起点。
    assert not confirm_delivery(state, SimpleNamespace(status='ok'), NOW + 10, latest_user_msg_id=8)
    assert state.last_proactive_at == NOW and state.last_user_msg_id == 7


@pytest.mark.parametrize('receipt', [
    None,
    {},
    SimpleNamespace(status='failed', detail='empty reply'),
    SimpleNamespace(status='rejected'),
    SimpleNamespace(status='pending'),
])
def test_failed_empty_rejected_or_pending_receipt_does_not_lock(receipt):
    state = SparkState(last_user_msg_id=3)
    assert not confirm_delivery(state, receipt, NOW, latest_user_msg_id=5)
    assert state == SparkState(last_user_msg_id=3)


@pytest.mark.parametrize('role,msg_id', [('assistant', 9), ('user', 7), ('user', 6)])
def test_historical_user_and_ai_rows_cannot_unlock(role, msg_id):
    state = SparkState(last_user_msg_id=7)
    assert confirm_delivery(state, {'status': 'ok'}, NOW, latest_user_msg_id=7)
    assert observe_user_message(state, msg_id, role, NOW + 1) == OutcomeResult()
    assert state.awaiting_reply and state.last_user_msg_id == 7
    assert poll_unanswered(state, NOW + 1).payload is None


def test_explicit_engagement_settles_positive_once_but_ordinary_reply_does_not():
    state = SparkState()
    assert confirm_delivery(state, SimpleNamespace(status='ok'), NOW)
    result = observe_user_message(state, 12, 'user', NOW + 30, positive=True)
    assert result.changed and result.unlocked
    assert result.event_name == ON_PROACTIVE_OUTCOME
    assert result.payload == {
        'outcome': OUTCOME_ENGAGED,
        'at': NOW + 30,
        'sent_at': NOW,
        'msg_id': 12,
        'reason': '用户明确回应了上一条主动消息',
    }
    assert state.last_replied and state.outcome_settled and not state.awaiting_reply
    assert observe_user_message(state, 12, 'user', NOW + 31, positive=True) == OutcomeResult()
    assert poll_unanswered(state, NOW + 10_000) == OutcomeResult()

    ordinary = SparkState()
    assert confirm_delivery(ordinary, SimpleNamespace(status='ok'), NOW)
    result = observe_user_message(ordinary, 20, 'user', NOW + 30)
    assert result == OutcomeResult(changed=True, unlocked=True)
    assert ordinary.last_replied and not ordinary.awaiting_reply and not ordinary.outcome_settled
    assert poll_unanswered(ordinary, NOW + 10_000) == OutcomeResult()


def test_unanswered_settles_negative_once_and_keeps_lock_until_new_real_user():
    params = Params(unanswered_minutes=2)
    state = SparkState(last_user_msg_id=4)
    assert confirm_delivery(state, SimpleNamespace(status='ok'), NOW, latest_user_msg_id=7)
    assert poll_unanswered(state, NOW + 119, params) == OutcomeResult()

    result = poll_unanswered(state, NOW + 120, params)
    assert result.changed and not result.unlocked
    assert result.event_name == ON_PROACTIVE_OUTCOME
    assert result.payload == {
        'outcome': OUTCOME_UNANSWERED,
        'at': NOW + 120,
        'sent_at': NOW,
        'unanswered_minutes': 2,
        'reason': '上一条主动消息发出后长时间未收到新用户回复',
    }
    assert state.awaiting_reply and state.outcome_settled and not state.last_replied
    assert poll_unanswered(state, NOW + 120, params) == OutcomeResult()
    assert poll_unanswered(state, NOW + 1_000_000, params) == OutcomeResult()

    late = observe_user_message(state, 8, 'user', NOW + 1_000_001, positive=True)
    assert late == OutcomeResult(changed=True, unlocked=True)
    assert state.last_replied and state.outcome_settled and not state.awaiting_reply
    assert poll_unanswered(state, NOW + 2_000_000, params) == OutcomeResult()


def test_lock_settlement_and_late_reply_survive_persistence_reload(tmp_path):
    store = SparkStore(tmp_path)
    state = SparkState()
    assert confirm_delivery(state, SimpleNamespace(status='ok'), NOW, latest_user_msg_id=11)
    store.save(state, NOW)

    restored = store.load(NOW + 1)
    assert restored.awaiting_reply and restored.last_user_msg_id == 11
    assert poll_unanswered(restored, NOW + 60).payload is None
    assert observe_user_message(restored, 12, 'assistant', NOW + 61) == OutcomeResult()
    assert observe_user_message(restored, 11, 'user', NOW + 61) == OutcomeResult()
    first = poll_unanswered(restored, NOW + 60, Params(unanswered_minutes=1))
    assert first.payload['outcome'] == OUTCOME_UNANSWERED
    store.save(restored, NOW + 60)

    # 重载与重复轮询都不能重复回撤，更不能把锁静默清除。
    after_restart = store.load(NOW + 120)
    assert after_restart.awaiting_reply and after_restart.outcome_settled
    assert poll_unanswered(after_restart, NOW + 120, Params(unanswered_minutes=1)) == OutcomeResult()
    late = observe_user_message(after_restart, 13, 'user', NOW + 121, positive=True)
    assert late.unlocked and late.payload is None
    store.save(after_restart, NOW + 121)
    assert store.load(NOW + 122) == after_restart


def test_new_user_cursor_advances_without_lock_but_never_emits_feedback():
    state = SparkState()
    result = observe_user_message(state, 9, 'user', NOW)
    assert result == OutcomeResult(changed=True)
    assert state.last_user_msg_id == 9 and not state.awaiting_reply
    assert observe_user_message(state, 10, 'assistant', NOW + 1) == OutcomeResult()
    assert state.last_user_msg_id == 9
    assert confirm_delivery(state, {'status': 'ok'}, NOW + 2, latest_user_msg_id=8)
    assert state.last_user_msg_id == 9
    assert observe_user_message(state, 9, 'user', NOW + 3) == OutcomeResult()
    assert state.awaiting_reply
