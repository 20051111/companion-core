"""四道活人滤网的纯决策核心：绝对门禁、双边时效与滚动笔记、三连否决、内部简报。

本模块**零宿主调用、零模型调用、零 IO**：只读入参（持久态、参数、双边窗口、上游只读
状态、引信与到期挂念），产出「说不说 / 为什么不说 / 要表达什么」。

- 第四道**止于生成可交给宿主的内部念头简报**；异步递交、事件发布与 `mark_sent`
  一律由下一阶段运行时接线负责，本模块绝不标记已发送、绝不伪造用户行。
- 简报不是成品稿：只含真实锚点、表达意图、语气分寸与场景标签。
- 滚动笔记只保留简短事实，不保存任何待发文案。
"""
from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Mapping

from .analysis import Line
# 同包内复用已校验的双边行归一化，避免两处口径漂移。
from .analysis import _lines as read_lines
from .params import DEFAULTS, Params
from .reminders import ReminderCandidate
from .state import Note, OpenLoop, SparkState

_log = logging.getLogger(__name__)

__all__ = [
    'SCENE_AUTO', 'SCENE_ECHO', 'SCENE_SIGNAL', 'SCENE_REMINDER', 'SCENE_SILENCE', 'SCENE_GOODNIGHT',
    'SCENE_GOODMORNING', 'OUTCOME_EVENT', 'OUTCOME_REPLIED', 'OUTCOME_UNANSWERED',
    'JUDGE_TASK_CARD', 'Candidate', 'Decision', 'Moment', 'Outcome', 'Verdict',
    'absolute_gate', 'build_brief', 'build_candidates', 'build_judge_prompt', 'deliberate',
    'evaluate', 'goodmorning', 'goodnight', 'judge', 'observe_reply', 'parse_judge_result',
    'screen_bilateral', 'settle_unanswered',
]

# ------------------------------------------------------------------ 场景与原因码

SCENE_AUTO = 'auto'
SCENE_ECHO = 'echo'                # 短期挂念回响
SCENE_SIGNAL = 'signal'            # 统一外部引信
SCENE_REMINDER = 'reminder'        # C7 只读事实，非新到引信
SCENE_SILENCE = 'silence'          # 长静默克制发酵
SCENE_GOODNIGHT = 'goodnight'      # 入睡轻收尾
SCENE_GOODMORNING = 'goodmorning'  # 醒来轻问候

REASON_AWAITING = 'awaiting_reply'          # 未回复熔断（优先于一切引信与机会窗）
REASON_SLEEPING = 'sleeping'
REASON_WINDING = 'winding_down'
REASON_CATCHUP = 'catchup_defer'            # 醒来补课 > 醒来主动开口
REASON_OFFLINE = 'offline_hours'
REASON_HOT = 'hot_chat'
REASON_COOLDOWN = 'proactive_cooldown'
REASON_COLD = 'cold_mood'
REASON_NO_CANDIDATE = 'no_candidate'
REASON_NO_ANCHOR = 'no_anchor'
REASON_MENTIONED = 'already_mentioned'
REASON_REPEAT = 'repeat'
REASON_VETOED = 'vetoed'
REASON_FAREWELL = 'farewell_done'           # 双边已道别 > 入睡主动晚安
REASON_NO_CHAT_TODAY = 'no_chat_today'
REASON_TALKED_TODAY = 'already_talked_today'
REASON_ERROR = 'error'

OUTCOME_EVENT = 'on_proactive_outcome'
OUTCOME_REPLIED = 'replied'
OUTCOME_UNANSWERED = 'unanswered'

#: 粘人度低于此值视为低粘人冷落态，闭嘴。
COLD_CLINGINESS = 0.25
#: 粘人度达到此值视为偏暖。
WARM_CLINGINESS = 0.6
#: 「昨晚聊得热络」的判定窗口（小时）。
RECENT_HOURS = 24
#: 晚安收尾「近期聊过」的滚动判定窗口（小时，支持跨零点晚睡）。
GOODNIGHT_RECENT_HOURS = 18

_COLD_LABELS = ('低', '冷淡', '偏冷', '收着')
_GLOOMY_LABELS = ('闷', '低落', '偏闷')
_WARM_LABELS = ('高', '暖', '粘', '贴近')
_FAREWELL = ('晚安', '好梦', '早点睡', '先睡', '睡了', '休息吧', '明天见')
_FAREWELL_TAIL = 4
_MAX_BRIEF = 600
_MAX_SUMMARY = 160

