"""``sleep_rhythm`` 作息四态机（纯函数层：零 IO、零网络、零模型、零线程）。

本模块是 DESIGN.md §2.2「四态流转」与 LINKAGE.md「事件广播 / 冲突裁决」的**唯一判定实现**：
给定「当前持久化状态 + 参数 + 可注入的 ``now`` + 少量客观输入」，产出**下一步状态、待广播事件、
是否请求宿主补课、闸门客观状态与动态区提示文本**。是否落盘、何时读宿主窗口、何时真正调用
``request_catchup``，全部由外层适配器决定；本模块只做纯计算。

四态与流转：

- ``AWAKE``：正常在线；手动唤醒宽限内暂不自动入睡，不改变自然作息计划。
  宽限外到达 ``plan.wind_down_start`` 后进入睡前窗口——
  若此刻**早已满足冷却**（空窗）则直接静默切入 ``SLEEPING``（不硬撑等待）。
- ``WINDING_DOWN``：睡前过渡。产出极简**客观**提示（只有时间与离线时段）；
  热聊粘滞冷却（停顿够久才离线）、显式道别软加速（仅留极短缓冲）、
  两段式最晚硬上限（临近预告信号 → 到点果断锁入 ``SLEEPING``）。
- ``SLEEPING``：**严格不破窗**——普通聊天内容无论多少条都不会提前唤醒，
  只有「到点（``plan.planned_wake``）」或外层显式 ``/sleep`` 覆盖才能离开。
- ``WAKING_UP``：到点自动上线。有实质积压且开启补课时停留在本态并请求宿主
  ``request_catchup``（通读补课），由外层在补课后调用 :func:`finish_catchup` 转 ``AWAKE``；
  无积压直接转 ``AWAKE``。

冲突裁决（LINKAGE.md §四，固定不变）：

1. **作息硬上限 > 情绪粘滞**：粘人度只调制冷却容忍时长，**永不突破最晚硬上限**——
   代码里硬上限判定永远先于冷却判定。
2. **醒来补课 > 醒来主动开口**：有积压时只请求补课、只广播 ``on_woke_up(has_pending=True)``，
   本模块**绝不**请求主动回合、绝不自行发言；是否开口全权由下游总闸门裁决。
3. **双边已道别 > 入睡主动晚安**：``on_entering_sleep`` 载荷恒带 ``bilateral_farewell`` 与
   ``suppress_goodnight``，双边已道别时下游必须静默跳过晚安。

硬口径：

- **零虚构编造**：产出的提示文本只陈述客观时间与离线区间，**严禁**生理感受、线下经历、
  情绪借口、第二人称心理描写与舞台动作；文本中显式写入该护栏。
- **闸门只产出客观状态**：:func:`gate_state` 只返回 ``"sleeping"`` 或 ``None``，
  **拦截决策归宿主**（宿主 fail-open）。
- **事件静默降级**：事件以纯数据元组返回，由外层投递；无订阅者即自然丢弃，
  本模块**绝不**绕过总闸门发言。
- **模块级零 IO**：不读文件、不写文件、不打日志、不读系统时间（``now`` 一律由入参提供，
  缺省才回退当前时刻）、不发起网络或模型调用、不起任何后台执行体。
- **不 import 宿主、不 import 兄弟 mod**：同包 ``params`` / ``schedule`` / ``state``
  一律经 :func:`_sibling` 延迟取用。
- **绝不抛异常**：任何内部失败 → 返回「保持原状态、不发事件、不请求补课」的安全决策。
"""
from __future__ import annotations

import importlib
from dataclasses import dataclass, replace
from math import isfinite

__all__ = (
    "AWAKE",
    "WINDING_DOWN",
    "SLEEPING",
    "WAKING_UP",
    "STATES",
    "EVENT_ENTERING_WINDING_DOWN",
    "EVENT_ENTERING_SLEEP",
    "EVENT_WOKE_UP",
    "GATE_SLEEPING",
    "REASON_IDLE",
    "REASON_FAREWELL",
    "REASON_HARD_LIMIT",
    "REASON_MANUAL",
    "REASON_WAKE",
    "Decision",
    "advance",
    "bridge_block",
    "coerce_pending_count",
    "dynamic_block",
    "effective_cooldown_minutes",
    "exposed",
    "finish_catchup",
    "gate_state",
    "manual_sleep",
    "manual_wake",
    "manual_wake_catchup",
    "manual_wind",
    "status_text",
)

