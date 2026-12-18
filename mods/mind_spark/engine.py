"""串行运行层入口：prepare → 后台按 JUDGE_TASK_CARD 评估 → finish → 宿主回执 settle。

每一步传最新 Moment。这里只更新调用方的本地状态，不调模型、不发送、不发布事件。
回复和超时分别调用 observe_user_message / poll_unanswered，由运行层保存并发布结果。
"""
from __future__ import annotations

from dataclasses import dataclass, replace

from . import deliberation as d
from .analysis import _lines, due_loops
from .deliberation import JUDGE_TASK_CARD, Candidate, Moment
from .gates import ENTER_SLEEP, WAKE, check_gate
from .intake import SignalInbox, SparkSignal
from .outcome import confirm_delivery, observe_user_message, poll_unanswered
from .params import DEFAULTS, Params
from .reminders import ReminderCandidate
from .state import OpenLoop, SparkState

__all__ = ['Evaluation', 'Moment', 'JUDGE_TASK_CARD', 'prepare', 'finish', 'settle',
           'observe_user_message', 'poll_unanswered']


@dataclass(frozen=True, slots=True)
class Evaluation:
    """只有 prompt 非空才排队评估，只有 brief 非空才可请求主动回合。"""
    reason: str
    prompt: str = ''
    brief: str = ''
    candidate: Candidate | None = None
    origin: OpenLoop | SparkSignal | ReminderCandidate | None = None
    event: str = ''
    force: bool = False
    latest_user_msg_id: int = 0

    @property
    def scene(self) -> str:
        return self.candidate.scene if self.candidate else ''


def prepare(state: SparkState, inbox: SignalInbox, moment: Moment, params: Params = DEFAULTS,
            *, event: str = '', payload: dict | None = None, force: bool = False,
            reminders: tuple[ReminderCandidate, ...] = ()) -> Evaluation:
    """作息节点独占机会；提醒只参与未强制的普通评估。"""
    now = moment.now
    rows = tuple(row for row in _lines(moment.window or ()) if row.ts <= now)
    moment = replace(moment, window=rows)
    gate = check_gate(state, rows, now, params, sleep=moment.sleep, mood=moment.mood,
                      event=event, payload=payload, force=force)
    if not gate.allowed and gate.reason != 'no_morning_anchor':
        return Evaluation(gate.reason)
    # 专属节点的事实资格在双边核销后再判断。强托付由独立通道处理，
    # 外部纸条的 kind / scene 永远不构成睡眠豁免或作息节点。
    scene_params = replace(params, conversation_cooldown_minutes=0) if force else params
    origin = None
    if event == ENTER_SLEEP:
        closing = d.goodnight(state, scene_params, moment, event=payload)
        if not closing.speak:
            return Evaluation(closing.reason)
        candidate = closing.candidate
    else:
        had_loop = bool(state.open_loops)
        loops = due_loops(state, rows, now, params)
        signals = inbox.pending(state, now)
        if event or force:
            reminders = ()
        silence_rows = () if had_loop or signals or reminders or event == WAKE else rows
        candidates = d.build_candidates(loops, signals, silence_rows, now, params,
                                        reminders=reminders)
        screened = d.screen_bilateral(state, rows, candidates)
        reason = d.REASON_NO_CANDIDATE
        candidate = None
        for item, blocked in screened:
            if blocked:
                reason = blocked
                continue
            if any(n.key == item.key and n.summary == item.anchor[:160] for n in state.notes):
                reason = d.REASON_REPEAT
                continue
            if item.scene == d.SCENE_REMINDER:
                # 同时识别情绪侧的数值/文字冷态，不享受新引信叠合或作息豁免。
                blocked = d.absolute_gate(state, params, moment, scene=item.scene)
                if blocked:
                    reason = blocked
                    continue
                origin = next(r for r in reminders if d.reminder_key(r) == item.key)
            candidate = item
            if item.scene == d.SCENE_ECHO:
                origin = next(loop for loop in loops if loop.key == item.key)
            elif item.scene == d.SCENE_SIGNAL:
                origin = next(s for s in signals if s.cooldown_label == item.key)
            break
        if event == WAKE:
            # 不让已核销、聊过或刚否决的挂念替早安提供理由。
            gate = check_gate(replace(state, open_loops=[]), rows, now, params,
                              sleep=moment.sleep, mood=moment.mood, event=event, payload=payload,
                              force=force, has_anchor=candidate is not None)
            if not gate.allowed:
                return Evaluation(gate.reason)
            anchor = candidate.anchor if candidate else next(
                (r.text for r in reversed(rows) if r.role == 'user' and r.text.strip()), '')
            morning = d.goodmorning(state, scene_params, moment, event=payload, anchors=(anchor,))
            if not morning.speak:
                return Evaluation(morning.reason)
            candidate = replace(morning.candidate, key=candidate.key) if candidate else morning.candidate
        if candidate is None:
            return Evaluation(reason)
    if event in (WAKE, ENTER_SLEEP) and any(
            n.key == candidate.key and n.expires_at > now and n.summary == candidate.anchor[:160]
            for n in state.notes):
        return Evaluation(d.REASON_REPEAT)
    prompt = d.build_judge_prompt(candidate, rows, params)
    mood = moment.mood or {}
    prompt += f'\n当前情绪与关系姿态：{mood.get("mood", "未知")}、{mood.get("clinginess", "未知")}'
    return Evaluation('pending', prompt=prompt, candidate=candidate, origin=origin, event=event,
                      force=force, latest_user_msg_id=max((r.msg_id for r in rows if r.role == 'user'), default=0))


def finish(state: SparkState, inbox: SignalInbox, moment: Moment, pending: Evaluation,
           result: object, params: Params = DEFAULTS, *, payload: dict | None = None,
           reminders: tuple[ReminderCandidate, ...] = ()) -> Evaluation:
    """复核最新现场；异步期间若候选或双边上下文已变，不把旧评估套在新念头上。"""
    if not pending.prompt:
        return Evaluation('not_pending')
    current = prepare(state, inbox, moment, params, event=pending.event, payload=payload,
                      force=pending.force, reminders=reminders)
    if not current.prompt:
        return current
    if current != pending:
        return Evaluation('stale')
    candidate = current.candidate
    verdict = d.parse_judge_result(result)
    state.roll_notes(moment.now, max_rolls=params.note_max_attempts)
    if not verdict or not verdict.passed:
        d._remember(state, candidate, moment.now, params)
        return Evaluation(d.REASON_VETOED)
    brief = d.build_brief(candidate, verdict, moment, params)
    return replace(current, reason='ready', prompt='', brief=brief)


def settle(state: SparkState, inbox: SignalInbox, ready: Evaluation, receipt: object,
           now: float, params: Params = DEFAULTS, *, latest_user_msg_id: int = 0) -> bool:
    """仅宿主成功终态建锁，并只核销实际采用的那一项。"""
    if not ready.brief or not confirm_delivery(
            state, receipt, now, latest_user_msg_id=max(ready.latest_user_msg_id, latest_user_msg_id)):
        return False
    origin = ready.origin
    if isinstance(origin, SparkSignal):
        if not inbox.consume(origin, state, params, now):
            # 宿主生成期间引信可能刚好过期，实际送达仍应起算同类冷却。
            state.cooldowns[origin.cooldown_label] = now + params.signal_cooldown_hours * 3600
    elif isinstance(origin, OpenLoop) and origin in state.open_loops:
        state.open_loops.remove(origin)
    state.notes = [n for n in state.notes if n.key != ready.candidate.key]
    return True