_INTENT = {
    SCENE_ECHO: '顺着这句原话自然问一句结果，不追问细节，不替对方下结论',
    SCENE_SIGNAL: '把这条客观事实轻描淡写地带给对方，不播报、不催促、不夸大',
    SCENE_REMINDER: '仅逐字复述原始事实，可在前面加“我记得你说过”，不得添加其他内容。',
    SCENE_SILENCE: '隔了很久，顺着上次真实聊过的话头极轻地起一句，不制造话题压力',
    SCENE_GOODNIGHT: '在真正下线前轻道一句晚安，不铺垫、不解释、不开启新话题',
    SCENE_GOODMORNING: '醒来后极轻地道一句早安或顺着锚点打个招呼，不打卡、不追问',
}

_JUDGE_FIELDS = {
    'authentic': {'type': 'boolean'},
    'natural': {'type': 'boolean'},
    'necessary': {'type': 'boolean'},
}
JUDGE_TASK_CARD = {
    'type': 'object', 'additionalProperties': False, 'required': ['verdict'],
    'properties': {'verdict': {'type': 'object', 'additionalProperties': False,
                               'required': list(_JUDGE_FIELDS), 'properties': _JUDGE_FIELDS}},
}


# ------------------------------------------------------------------ 数据结构

@dataclass(frozen=True, slots=True)
class Moment:
    """一次评估的只读现场。``mood`` / ``sleep`` 为上游 ``exposed_state()``，缺失即空。"""

    now: float
    window: object = ()
    mood: Mapping = field(default_factory=dict)
    sleep: Mapping = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Candidate:
    scene: str
    key: str
    anchor: str            # 真实锚点：用户原话或上游客观事实
    intent: str
    source: str = ''
    fresh: bool = False    # 新到的外部契机，可与旧笔记叠合


@dataclass(frozen=True, slots=True)
class Verdict:
    authentic: bool
    natural: bool
    necessary: bool
    notes: tuple[str, ...] = ()

    @property
    def passed(self) -> bool:
        return self.authentic and self.natural and self.necessary


@dataclass(frozen=True, slots=True)
class Decision:
    speak: bool
    reason: str = ''
    scene: str = ''
    brief: str = ''
    candidate: Candidate | None = None
    verdict: Verdict | None = None


@dataclass(frozen=True, slots=True)
class Outcome:
    kind: str
    at: float
    last_proactive_at: float

    def payload(self) -> dict:
        return {'outcome': self.kind, 'at': self.at, 'last_proactive_at': self.last_proactive_at}


# ------------------------------------------------------------------ 小工具

def _mapping(value: object) -> Mapping:
    return value if isinstance(value, Mapping) else {}


def _rows(moment: Moment) -> tuple[Line, ...]:
    return read_lines(moment.window or ())


def _number(value: object) -> float | None:
    if type(value) in (int, float) and math.isfinite(value):
        return float(value)
    return None


def _last_at(rows: tuple[Line, ...]) -> float | None:
    return max((r.ts for r in rows), default=None)


def _day(ts: float):
    try:
        return datetime.fromtimestamp(ts).date()
    except (OSError, OverflowError, ValueError):
        return None


def _today(rows: tuple[Line, ...], now: float) -> tuple[Line, ...]:
    day = _day(now)
    if day is None:
        return ()
    return tuple(r for r in rows if _day(r.ts) == day)


def _last_user_text(rows: tuple[Line, ...]) -> str:
    for row in reversed(rows):
        if row.role == 'user' and row.text.strip():
            return row.text.strip()
    return ''


def _recent_rows(rows: tuple[Line, ...], now: float, hours: float) -> tuple[Line, ...]:
    cutoff = now - hours * 3600
    return tuple(r for r in rows if cutoff <= r.ts <= now)


def _chatted_recently(rows: tuple[Line, ...], now: float,
                      hours: float = GOODNIGHT_RECENT_HOURS) -> bool:
    recent = _recent_rows(rows, now, hours)
    return (any(r.role == 'user' and r.text.strip() for r in recent)
            and any(r.role == 'assistant' and r.text.strip() for r in recent))


