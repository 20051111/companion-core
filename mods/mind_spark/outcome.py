"""主动开口结果结算；只依赖本地状态，由运行层负责持久化与事件发布。"""
from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from .params import DEFAULTS, Params
from .state import SparkState

ON_PROACTIVE_OUTCOME = 'on_proactive_outcome'
OUTCOME_ENGAGED = 'engaged'
OUTCOME_UNANSWERED = 'unanswered'


@dataclass(frozen=True, slots=True)
class OutcomeResult:
    """一次观察产生的状态变化与至多一个待发布事件。"""

    changed: bool = False
    unlocked: bool = False
    event_name: str | None = None
    payload: dict[str, Any] | None = None


def _seconds(value: object) -> bool:
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def confirm_delivery(state: SparkState, receipt: object, now: float, *,
                     latest_user_msg_id: int = 0) -> bool:
    """仅凭宿主成功终态建锁，并以当时最新的真实用户行作为基线。

    空回复、生成失败、派发失败和拒绝在宿主契约中都不是 ``status == 'ok'``。
    已有锁时重复收到成功回执也不能重置计时或覆盖已发生的结算。
    """
    status = receipt.get('status') if isinstance(receipt, Mapping) else getattr(receipt, 'status', None)
    if (status != 'ok' or state.awaiting_reply or not _seconds(now)
            or type(latest_user_msg_id) is not int or latest_user_msg_id < 0):
        return False
    state.last_user_msg_id = max(state.last_user_msg_id, latest_user_msg_id)
    state.mark_sent(now)
    return True


def observe_user_message(state: SparkState, msg_id: object, role: object, at: object, *,
                         positive: bool = False) -> OutcomeResult:
    """只让更新的真实用户行解锁；普通回复本身不等于“积极接住”。

    ``positive=True`` 只能由运行层根据明确的积极回应证据传入。超时后的迟到回复
    仍可解锁，但保留原负向结算，绝不再发一条正向事件重复结算。
    """
    if (role != 'user' or type(msg_id) is not int or msg_id <= 0 or not _seconds(at)
            or msg_id <= state.last_user_msg_id):
        return OutcomeResult()
    was_awaiting = state.awaiting_reply
    was_settled = state.outcome_settled
    unlocked = state.observe_user(msg_id)
    if not was_awaiting:
        return OutcomeResult(changed=True)
    if not unlocked:  # SparkState 是唯一游标实现；防御未来实现变化，不猜测解锁。
        return OutcomeResult()
    if positive is not True or was_settled or state.last_proactive_at is None:
        return OutcomeResult(changed=True, unlocked=True)
    state.outcome_settled = True
    payload = {
        'outcome': OUTCOME_ENGAGED,
        'at': at,
        'sent_at': state.last_proactive_at,
        'msg_id': msg_id,
        'reason': '用户明确回应了上一条主动消息',
    }
    return OutcomeResult(changed=True, unlocked=True,
                         event_name=ON_PROACTIVE_OUTCOME, payload=payload)


def poll_unanswered(state: SparkState, now: float, params: Params = DEFAULTS) -> OutcomeResult:
    """到时只结算一次未回复负反馈；熔断保持锁死，等待真实新用户行。"""
    sent_at = state.last_proactive_at
    if (not state.awaiting_reply or state.outcome_settled or sent_at is None
            or not _seconds(now) or now < sent_at + params.unanswered_minutes * 60):
        return OutcomeResult()
    state.outcome_settled = True
    payload = {
        'outcome': OUTCOME_UNANSWERED,
        'at': now,
        'sent_at': sent_at,
        'unanswered_minutes': params.unanswered_minutes,
        'reason': '上一条主动消息发出后长时间未收到新用户回复',
    }
    return OutcomeResult(changed=True, event_name=ON_PROACTIVE_OUTCOME, payload=payload)