#: 作息四态（取值与 ``state.STATES`` 一致；本模块不 import 同包模块即可自洽）。
AWAKE = "AWAKE"
WINDING_DOWN = "WINDING_DOWN"
SLEEPING = "SLEEPING"
WAKING_UP = "WAKING_UP"
STATES: tuple[str, ...] = (AWAKE, WINDING_DOWN, SLEEPING, WAKING_UP)

#: 广播事件名（LINKAGE.md §2.2）。
EVENT_ENTERING_WINDING_DOWN = "on_entering_winding_down"
EVENT_ENTERING_SLEEP = "on_entering_sleep"
EVENT_WOKE_UP = "on_woke_up"

#: 闸门唯一会触发宿主拦截的客观状态值（宿主常量 ``GATE_SLEEPING`` 同值）。
GATE_SLEEPING = "sleeping"

#: 进入 ``SLEEPING`` 的客观原因（纯标签，供下游与 ``/sleep status`` 判读）。
REASON_IDLE = "idle"                # 热聊停顿已满足冷却
REASON_FAREWELL = "farewell"        # 双边已道别，软加速缓冲已过
REASON_HARD_LIMIT = "hard_limit"    # 到达最晚硬上限，果断离线
REASON_MANUAL = "manual"            # 管理员 /sleep 覆盖
REASON_WAKE = "wake"                # 到点上线 / 跨入新周期

#: ``WAKING_UP`` 停留超过该秒数仍未收到「补课完成」回报 → 自动回落 ``AWAKE``（防卡死）。
CATCHUP_STALE_SECONDS = 300.0

#: 动态块长度上限（宿主侧硬上限 2000 字符，本层主动留足余量）。
_MAX_BLOCK_CHARS = 900

#: 跨夜首句衔接要求的最小间隔（秒）：不足 4 小时的间隔不构成「跨过夜间离线时段」。
_BRIDGE_MIN_GAP_SECONDS = 4 * 3600.0

#: 参与「是否需要落盘」比较的状态字段。
_STATE_FIELDS = (
    "state",
    "state_since",
    "cycle_id",
    "planned_bedtime",
    "planned_wake",
    "last_night_late_minutes",
    "compensation_minutes",
    "pending_count",
    "manual_wake_until",
)

_FALLBACK_PACKAGE = "mods.sleep_rhythm"
_SIBLINGS: dict[str, object] = {}


@dataclass(frozen=True, slots=True)
class Decision:
    """一次推进的结果（纯数据；外层据此落盘 / 广播 / 请求补课 / 产出闸门与动态块）。"""

    #: 推进后的持久化状态对象（失败时为入参原状态，绝不伪造）。
    state: object
    #: 本周期计划（``schedule.Plan``）；解析失败时为 ``None``。
    plan: object | None = None
    #: 状态名是否发生变化（未变化时外层通常无需广播）。
    changed: bool = False
    #: 是否需要落盘（状态 / 计划 / 水位任一变化）。
    dirty: bool = False
    #: 待广播事件：``((事件名, 载荷 dict), ...)``；载荷只含标量，绝不含对话原文。
    events: tuple = ()
    #: 是否请求宿主 ``request_catchup``（仅「有实质积压 + 开启补课」时为真）。
    request_catchup: bool = False
    #: 闸门客观状态：``"sleeping"`` 或 ``None``（拦截决策归宿主）。
    gate: str | None = None
    #: 动态区提示文本（只陈述客观时间；无提示时为空串）。
    prompt_block: str = ""
    #: 本次进入 ``SLEEPING`` 记录的晚睡偏移（分钟，未入睡为 0）。
    late_minutes: int = 0
    #: 本周期计划是否重新采样（重启不重抽；仅跨周期或计划缺失时为真）。
    resampled: bool = False


# --------------------------------------------------------------------------- 内部工具


def _sibling(name: str) -> object:
    """延迟取用同包模块（模块级零 import；失败抛异常，由调用方隔离）。"""
    module = _SIBLINGS.get(name)
    if module is not None:
        return module
    package = __name__.rsplit(".", 1)[0] if "." in __name__ else _FALLBACK_PACKAGE
    try:
        module = importlib.import_module(f"{package}.{name}")
    except Exception:
        module = importlib.import_module(f"{_FALLBACK_PACKAGE}.{name}")
    _SIBLINGS[name] = module
    return module


