"""``sleep_rhythm`` 的弹性作息底座（纯计算，零 IO、零网络、零模型）。

职责（DESIGN.md §2.1）：

- **工作日 / 周末双基准**：优先只读消费 ``life_calendar`` 暴露的 ``is_rest_day``（法定节假日按
  周末基准、周末调休补班切回工作日基准）；取不到就按周六日判定。
- **动态抖动采样**：每个周期采样一次入睡 / 起床偏移，消除“每天整点上下线”的机械感。
- **熬夜单次补偿**：只按昨晚**单次**晚睡偏差按比例顺延次日起床并设上限，不跨天滚雪球。
- **本周期计划不重抽**：已持久化的周期计划优先沿用（由 :func:`resolve_plan` 保证）。

所有时间计算都接受**可注入的 ``now``**（``datetime`` 或 epoch 秒），单测零时钟依赖；
随机源通过 ``rng``（``random.Random``）注入，单测完全可复现。

边界：不 import ``app`` 或其它 mod、不读任何文件、不发起网络或模型调用、不起后台执行体；
对外只产出纯数据 :class:`Plan`，是否切换四态由运行态层裁决。
"""
from __future__ import annotations

import random
from dataclasses import dataclass
from datetime import date as _date
from datetime import datetime, time as _time, timedelta
from math import isfinite

from .params import Params, parse_clock

#: 入睡时间早于该小时数时，视为“次日凌晨”（如周末 ``00:30`` 属于当晚的次日凌晨）。
_EVENING_ANCHOR_HOUR = 12

#: ``cycle_id`` 采用的日期格式。
_CYCLE_ID_FORMAT = "%Y-%m-%d"

#: ``life_calendar`` 暴露状态里代表「按休息日作息」的布尔键与日期属性键。
_CALENDAR_REST_KEY = "is_rest_day"
_CALENDAR_KIND_KEY = "day_kind"
_CALENDAR_DATE_KEY = "date"

#: ``day_kind`` → 是否按休息日作息（``workday`` / ``makeup_workday`` 走工作日基准）。
_REST_DAY_KINDS = frozenset({"weekend", "holiday"})


@dataclass(frozen=True, slots=True)
class Plan:
    """本周期已采样的作息计划（全部为 epoch 秒，便于直接持久化与比较）。"""

    cycle_id: str
    rest_day: bool
    planned_bedtime: float
    planned_wake: float
    wind_down_start: float
    hard_limit: float
    hard_limit_warning: float
    compensation_minutes: int = 0


def coerce_now(now: object = None) -> datetime:
    """把 ``None`` / epoch 秒 / ``datetime`` 收敛成 naive 本地 ``datetime``；非法输入回退当前时刻。"""
    if isinstance(now, datetime):
        return now.replace(tzinfo=None) if now.tzinfo is not None else now
    if type(now) in (int, float) and isfinite(now) and now >= 0:
        try:
            return datetime.fromtimestamp(float(now))
        except (OverflowError, OSError, ValueError):
            return datetime.now()
    return datetime.now()


def cycle_anchor_date(now: object = None) -> _date:
    """本周期归属的「当晚日期」：中午之前算作前一晚的周期（跨零点不换周期）。"""
    moment = coerce_now(now)
    if moment.hour < _EVENING_ANCHOR_HOUR:
        return moment.date() - timedelta(days=1)
    return moment.date()


def cycle_id(now: object = None) -> str:
    """周期标识（当晚日期的 ISO 字符串），用于判定「本周期是否已采样」。"""
    return cycle_anchor_date(now).strftime(_CYCLE_ID_FORMAT)


def _calendar_rest_day(calendar_state: object, anchor: _date) -> bool | None:
    """只读消费 ``life_calendar`` 暴露状态；无法判定返回 ``None``（交由周末兜底）。"""
    if not isinstance(calendar_state, dict):
        return None
    raw_date = calendar_state.get(_CALENDAR_DATE_KEY)
    if isinstance(raw_date, str) and raw_date.strip():
        # 日历状态自带日期：与本周期锚点不一致（例如模拟日期 / 陈旧快照）时不采信。
        try:
            if _date.fromisoformat(raw_date.strip()) != anchor:
                return None
        except ValueError:
            return None
    rest = calendar_state.get(_CALENDAR_REST_KEY)
    if type(rest) is bool:
        return rest
    kind = calendar_state.get(_CALENDAR_KIND_KEY)
    if isinstance(kind, str) and kind.strip().lower() in ("workday", "weekend", "holiday", "makeup_workday"):
        return kind.strip().lower() in _REST_DAY_KINDS
    return None