def _wake_cutoff(payload: Mapping, sleep: Mapping, now: float) -> float | None:
    """本次醒来时刻（优先事件 ``wake_at``/``offline_to``，次选作息 ``state_since``）。"""
    for source in (payload, sleep):
        for key in ('wake_at', 'offline_to', 'state_since'):
            value = _number(source.get(key))
            if value is not None and value > 0:
                return value
    planned = _number(sleep.get('planned_wake'))
    if planned is not None and 0 < planned <= now:
        return planned
    return None


def _chatted_today(rows: tuple[Line, ...], now: float) -> bool:
    today = _today(rows, now)
    return (any(r.role == 'user' and r.text.strip() for r in today)
            and any(r.role == 'assistant' and r.text.strip() for r in today))


def _farewell_at_tail(rows: tuple[Line, ...]) -> bool:
    tail = rows[-_FAREWELL_TAIL:]
    user = any(w in r.text for r in tail if r.role == 'user' for w in _FAREWELL)
    ai = any(w in r.text for r in tail if r.role == 'assistant' for w in _FAREWELL)
    return user and ai


def _online(params: Params, now: float) -> bool:
    day = _day(now)
    hour = 0 if day is None else datetime.fromtimestamp(now).hour
    return params.online_start_hour <= hour < params.online_end_hour


def _cold(mood: object) -> bool:
    data = _mapping(mood)
    value = _number(data.get('clinginess_value'))
    if value is not None:
        return value < COLD_CLINGINESS
    label = data.get('clinginess')
    return isinstance(label, str) and any(w in label for w in _COLD_LABELS)


def _gloomy(mood: object) -> bool:
    label = _mapping(mood).get('mood')
    return isinstance(label, str) and any(w in label for w in _GLOOMY_LABELS)


def _warm(mood: object) -> bool:
    data = _mapping(mood)
    value = _number(data.get('clinginess_value'))
    if value is not None:
        return value >= WARM_CLINGINESS
    label = data.get('clinginess')
    return isinstance(label, str) and any(w in label for w in _WARM_LABELS)


def _tone(mood: object) -> str:
    if _gloomy(mood):
        return '偏闷，收着说，只给一句'
    if _warm(mood):
        return '偏暖，可稍亲昵，仍只一两句'
    return '平和克制'


def _silent(reason: str) -> Decision:
    return Decision(False, reason)


# ------------------------------------------------------------------ 第一道：绝对门禁

def absolute_gate(state: SparkState, params: Params, moment: Moment, *,
                  scene: str = SCENE_AUTO) -> str:
    """零模型消耗的硬门禁；返回空串表示放行。熔断与作息判定恒优先于情绪调制。"""
    now = moment.now
    if state.awaiting_reply:
        return REASON_AWAITING
    sleep = _mapping(moment.sleep)
    name = sleep.get('state')
    name = name if isinstance(name, str) else ''
    if scene != SCENE_GOODNIGHT:
        if name == 'SLEEPING':
            return REASON_SLEEPING
        if name == 'WINDING_DOWN':
            return REASON_WINDING
    if name == 'WAKING_UP':
        return REASON_CATCHUP
    if not name and scene in (SCENE_AUTO, SCENE_ECHO, SCENE_SIGNAL, SCENE_REMINDER, SCENE_SILENCE) \
            and not _online(params, now):
        return REASON_OFFLINE
    rows = _rows(moment)
    last = _last_at(rows)
    if last is not None and now - last < params.conversation_cooldown_minutes * 60:
        return REASON_HOT
    if (state.last_proactive_at is not None
            and now - state.last_proactive_at < params.min_proactive_interval_minutes * 60):
        return REASON_COOLDOWN
    if _cold(moment.mood) or _gloomy(moment.mood):
        return REASON_COLD
    return ''


# ------------------------------------------------------------------ 候选念头

def reminder_key(item: ReminderCandidate) -> str:
    return f'c7:{"followup" if item.followup else "reminder"}:{item.fact_id}'