def _epoch(now: object) -> float:
    """把 ``None`` / epoch 秒 / ``datetime`` 收敛成 epoch 秒；非法回退当前时刻。"""
    schedule = _sibling("schedule")
    try:
        stamp = float(schedule.coerce_now(now).timestamp())
    except Exception:
        stamp = 0.0
    return stamp if isfinite(stamp) and stamp >= 0 else 0.0


def _clock(stamp: object) -> str:
    """epoch 秒 → ``HH:MM``（非法返回 ``"未知"``）。"""
    try:
        from datetime import datetime

        return datetime.fromtimestamp(float(stamp)).strftime("%H:%M")
    except Exception:
        return "未知"


def _int_param(params: object, name: str, default: int = 0) -> int:
    value = getattr(params, name, default)
    return value if type(value) is int and value >= 0 else default


def _float_or_none(value: object) -> float | None:
    if type(value) not in (int, float) or not isfinite(value):
        return None
    return float(value)


def _replace_state(base: object, **changes: object) -> object:
    """``dataclasses.replace`` 的安全封装：失败一律原样返回（绝不伪造状态）。

    第一个形参**必须**避开 ``State`` 的字段名（尤其不能叫 ``state``）：调用方一律以
    ``state=...`` 关键字传入新状态名，若形参同名会在**调用绑定阶段**直接抛
    ``TypeError: got multiple values for argument 'state'``——该异常发生在函数体之外，
    本函数的 ``try`` 兜不住，会一路冒到 :func:`advance` / ``manual_*`` 的兜底分支，
    把「状态不流转、计划不落盘」伪装成安全决策。
    """
    if base is None:
        return base
    try:
        return replace(base, **changes)
    except Exception:
        return base


def _fields(state: object) -> tuple:
    return tuple(getattr(state, name, None) for name in _STATE_FIELDS)


def _state_name(state: object) -> str:
    name = getattr(state, "state", AWAKE)
    return name if name in STATES else AWAKE


def _state_since(state: object) -> float:
    value = _float_or_none(getattr(state, "state_since", 0.0))
    return value if value is not None and value > 0 else 0.0


def _manual_wake_until(state: object) -> float:
    return _float_or_none(getattr(state, "manual_wake_until", 0.0)) or 0.0


def _manual_wake_deadline(params: object, stamp: float) -> float:
    """仅手动唤醒命令签发宽限；重启、消息和补课回执不续期。"""
    return stamp + _int_param(params, "manual_wake_grace_minutes", 30) * 60.0


def _safe(state: object, plan: object | None = None) -> Decision:
    """失败隔离用的安全决策：保持原状态、不发事件、不请求补课、不产出提示。"""
    return Decision(state=state, plan=plan, gate=gate_state(_state_name(state)))


# --------------------------------------------------------------------------- 公开纯函数


def coerce_pending_count(value: object, fallback: object = 0) -> int:
    """把宿主 ``pending_inbox`` 水位读数收敛成「未回复积压条数」（≥ 0）。

    宿主水位本身是**首条未回复用户行的 id**（不是条数），因此外层应尽量自行换算条数后传入；
    本函数只做类型与范围收敛：``bool`` 显式排除，负数与非法值回退 ``fallback``。
    """
    if type(value) is int and value >= 0:
        return value
    if isinstance(value, (tuple, list)):
        return len(value)
    if isinstance(value, dict):
        for key in ("count", "pending", "pending_count"):
            inner = value.get(key)
            if type(inner) is int and inner >= 0:
                return inner
    base = fallback if type(fallback) is int and fallback >= 0 else 0
    return base


def effective_cooldown_minutes(params: object, *, clinginess: object = None,
                               bilateral_farewell: bool = False) -> int:
    """睡前冷却容忍时长（分钟）。

    - 双边已明确道别 → 只保留极短缓冲（``farewell_buffer_minutes``，显式道别软加速）；
    - 否则在基准冷却上按 ``mood_climate`` 粘人度（0–1）调制：冷淡聊完即收、粘人时多留一会；
    - **调制只影响冷却，绝不突破最晚硬上限**（硬上限判定在 :func:`advance` 中恒优先）。
    """
    if bilateral_farewell is True:
        return _int_param(params, "farewell_buffer_minutes", 0)
    base = _int_param(params, "cooldown_minutes", 0)
    level = _float_or_none(clinginess)
    if level is None or not 0.0 <= level <= 1.0:
        return base
    return max(0, int(round(base * (0.5 + level))))