def is_rest_day(now: object = None, calendar_state: object = None) -> bool:
    """当日是否按休息日（周末）作息基准：日历标记优先，取不到按周六日兜底。"""
    anchor = cycle_anchor_date(now)
    decided = _calendar_rest_day(calendar_state, anchor)
    if decided is not None:
        return decided
    return anchor.weekday() >= 5


def late_compensation_minutes(late_minutes: object, params: Params) -> int:
    """昨晚晚睡偏移 → 次日起床顺延分钟数（按比例、设上限、只算单次，绝不为负）。"""
    if type(late_minutes) is not int or late_minutes <= 0:
        return 0
    ratio = getattr(params, "late_compensation_ratio", 0.0)
    cap = getattr(params, "late_compensation_cap_minutes", 0)
    if type(ratio) not in (int, float) or not isfinite(ratio) or ratio <= 0:
        return 0
    if type(cap) is not int or cap <= 0:
        return 0
    minutes = int(round(late_minutes * float(ratio)))
    return max(0, min(cap, minutes))


def _jitter(amplitude: object, rng: object) -> int:
    """在 ``[-amplitude, +amplitude]`` 内取整分钟偏移；幅度非法或为 0 时不抖。"""
    if type(amplitude) is not int or amplitude <= 0:
        return 0
    source = rng if hasattr(rng, "randint") else random
    try:
        offset = int(source.randint(-amplitude, amplitude))
    except Exception:
        return 0
    return max(-amplitude, min(amplitude, offset))


def _bedtime_datetime(anchor: _date, clock_text: object, default: str) -> datetime:
    """当晚入睡时刻：早于中午的钟点视为次日凌晨。"""
    hour, minute = parse_clock(clock_text) or parse_clock(default) or (23, 0)
    moment = datetime.combine(anchor, _time(hour, minute))
    if hour < _EVENING_ANCHOR_HOUR:
        moment += timedelta(days=1)
    return moment


def _wake_datetime(anchor: _date, clock_text: object, default: str, bedtime: datetime) -> datetime:
    """次日起床时刻：恒晚于当晚入睡时刻（参数写反时顺延到再下一天，绝不产生倒挂计划）。"""
    hour, minute = parse_clock(clock_text) or parse_clock(default) or (7, 0)
    moment = datetime.combine(anchor + timedelta(days=1), _time(hour, minute))
    while moment <= bedtime:
        moment += timedelta(days=1)
    return moment


def _epoch(moment: datetime) -> float:
    return moment.timestamp()


def sample_plan(now: object = None, params: Params = Params(), *, rest_day: object = None,
                late_minutes: object = 0, rng: object = None,
                calendar_state: object = None) -> Plan:
    """为本周期采样一份全新计划（**每次调用都会重抽**；沿用已采样计划请用 :func:`resolve_plan`）。"""
    anchor = cycle_anchor_date(now)
    decided_rest = rest_day if type(rest_day) is bool else is_rest_day(now, calendar_state)

    bedtime_text = params.weekend_bedtime if decided_rest else params.workday_bedtime
    wake_text = params.weekend_wake_time if decided_rest else params.workday_wake_time

    bedtime = _bedtime_datetime(anchor, bedtime_text, "23:30")
    bedtime += timedelta(minutes=_jitter(params.bedtime_jitter_minutes, rng))
    wake = _wake_datetime(anchor, wake_text, "07:00", bedtime)
    compensation = late_compensation_minutes(late_minutes, params)
    wake += timedelta(minutes=compensation + _jitter(params.wake_jitter_minutes, rng))

    return _build_plan(cycle_id=anchor.strftime(_CYCLE_ID_FORMAT), rest_day=decided_rest,
                       bedtime=bedtime, wake=wake, params=params, compensation=compensation)


def _build_plan(*, cycle_id: str, rest_day: bool, bedtime: datetime, wake: datetime,
                params: Params, compensation: int) -> Plan:
    hard_limit = bedtime + timedelta(minutes=max(0, int(params.hard_limit_grace_minutes)))
    warning = hard_limit - timedelta(minutes=max(0, int(params.hard_limit_warning_minutes)))
    wind_down = bedtime - timedelta(minutes=max(0, int(params.wind_down_lead_minutes)))
    if wake <= hard_limit:
        # 参数极端（硬上限顺延过长）时，起床至少晚于硬上限，避免出现无法醒来的死锁计划。
        wake = hard_limit + timedelta(minutes=1)
    return Plan(
        cycle_id=cycle_id,
        rest_day=rest_day,
        planned_bedtime=_epoch(bedtime),
        planned_wake=_epoch(wake),
        wind_down_start=_epoch(wind_down),
        hard_limit=_epoch(hard_limit),
        hard_limit_warning=_epoch(warning),
        compensation_minutes=compensation,
    )