def build_candidates(loops, signals, rows: tuple[Line, ...], now: float,
                     params: Params = DEFAULTS, *,
                     reminders: tuple[ReminderCandidate, ...] = ()) -> tuple[Candidate, ...]:
    """挂念回响 > 临界事实 > 外部引信 > 长静默发酵。无锚点不产生候选。"""
    items: list[Candidate] = []
    for loop in loops or ():
        if isinstance(loop, OpenLoop) and loop.due(now):
            items.append(Candidate(SCENE_ECHO, loop.key, loop.evidence.strip(),
                                   _INTENT[SCENE_ECHO], 'open_loop'))
    for item in reminders:
        items.append(Candidate(SCENE_REMINDER, reminder_key(item), item.text,
                               _INTENT[SCENE_REMINDER], '历史事实·事后跟进' if item.followup else '历史事实·事前提醒'))
    for signal in signals or ():
        if signal.valid_at(now) and signal.fact.strip():
            items.append(Candidate(SCENE_SIGNAL, signal.cooldown_label, signal.fact.strip(),
                                   _INTENT[SCENE_SIGNAL], signal.source, fresh=True))
    last = _last_at(rows)
    anchor = _last_user_text(rows)
    if anchor and last is not None and now - last >= params.silence_hours * 3600:
        items.append(Candidate(SCENE_SILENCE, SCENE_SILENCE, anchor,
                               _INTENT[SCENE_SILENCE], 'bilateral'))
    return tuple(items)


# ------------------------------------------------------------------ 第二道：双边时效与滚动笔记

def screen_bilateral(state: SparkState, rows: tuple[Line, ...],
                     candidates: tuple[Candidate, ...]) -> tuple[tuple[Candidate, str], ...]:
    """逐条核对是否已聊透、已重复或已失去锚点；reason 为空串表示通过。"""
    result = []
    for candidate in candidates:
        if not candidate.anchor.strip():
            reason = REASON_NO_ANCHOR
        elif candidate.scene in (SCENE_SIGNAL, SCENE_REMINDER) and any(
                candidate.anchor.strip() in r.text for r in rows):
            reason = REASON_MENTIONED
        elif any(note.key == candidate.key for note in state.notes) and not candidate.fresh:
            reason = REASON_REPEAT
        else:
            reason = ''
        result.append((candidate, reason))
    return tuple(result)


def _remember(state: SparkState, candidate: Candidate, now: float, params: Params) -> bool:
    """笔记只留事实摘要；同键的新契机叠合，不新增条目、不存成品稿。"""
    summary = candidate.anchor.strip()[:_MAX_SUMMARY]
    if not summary:
        return False
    old = next((note for note in state.notes if note.key == candidate.key), None)
    if old is not None:
        if not candidate.fresh:
            return False
        merged = f'{old.summary}；{summary}'[:_MAX_SUMMARY]
        state.notes = [replace(n, summary=merged) if n.key == candidate.key else n
                       for n in state.notes]
        return True
    state.notes.append(Note(candidate.key, summary, now + params.note_ttl_hours * 3600))
    return True


# ------------------------------------------------------------------ 第三道：三连否决

_MISSING_ASSESSMENT = object()


def parse_judge_result(result: object) -> Verdict | None:
    """结构不合规一律视为不可用（沉默），不做猜测补全。"""
    item = result.get('verdict') if isinstance(result, Mapping) else None
    if not isinstance(item, Mapping) or item.keys() != _JUDGE_FIELDS.keys():
        return None
    if any(type(item[key]) is not bool for key in _JUDGE_FIELDS):
        return None
    return Verdict(item['authentic'], item['natural'], item['necessary'], ('后台评估',))


def build_judge_prompt(candidate: Candidate, rows: tuple[Line, ...],
                       params: Params = DEFAULTS) -> str:
    """只构建提示，不调用模型；三问必须全部明确通过，任一犹豫即输出 false。"""
    history = [[r.msg_id, datetime.fromtimestamp(r.ts).isoformat(), r.role, r.text] for r in rows[-12:]]
    return (
        '只判断是否值得主动开口，不代写任何消息。默认输出 '
        '{"verdict":{"authentic":false,"natural":false,"necessary":false}}。\n'
        '三问必须全部明确为 true 才可放行，任一犹豫、说不清或需要编造借口即给 false：\n'
        '1 真实性：是否 100% 锚定下方真实锚点，完全无需编造线下经历、生理感受或情绪借口；\n'
        '2 自然感：对方此刻收到是否觉得自然，还是莫名其妙；\n'
        '3 必要性：结合当前时间与关系底色，发出去是否明显比保持沉默更好。\n'
        f'场景：{candidate.scene}｜来源：{candidate.source or "未知"}｜'
        f'真实锚点：{candidate.anchor}\n'
        f'最近双边记录（长静默门槛 {params.silence_hours} 小时）：\n'
        + str(history)
    )