def gate_state(state_name: object) -> str | None:
    """闸门客观状态：只有 ``SLEEPING`` 产出 ``"sleeping"``，其余一律 ``None``（放行）。"""
    return GATE_SLEEPING if state_name == SLEEPING else None


def dynamic_block(state_name: object, plan: object, now: object = None) -> str:
    """睡前过渡期的动态区提示（**只陈述客观时间**，绝无生理感受 / 线下经历 / 情绪借口）。

    仅 ``WINDING_DOWN`` 产出文本；两段式硬上限的第一段（临近预告）在
    ``now >= plan.hard_limit_warning`` 时给出明确收尾信号。
    """
    if state_name != WINDING_DOWN or plan is None:
        return ""
    stamp = _epoch(now)
    hard_limit = _float_or_none(getattr(plan, "hard_limit", None))
    warning = _float_or_none(getattr(plan, "hard_limit_warning", None))
    bedtime = _float_or_none(getattr(plan, "planned_bedtime", None))
    if hard_limit is None:
        return ""
    near = warning is not None and stamp >= warning
    lines = [
        "作息状态：睡前过渡。",
        f"当前时间 {_clock(stamp)}；本周期计划入睡 {_clock(bedtime)}，最晚离线 {_clock(hard_limit)}。",
    ]
    if near:
        lines.append("已接近最晚离线时间：顺着当前对话自然收尾，并明确表示时间太晚、要先下线休息。")
    else:
        lines.append("本轮不主动开启需要长篇展开的新话题，不连环反问；用户还在聊就认真接住，顺势收尾。")
    lines.append("只依据上述客观时间陈述；不得编造困倦、疲惫等身体感受，不得编造线下经历或情绪借口，不做说教。")
    block = "\n".join(lines)
    return block[:_MAX_BLOCK_CHARS]