def plan_from_state(state: object, params: Params, *, rest_day: object = None) -> Plan | None:
    """从已持久化状态重建本周期计划；未采样 / 时间戳非法返回 ``None``（交给调用方重抽）。"""
    if state is None or not getattr(state, "has_plan", False):
        return None
    try:
        bedtime = datetime.fromtimestamp(float(state.planned_bedtime))
        wake = datetime.fromtimestamp(float(state.planned_wake))
    except (AttributeError, TypeError, ValueError, OverflowError, OSError):
        return None
    if wake <= bedtime:
        return None
    # 重启沿用：**优先用已持久化的基准类型**（保证重建出的计划与采样时逐字段一致）；
    # 只有状态里没有该字段（旧快照 / 非 ``State`` 对象）才回退调用方传入的当日判定。
    persisted = getattr(state, "rest_day", None)
    if type(persisted) is bool:
        decided_rest = persisted
    elif type(rest_day) is bool:
        decided_rest = rest_day
    else:
        decided_rest = False
    compensation = getattr(state, "compensation_minutes", 0)
    if type(compensation) is not int or compensation < 0:
        compensation = 0
    return _build_plan(cycle_id=str(state.cycle_id), rest_day=decided_rest, bedtime=bedtime,
                       wake=wake, params=params, compensation=compensation)


def resolve_plan(now: object = None, params: Params = Params(), state: object = None, *,
                 rng: object = None, calendar_state: object = None,
                 rest_day: object = None) -> tuple[Plan, bool]:
    """本周期计划：**已采样则沿用（不重抽），否则采样**。

    返回 ``(plan, resampled)``；``resampled=True`` 表示调用方需要把新计划落盘。
    """
    current = cycle_id(now)
    decided_rest = rest_day if type(rest_day) is bool else is_rest_day(now, calendar_state)
    if state is not None and getattr(state, "cycle_id", "") == current:
        reused = plan_from_state(state, params, rest_day=decided_rest)
        if reused is not None:
            return reused, False
    raw_late = getattr(state, "last_night_late_minutes", 0) if state is not None else 0
    already_comp = getattr(state, "compensation_minutes", 0) if state is not None else 0
    # 昨晚入睡时已即时将熬夜补偿顺延到今早 planned_wake（compensation_minutes > 0），
    # 跨入新周期采样时不再重复叠加到次日早晨。
    late_minutes = 0 if (type(already_comp) is int and already_comp > 0) else raw_late
    plan = sample_plan(now, params, rest_day=decided_rest, late_minutes=late_minutes, rng=rng)
    return plan, True


def describe_plan(plan: Plan) -> str:
    """给 ``/sleep status`` 用的单行客观描述（只陈述时间，不含任何拟人借口）。"""
    def _clock(stamp: float) -> str:
        try:
            return datetime.fromtimestamp(float(stamp)).strftime("%m-%d %H:%M")
        except (TypeError, ValueError, OverflowError, OSError):
            return "未知"

    return (
        f"周期 {plan.cycle_id}｜{'休息日' if plan.rest_day else '工作日'}基准"
        f"｜计划入睡 {_clock(plan.planned_bedtime)}"
        f"｜最晚离线 {_clock(plan.hard_limit)}（预告 {_clock(plan.hard_limit_warning)}）"
        f"｜计划起床 {_clock(plan.planned_wake)}"
        f"｜熬夜补偿 {plan.compensation_minutes} 分钟"
    )


def late_offset_minutes(actual_bedtime: object, planned_bedtime: object) -> int:
    """实际入睡时刻相对计划入睡时刻的晚睡偏移（分钟，≥ 0；早睡不记负偏移）。"""
    try:
        actual = float(actual_bedtime)
        planned = float(planned_bedtime)
    except (TypeError, ValueError):
        return 0
    if not (isfinite(actual) and isfinite(planned)) or planned <= 0:
        return 0
    return max(0, int((actual - planned) // 60))


__all__ = (
    "Plan",
    "coerce_now",
    "cycle_anchor_date",
    "cycle_id",
    "describe_plan",
    "is_rest_day",
    "late_compensation_minutes",
    "late_offset_minutes",
    "plan_from_state",
    "resolve_plan",
    "sample_plan",
)