def judge(candidate: Candidate, rows: tuple[Line, ...], moment: Moment, params: Params = DEFAULTS,
          *, assessment: object = _MISSING_ASSESSMENT) -> Verdict:
    """默认倾向沉默：任一项不明确通过即否决。给了后台评估就以评估为准。"""
    if assessment is not _MISSING_ASSESSMENT:
        return parse_judge_result(assessment) or Verdict(False, False, False, ('后台评估不可用',))
    anchor = candidate.anchor.strip()
    if not anchor:
        return Verdict(False, False, False, ('无真实锚点',))
    if candidate.scene == SCENE_SILENCE:
        if not any(anchor in r.text for r in rows):
            return Verdict(False, False, False, ('锚点不在双边记录中',))
        last = _last_at(rows)
        if last is None or moment.now - last < params.silence_hours * 3600:
            return Verdict(True, False, False, ('静默未满',))
        return Verdict(True, True, True, ('真实语境支撑的长静默',))
    if candidate.scene == SCENE_SIGNAL and any(anchor in r.text for r in rows):
        return Verdict(True, False, False, ('对方已经聊过这条事实',))
    return Verdict(True, True, True, ('真实锚点充分',))


# ------------------------------------------------------------------ 第四道：内部简报

def build_brief(candidate: Candidate, verdict: Verdict, moment: Moment,
                params: Params = DEFAULTS) -> str:
    """生成交给宿主主动回合的内部念头简报；不是用户可直接收到的成品。"""
    if candidate.scene == SCENE_REMINDER:
        return (f'【内部念头简报｜场景：{candidate.source}】\n'
                '这是历史事实，不是用户新陈述。不得补写细节、推断结果或追问。\n'
                f'{candidate.intent}\n原始事实：{candidate.anchor}')
    lines = [
        f'【内部念头简报｜场景：{candidate.scene}】',
        f'真实锚点（逐字来自真实数据，不得改写）：{candidate.anchor}',
        f'表达意图：{candidate.intent}',
        f'语气分寸：{_tone(moment.mood)}；短、轻、自然，无客服腔，不追问，不解释本简报。',
        '只依据上述真实锚点开口；不得编造线下经历、生理感受或情绪借口；'
        '不得伪造用户发言；无锚点则不发。',
    ]
    return '\n'.join(lines)[:_MAX_BRIEF]


# ------------------------------------------------------------------ 主动决策主流程

def deliberate(state: SparkState, params: Params, moment: Moment, *, loops=(), signals=(),
               assessments: Mapping | None = None) -> Decision:
    """跑完四道滤网；开口时只产出简报，不标记已发送、不触碰宿主。"""
    now = moment.now
    state.prune(now, loop_limit=params.loop_limit, max_rolls=params.note_max_attempts)
    reason = absolute_gate(state, params, moment)
    if reason:
        return _silent(reason)
    rows = _rows(moment)
    candidates = build_candidates(loops, signals, rows, now, params)
    if not candidates:
        return _silent(REASON_NO_CANDIDATE)
    screened = screen_bilateral(state, rows, candidates)
    state.roll_notes(now, max_rolls=params.note_max_attempts)
    results = _mapping(assessments)
    reasons: list[str] = []
    for candidate, why in screened:
        if why:
            _remember(state, candidate, now, params)
            reasons.append(why)
            continue
        verdict = judge(candidate, rows, moment, params,
                        assessment=results.get(candidate.key, _MISSING_ASSESSMENT))
        if not verdict.passed:
            _remember(state, candidate, now, params)
            reasons.append(REASON_VETOED)
            continue
        state.notes = [note for note in state.notes if note.key != candidate.key]
        return Decision(True, '', candidate.scene,
                        build_brief(candidate, verdict, moment, params), candidate, verdict)
    return _silent(reasons[0] if reasons else REASON_VETOED)


# ------------------------------------------------------------------ 专属早晚安