def bridge_block(now: object, plan: object, last_message_at: object, *,
                 pending_count: object = 0, already_bridged: bool = False) -> str:
    """跨夜首句衔接块（DESIGN.md §2.2 状态 1）。

    仅在「无积压 + 双方醒来后尚未互动 + 上次对话发生在本周期离线窗口之前且间隔足够长」
    时给出**一条极轻的客观时间锚点**；其余情况返回空串（其余在线时段不做冗余提示）。
    """
    if plan is None or already_bridged is True:
        return ""
    if coerce_pending_count(pending_count, 0) > 0:
        return ""  # 有积压时由宿主补课时间线覆盖，不再重复注入
    stamp = _epoch(now)
    last = _float_or_none(last_message_at)
    if last is None or last <= 0:
        return ""
    hard_limit = _float_or_none(getattr(plan, "hard_limit", None))
    wake = _float_or_none(getattr(plan, "planned_wake", None))
    if hard_limit is None or wake is None:
        return ""
    if last > hard_limit or stamp < wake:
        return ""
    gap = stamp - last
    if gap < _BRIDGE_MIN_GAP_SECONDS:
        return ""
    hours, minutes = int(gap // 3600), int((gap % 3600) // 60)
    lines = [
        f"距离上次对话已过去 {hours} 小时 {minutes} 分钟（上次对话 {_clock(last)}，当前 {_clock(stamp)}），"
        "其间处于离线时段。",
        "仅按客观时间自然衔接；不得编造刚醒、赖床、做梦、洗漱等经历或身体感受。",
    ]
    return "\n".join(lines)[:_MAX_BLOCK_CHARS]


def exposed(state: object, plan: object = None, *, pending_count: object = None) -> dict:
    """只读状态暴露（纯 JSON 值；供 ``mood_climate`` / ``mind_spark`` / ``night_digest`` 等消费）。"""
    name = _state_name(state)
    pending = coerce_pending_count(pending_count, getattr(state, "pending_count", 0))
    result = {
        "state": name,
        "state_since": float(_state_since(state)),
        "cycle_id": str(getattr(state, "cycle_id", "") or ""),
        "planned_bedtime": float(_float_or_none(getattr(state, "planned_bedtime", 0.0)) or 0.0),
        "planned_wake": float(_float_or_none(getattr(state, "planned_wake", 0.0)) or 0.0),
        "last_night_late_minutes": int(getattr(state, "last_night_late_minutes", 0) or 0),
        "compensation_minutes": int(getattr(state, "compensation_minutes", 0) or 0),
        "pending_count": int(pending),
        "has_pending": bool(pending > 0),
    }
    if plan is not None:
        result["rest_day"] = bool(getattr(plan, "rest_day", False))
        result["hard_limit"] = float(_float_or_none(getattr(plan, "hard_limit", 0.0)) or 0.0)
        result["wind_down_start"] = float(_float_or_none(getattr(plan, "wind_down_start", 0.0)) or 0.0)
    return result


def status_text(state: object, plan: object = None, now: object = None) -> str:
    """``/sleep status`` 用的客观文本（只陈述时间与水位，不含任何拟人借口）。"""
    name = _state_name(state)
    since = _state_since(state)
    stamp = _epoch(now)
    lines = [
        f"当前状态：{name}（进入于 {_clock(since) if since else '未知'}）",
        f"当前时间：{_clock(stamp)}",
        f"离线积压：{int(getattr(state, 'pending_count', 0) or 0)} 条",
        f"昨晚晚睡偏移：{int(getattr(state, 'last_night_late_minutes', 0) or 0)} 分钟"
        f"｜本周期熬夜补偿：{int(getattr(state, 'compensation_minutes', 0) or 0)} 分钟",
    ]
    wake_until = _manual_wake_until(state)
    if stamp < wake_until:
        lines.append(f"手动唤醒宽限至：{_clock(wake_until)}")
    if plan is not None:
        try:
            schedule = _sibling("schedule")
            lines.append(schedule.describe_plan(plan))
        except Exception:
            lines.append("本周期计划：暂不可用")
    else:
        lines.append("本周期计划：尚未采样")
    return "\n".join(lines)


# --------------------------------------------------------------------------- 状态推进


def _idle_ready(params: object, stamp: float, last_message_at: object, *,
                clinginess: object, bilateral_farewell: bool) -> tuple[bool, str]:
    """热聊粘滞冷却是否已满足。

    **拿不到可信的「上次双边对话时间」时一律返回未满足**：宁可不提前离线，也绝不误掐正在进行的
    对话；此时由最晚硬上限兜底（说到做到）。
    """
    last = _float_or_none(last_message_at)
    if last is None or last <= 0:
        return False, ""
    idle = stamp - last
    if idle < 0:
        return False, ""
    cooldown = effective_cooldown_minutes(params, clinginess=clinginess,
                                          bilateral_farewell=bilateral_farewell)
    if idle < cooldown * 60.0:
        return False, ""
    return True, (REASON_FAREWELL if bilateral_farewell is True else REASON_IDLE)


def _sleep_event(plan: object, late_minutes: int, reason: str, bilateral_farewell: bool) -> tuple:
    return (
        EVENT_ENTERING_SLEEP,
        {
            "cycle_id": str(getattr(plan, "cycle_id", "") or ""),
            "planned_bedtime": float(_float_or_none(getattr(plan, "planned_bedtime", 0.0)) or 0.0),
            "hard_limit": float(_float_or_none(getattr(plan, "hard_limit", 0.0)) or 0.0),
            "late_minutes": int(late_minutes),
            "reason": str(reason),
            "bilateral_farewell": bool(bilateral_farewell is True),
            # 裁决 3：双边已道别 > 入睡主动晚安。
            "suppress_goodnight": bool(bilateral_farewell is True),
        },
    )


def _wind_event(plan: object) -> tuple:
    return (
        EVENT_ENTERING_WINDING_DOWN,
        {
            "cycle_id": str(getattr(plan, "cycle_id", "") or ""),
            "planned_bedtime": float(_float_or_none(getattr(plan, "planned_bedtime", 0.0)) or 0.0),
            "hard_limit": float(_float_or_none(getattr(plan, "hard_limit", 0.0)) or 0.0),
        },
    )


def _wake_event(plan: object, has_pending: bool, pending: int, offline_from: float, stamp: float) -> tuple:
    return (
        EVENT_WOKE_UP,
        {
            "cycle_id": str(getattr(plan, "cycle_id", "") or ""),
            "has_pending": bool(has_pending),
            "pending_count": int(pending),
            "offline_from": float(offline_from),
            "offline_to": float(stamp),
            # 裁决 2：醒来补课 > 醒来主动开口（有积压时下游必须退让）。
            "defer_proactive": bool(has_pending),
        },
    )


def _enter_sleep(current: object, plan: object, params: object, stamp: float, pending: int, reason: str,
                 bilateral_farewell: bool) -> tuple[object, object, tuple, int]:
    schedule = _sibling("schedule")
    try:
        late = max(0, int(schedule.late_offset_minutes(stamp, getattr(plan, "planned_bedtime", 0.0))))
    except Exception:
        late = 0
    try:
        comp = max(0, int(schedule.late_compensation_minutes(late, params)))
    except Exception:
        comp = 0
    existing_comp = getattr(current, "compensation_minutes", 0)
    existing_comp = existing_comp if type(existing_comp) is int and existing_comp > 0 else 0
    current_wake = _float_or_none(getattr(current, "planned_wake", 0.0)) or 0.0
    changes: dict[str, object] = {
        "state": SLEEPING,
        "state_since": stamp,
        "pending_count": pending,
        "last_night_late_minutes": late,
        "manual_wake_until": 0.0,
    }
    if comp > existing_comp and current_wake > 0.0:
        # 熬夜单次补偿即时顺延次日早晨 planned_wake，避免错位到 24 小时后的后天早晨。
        delta = comp - existing_comp
        changes["planned_wake"] = current_wake + delta * 60.0
        changes["compensation_minutes"] = comp
    updated = _replace_state(current, **changes)
    updated_plan = plan
    if "planned_wake" in changes:
        try:
            rebuilt = schedule.plan_from_state(updated, params, rest_day=getattr(plan, "rest_day", None))
            if rebuilt is not None:
                updated_plan = rebuilt
        except Exception:
            pass
    return updated, updated_plan, (_sleep_event(updated_plan, late, reason, bilateral_farewell),), late


def _enter_wake(current: object, plan: object, params: object, stamp: float, pending: int) -> tuple[object, tuple, bool]:
    """到点上线：有实质积压且开启补课 → 停在 ``WAKING_UP`` 并请求一次补课；否则直接 ``AWAKE``。"""
    offline_from = _state_since(current)
    has_pending = pending > 0
    enable_catchup = getattr(params, "enable_catchup", True) is True
    event = _wake_event(plan, has_pending, pending, offline_from, stamp)
    if has_pending and enable_catchup:
        updated = _replace_state(current, state=WAKING_UP, state_since=stamp, pending_count=pending)
        return updated, (event,), True
    updated = _replace_state(current, state=AWAKE, state_since=stamp, pending_count=pending)
    return updated, (event,), False


def advance(state: object, params: object, now: object = None, *,
            last_message_at: object = None, bilateral_farewell: bool = False,
            clinginess: object = None, pending_count: object = None,
            calendar_state: object = None, rest_day: object = None,
            rng: object = None) -> Decision:
    """把作息状态向前推进一步（纯函数；不落盘、不广播、不请求宿主）。

    入参：

    - ``state``：当前持久化状态（``state.State``；``None`` 视为安全默认）。
    - ``params``：``params.Params``。
    - ``now``：可注入时刻（epoch 秒或 ``datetime``；``None`` 才回退当前时刻）。
    - ``last_message_at``：上次**双边**对话时间（epoch 秒）；未知传 ``None``（不提前离线）。
    - ``bilateral_farewell``：双边末尾是否已互道晚安 / 正式收尾（软加速 + 抑制重复晚安）。
    - ``clinginess``：``mood_climate`` 粘人度（0–1，可缺省；**不突破硬上限**）。
    - ``pending_count``：离线积压条数（缺省沿用状态里的水位）。
    - ``calendar_state`` / ``rest_day`` / ``rng``：透传给 ``schedule``（节假日基准、抖动可复现）。

    返回 :class:`Decision`；任何内部失败 → 「保持原状态、零事件、零补课请求」的安全决策。
    """
    try:
        schedule = _sibling("schedule")
        state_module = _sibling("state")
        current = state if state is not None else state_module.DEFAULT_STATE
        stamp = _epoch(now)
        pending = coerce_pending_count(pending_count, getattr(current, "pending_count", 0))

        plan, resampled = schedule.resolve_plan(stamp, params, current, rng=rng,
                                                calendar_state=calendar_state, rest_day=rest_day)
        if resampled:
            current = state_module.adopt_plan(current, plan, sampled_at=stamp)

        name = _state_name(current)
        events: tuple = ()
        request_catchup = False
        late = 0
        target = name
        reason = ""
        force_wake = False

        wake_until = _manual_wake_until(current)
        if 0.0 < wake_until <= stamp:
            current = _replace_state(current, manual_wake_until=0.0)
        planned_wake = float(getattr(plan, "planned_wake", 0.0) or 0.0)
        past_wake = planned_wake > 0.0 and stamp >= planned_wake

        # 手动补课可能早于首次计划采样；重采样不能重复广播醒来或重发在途请求。
        if resampled and (name == SLEEPING or (name == WAKING_UP and not wake_until)):
            # 跨入新周期却仍处于离线：视为到点上线（否则会永远睡下去）。
            target = WAKING_UP
            reason = REASON_WAKE
            force_wake = True
        elif name == SLEEPING:
            # 严格不破窗：只有到点才离开，普通聊天内容永远不会走到这里。
            if past_wake:
                target = WAKING_UP
                reason = REASON_WAKE
        elif name == WAKING_UP:
            since = _state_since(current)
            if since and stamp - since >= CATCHUP_STALE_SECONDS:
                target = AWAKE  # 补课回报迟迟不到：回落 AWAKE，积压由宿主搭便车处理
        elif name == AWAKE:
            # 本周期已过起床时间后不再自动回睡，直到正午切入新周期（防止醒来→正午硬乒乓循环）。
            # 宽限内仍更新积压水位，截止时立即按原计划裁决硬上限、空窗与道别。
            if not past_wake and stamp >= wake_until and stamp >= float(getattr(plan, "wind_down_start", 0.0) or 0.0):
                ready, idle_reason = _idle_ready(params, stamp, last_message_at,
                                                 clinginess=clinginess,
                                                 bilateral_farewell=bilateral_farewell)
                if stamp >= float(getattr(plan, "hard_limit", 0.0) or 0.0):
                    target, reason = SLEEPING, REASON_HARD_LIMIT
                elif ready:
                    target, reason = SLEEPING, idle_reason  # 空窗直入睡眠，不硬撑等待
                else:
                    target = WINDING_DOWN
        else:  # WINDING_DOWN
            if past_wake:
                target = AWAKE
            elif stamp >= float(getattr(plan, "hard_limit", 0.0) or 0.0):
                # 裁决 1：作息硬上限 > 情绪粘滞（硬上限判定恒优先于冷却判定）。
                target, reason = SLEEPING, REASON_HARD_LIMIT
            else:
                ready, idle_reason = _idle_ready(params, stamp, last_message_at,
                                                 clinginess=clinginess,
                                                 bilateral_farewell=bilateral_farewell)
                if ready:
                    target, reason = SLEEPING, idle_reason

        if target == SLEEPING and name != SLEEPING:
            current, plan, events, late = _enter_sleep(current, plan, params, stamp, pending,
                                                       reason or REASON_IDLE, bilateral_farewell)
        elif target == WINDING_DOWN and name != WINDING_DOWN:
            current = _replace_state(current, state=WINDING_DOWN, state_since=stamp, pending_count=pending)
            events = (_wind_event(plan),)
        elif target == WAKING_UP and (name != WAKING_UP or force_wake):
            current, events, request_catchup = _enter_wake(current, plan, params, stamp, pending)
        elif target == AWAKE and name != AWAKE:
            current = _replace_state(current, state=AWAKE, state_since=stamp, pending_count=pending)
        else:
            current = _replace_state(current, pending_count=pending)

        final_name = _state_name(current)
        return Decision(
            state=current,
            plan=plan,
            changed=final_name != name or bool(events),
            dirty=_fields(current) != _fields(state if state is not None else current) or resampled,
            events=events,
            request_catchup=request_catchup,
            gate=gate_state(final_name),
            prompt_block=dynamic_block(final_name, plan, stamp),
            late_minutes=late,
            resampled=resampled,
        )
    except Exception:
        return _safe(state)


def finish_catchup(state: object, now: object = None, *, pending_count: object = 0) -> object:
    """补课完成后转入 ``AWAKE``，保留手动唤醒时的原截止时间；失败原样返回。"""
    if _state_name(state) != WAKING_UP:
        return state
    stamp = _epoch(now)
    pending = coerce_pending_count(pending_count, 0)
    return _replace_state(state, state=AWAKE, state_since=stamp, pending_count=pending)


# --------------------------------------------------------------------------- 管理员覆盖


def manual_wake(state: object, params: object, now: object = None, *,
                pending_count: object = None) -> Decision:
    """``/sleep wake``：手动临时唤醒（解除离线挂起）。

    显式管理员覆盖：只改状态、**不广播事件**（避免污染下游的入睡 / 醒来语义）；
    积压留言留给宿主搭便车或后续补课处理。
    """
    try:
        stamp = _epoch(now)
        pending = coerce_pending_count(pending_count, getattr(state, "pending_count", 0))
        updated = _replace_state(state, state=AWAKE, state_since=stamp, pending_count=pending,
                                 manual_wake_until=_manual_wake_deadline(params, stamp))
        return Decision(state=updated, changed=_state_name(state) != AWAKE, dirty=True,
                        gate=None, prompt_block="")
    except Exception:
        return _safe(state)


def manual_wind(state: object, params: object, now: object = None, *,
                pending_count: object = None) -> Decision:
    """``/sleep wind``：立刻切入 ``WINDING_DOWN``（无需等到深夜），并广播进入睡前过渡事件。"""
    try:
        schedule = _sibling("schedule")
        state_module = _sibling("state")
        current = state if state is not None else state_module.DEFAULT_STATE
        stamp = _epoch(now)
        pending = coerce_pending_count(pending_count, getattr(current, "pending_count", 0))
        plan, resampled = schedule.resolve_plan(stamp, params, current, rng=None)
        if resampled:
            current = state_module.adopt_plan(current, plan, sampled_at=stamp)
        updated = _replace_state(current, state=WINDING_DOWN, state_since=stamp, pending_count=pending,
                                 manual_wake_until=0.0)
        return Decision(state=updated, plan=plan, changed=_state_name(state) != WINDING_DOWN, dirty=True,
                        events=(_wind_event(plan),), gate=None,
                        prompt_block=dynamic_block(WINDING_DOWN, plan, stamp), resampled=resampled)
    except Exception:
        return _safe(state)


def manual_sleep(state: object, params: object, now: object = None, *,
                 pending_count: object = None, bilateral_farewell: bool = False) -> Decision:
    """``/sleep sleep``：立刻切入 ``SLEEPING``（便于测试静默入队与防破窗），并广播入睡事件。"""
    try:
        schedule = _sibling("schedule")
        state_module = _sibling("state")
        current = state if state is not None else state_module.DEFAULT_STATE
        stamp = _epoch(now)
        pending = coerce_pending_count(pending_count, getattr(current, "pending_count", 0))
        plan, resampled = schedule.resolve_plan(stamp, params, current, rng=None)
        if resampled:
            current = state_module.adopt_plan(current, plan, sampled_at=stamp)
        updated, plan, events, late = _enter_sleep(current, plan, params, stamp, pending,
                                                   REASON_MANUAL, bilateral_farewell)
        return Decision(state=updated, plan=plan, changed=_state_name(state) != SLEEPING, dirty=True,
                        events=events, gate=GATE_SLEEPING, late_minutes=late, resampled=resampled)
    except Exception:
        return _safe(state)


def manual_wake_catchup(state: object, params: object, now: object = None, *,
                        pending_count: object = None) -> Decision:
    """``/sleep wake_catchup``：立刻走一次完整的 ``WAKING_UP`` 通读补课流程（走真实事件与补课请求）。"""
    try:
        schedule = _sibling("schedule")
        state_module = _sibling("state")
        current = state if state is not None else state_module.DEFAULT_STATE
        stamp = _epoch(now)
        pending = coerce_pending_count(pending_count, getattr(current, "pending_count", 0))
        plan, resampled = schedule.resolve_plan(stamp, params, current, rng=None)
        if resampled:
            current = state_module.adopt_plan(current, plan, sampled_at=stamp)
        updated, events, request_catchup = _enter_wake(current, plan, params, stamp, pending)
        updated = _replace_state(updated, manual_wake_until=_manual_wake_deadline(params, stamp))
        return Decision(state=updated, plan=plan, changed=True, dirty=True, events=events,
                        request_catchup=request_catchup, gate=gate_state(_state_name(updated)),
                        resampled=resampled)
    except Exception:
        return _safe(state)
