"""第一道纯规则门禁。放行只授权继续评估指定场景，不代表可以发送。"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from math import ceil

from .analysis import Line, _lines
from .params import DEFAULTS, Params
from .state import SparkState

ENTER_SLEEP = 'on_entering_sleep'
WAKE = 'on_woke_up'
WIND_DOWN = 'on_entering_winding_down'


@dataclass(frozen=True, slots=True)
class GateDecision:
    allowed: bool
    reason: str
    scene: str
    cooldown_seconds: int = 0


def _goodnight(rows: tuple[Line, ...], local: datetime, payload: dict) -> str:
    if payload.get('bilateral_farewell') or payload.get('suppress_goodnight'):
        return 'farewell'
    start = local.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    last = {r.role: r.text for r in rows if r.ts >= start and r.text.strip()}
    if len(last) < 2:
        return 'no_chat_today'
    farewell = ('晚安', '好梦', '明天见', '先睡了', '睡啦', '早点休息')
    if all(any(word in text for word in farewell) for text in last.values()):
        return 'farewell'
    return 'ok'


def _morning(rows: tuple[Line, ...], local: datetime, mood: dict, has_anchor: bool) -> str:
    yesterday = (local - timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    recent = [r for r in rows if r.ts >= yesterday.timestamp() and r.text.strip()]
    if len({r.role for r in recent}) < 2:
        return 'no_recent_chat'
    if has_anchor or mood.get('mood') == '暖' or mood.get('clinginess') == '贴近':
        return 'ok'
    # 只算双方来回，不把同一方连发的气泡当作热络互动。
    evening = yesterday.replace(hour=18).timestamp()
    roles = [r.role for r in recent if r.ts >= evening]
    return 'ok' if sum(a != b for a, b in zip(roles, roles[1:])) >= 3 else 'no_morning_anchor'


def check_gate(state: SparkState, window, now: float, params: Params = DEFAULTS, *,
               sleep: dict | None = None, mood: dict | None = None, event: str = '',
               payload: dict | None = None, has_anchor: bool = False,
               force: bool = False) -> GateDecision:
    """event 只传宿主作息事件名，不从外部纸条的 scene 推断早晚安。

    has_anchor 指已核实时效的今日事实。强托付由独立提醒通道送达，本门禁
    不承认任何穿透标记。调试 force 只跳过对话等待，不缩短主动间隔。
    """
    scene = {ENTER_SLEEP: 'goodnight', WAKE: 'morning'}.get(event, 'normal')
    if state.awaiting_reply:
        return GateDecision(False, 'awaiting_reply', scene)

    sleep, mood, payload = sleep or {}, mood or {}, payload or {}
    phase = sleep.get('state')
    local = datetime.fromtimestamp(now)
    if phase == 'WAKING_UP' or any(
        info.get('has_pending') or info.get('defer_proactive') or info.get('pending_count', 0) > 0
        for info in (sleep, payload if event == WAKE else {})
    ):
        return GateDecision(False, 'catchup', scene)
    # 入睡节点仅允许收尾，绝不借此放行普通话题。醒来后的旧计划不再限流。
    if event != ENTER_SLEEP:
        wake = sleep.get('planned_wake', 0)
        if not wake or now < wake:
            if 0 < sleep.get('hard_limit', 0) <= now:
                return GateDecision(False, 'hard_limit', scene)
            if 0 < sleep.get('wind_down_start', 0) <= now:
                return GateDecision(False, 'winding_down', scene)
        if phase == 'SLEEPING':
            return GateDecision(False, 'sleeping', scene)
        if phase == 'WINDING_DOWN' or event == WIND_DOWN:
            return GateDecision(False, 'winding_down', scene)
        if not phase and not params.online_start_hour <= local.hour < params.online_end_hour:
            return GateDecision(False, 'offline', scene)
    if mood.get('clinginess') == '收着' or mood.get('mood') == '闷':
        return GateDecision(False, 'withdrawn', scene)

    rows = tuple(r for r in _lines(window) if r.ts <= now)
    waits = {'proactive_interval': 0, 'conversation': 0}
    if state.last_proactive_at is not None:
        waits['proactive_interval'] = state.last_proactive_at + params.min_proactive_interval_minutes * 60 - now
    if rows and not force:
        waits['conversation'] = max(r.ts for r in rows) + params.conversation_cooldown_minutes * 60 - now
    reason = max(waits, key=waits.get)
    if waits[reason] > 0:
        return GateDecision(False, reason, scene, ceil(waits[reason]))

    reason = 'ok'
    if event == ENTER_SLEEP:
        reason = _goodnight(rows, local, payload)
    elif event == WAKE:
        reason = _morning(rows, local, mood, has_anchor or any(loop.due(now) for loop in state.open_loops))
    return GateDecision(reason == 'ok', reason, scene)