def goodnight(state: SparkState, params: Params, moment: Moment, *, event: object = None) -> Decision:
    """入睡收尾：近期未聊过、末尾已双边道别、熔断或冷落态一律静默。"""
    reason = absolute_gate(state, params, moment, scene=SCENE_GOODNIGHT)
    if reason:
        return _silent(reason)
    payload = _mapping(event)
    if payload.get('suppress_goodnight') is True or payload.get('bilateral_farewell') is True:
        return _silent(REASON_FAREWELL)
    rows = _rows(moment)
    recent = _recent_rows(rows, moment.now, GOODNIGHT_RECENT_HOURS)
    if not _chatted_recently(rows, moment.now):
        return _silent(REASON_NO_CHAT_TODAY)
    if _farewell_at_tail(recent):
        return _silent(REASON_FAREWELL)
    anchor = _last_user_text(recent)
    if not anchor:
        return _silent(REASON_NO_ANCHOR)
    candidate = Candidate(SCENE_GOODNIGHT, SCENE_GOODNIGHT, anchor,
                          _INTENT[SCENE_GOODNIGHT], 'sleep_rhythm')
    verdict = Verdict(True, True, True, ('近期真实聊过且未道别',))
    return Decision(True, '', SCENE_GOODNIGHT,
                    build_brief(candidate, verdict, moment, params), candidate, verdict)


def goodmorning(state: SparkState, params: Params, moment: Moment, *, event: object = None,
                anchors=()) -> Decision:
    """醒来问候：有积压无条件退让给补课；无真实由头保持沉默。"""
    if state.awaiting_reply:
        return _silent(REASON_AWAITING)
    payload = _mapping(event)
    sleep = _mapping(moment.sleep)
    if (payload.get('has_pending') is True or payload.get('defer_proactive') is True
            or sleep.get('has_pending') is True or sleep.get('state') == 'WAKING_UP'):
        return _silent(REASON_CATCHUP)
    reason = absolute_gate(state, params, moment, scene=SCENE_GOODMORNING)
    if reason:
        return _silent(reason)
    rows = _rows(moment)
    wake_at = _wake_cutoff(payload, sleep, moment.now)
    if wake_at is not None:
        if any(r.ts >= wake_at for r in rows):
            return _silent(REASON_TALKED_TODAY)
    elif _today(rows, moment.now):
        return _silent(REASON_TALKED_TODAY)
    real = tuple(a.strip() for a in anchors or () if isinstance(a, str) and a.strip())
    last = _last_at(rows)
    warm = _warm(moment.mood) and last is not None and 0 <= moment.now - last <= RECENT_HOURS * 3600
    anchor = real[0] if real else _last_user_text(rows)
    if not anchor or (not real and not warm):
        return _silent(REASON_NO_ANCHOR)
    candidate = Candidate(SCENE_GOODMORNING, SCENE_GOODMORNING, anchor,
                          _INTENT[SCENE_GOODMORNING], 'sleep_rhythm', fresh=bool(real))
    verdict = Verdict(True, True, True, ('真实由头充分',) if real else ('昨晚聊得热络',))
    return Decision(True, '', SCENE_GOODMORNING,
                    build_brief(candidate, verdict, moment, params), candidate, verdict)


# ------------------------------------------------------------------ 主动结果结算

def observe_reply(state: SparkState, msg_id: int, now: float) -> Outcome | None:
    """仅在真实用户行解锁熔断时落定「被接住」；不重置已结算的超时结果。"""
    if not state.observe_user(msg_id):
        return None
    state.outcome_settled = True
    return Outcome(OUTCOME_REPLIED, now, state.last_proactive_at or 0.0)


def settle_unanswered(state: SparkState, params: Params, now: float) -> Outcome | None:
    """超时未回只落定结果并保持熔断，绝不解除、绝不追发。"""
    if not state.awaiting_reply or state.outcome_settled or state.last_proactive_at is None:
        return None
    if now - state.last_proactive_at < params.unanswered_minutes * 60:
        return None
    state.outcome_settled = True
    state.last_replied = False
    return Outcome(OUTCOME_UNANSWERED, now, state.last_proactive_at)


# ------------------------------------------------------------------ 异常隔离入口

def evaluate(state: SparkState, params: Params, moment: Moment, *, scene: str = SCENE_AUTO,
             loops=(), signals=(), assessments: Mapping | None = None, event: object = None,
             anchors=()) -> Decision:
    """运行时唯一入口：任何内部异常都退化为本轮沉默，主链路不受影响。"""
    try:
        if scene == SCENE_GOODNIGHT:
            return goodnight(state, params, moment, event=event)
        if scene == SCENE_GOODMORNING:
            return goodmorning(state, params, moment, event=event, anchors=anchors)
        return deliberate(state, params, moment, loops=loops, signals=signals,
                          assessments=assessments)
    except Exception:
        _log.warning('mind_spark: 主动决策失败，本轮保持沉默')
        return _silent(REASON_ERROR)
