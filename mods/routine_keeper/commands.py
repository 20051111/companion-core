"""``routine_keeper`` 管理员命令解析与格式化（``/remind``，CC-03）。

本模块只做**三件事**：解析管理员输入、调用既有业务入口、把结果格式化成客观文本。

- **不依赖未完成的 ``runtime.py``**：运行态通过 :func:`handle_command` 的 ``runtime`` 参数
  注入（鸭子类型，见下方「入口适配契约」），本模块不 import 宿主、不 import 兄弟 mod。
- **不自行调用模型**：建卡只走 :meth:`Intake.manual_add`（确定性、零模型），变更只走
  :meth:`Intake.manage`，立即触发只走 :meth:`ReminderEngine.fire`（仍受暂停、当日去重、
  睡眠与两级核查约束）。
- **不伪造送达成功**：``fire`` 的回执码如实转写，未确认送达一律写「未确认送达」。
- **失败隔离**：任何异常 → 1 条脱敏 WARNING + 失败文案，绝不抛给宿主。

入口适配契约（``runtime`` 需提供的属性，缺失即返回「未激活」文案而不是崩溃）：

====================  ==========================================================
属性                  约定
====================  ==========================================================
``store``             ``ReminderStore`` 同形：``list(include_archived=False)`` /
                      ``get(id)`` / ``pending``
``intake``            :class:`mods.routine_keeper.intake.Intake`：
                      ``manual_add(subject, *, time_rule, recurrence, keywords=(), now=None)``、
                      ``manage(action, target, *, request=None, now=None)``、``busy``
``engine``            :class:`mods.routine_keeper.engine.ReminderEngine`：``fire(id) -> str``
``now``（可选）       返回本地 ``datetime`` 的可调用对象（缺省取系统时钟）
``simulate``（可选）  ``simulate(reminder_id) -> str``；缺省走本模块的只读预览
====================  ==========================================================
"""

from __future__ import annotations

import logging
import re
from datetime import datetime

from . import intake as _intake
from . import schedule as _schedule

logger = logging.getLogger(__name__)

COMMAND_NAME = "/remind"

USAGE = (
    "/remind status | list | add <事项> <时间> [周期] | pause <编号或事项> | "
    "resume <编号或事项> | del <编号或事项> | done <编号或事项> | fire <编号> | simulate <编号>"
)

ADD_USAGE = (
    "用法：/remind add <事项> <时间> [周期]\n"
    "时间：单次用 2026-03-12 08:00（或 2026-03-12T08:00:00）；周期用 08:00\n"
    "周期：once 单次｜daily 每日｜workday 工作日｜weekend 周末｜weekly:0-6（0 为周一）"
)

#: 子命令别名 → 内部动作（全部小写比较）。
_ACTIONS = {
    "status": "status", "状态": "status",
    "list": "list", "ls": "list", "列表": "list",
    "add": "add", "新增": "add",
    "pause": "pause", "暂停": "pause",
    "resume": "resume", "恢复": "resume",
    "del": "del", "delete": "del", "remove": "del", "删除": "del",
    "done": "done", "complete": "done", "finish": "done", "完成": "done",
    "fire": "fire", "触发": "fire",
    "simulate": "simulate", "sim": "simulate", "模拟": "simulate",
    "help": "help", "帮助": "help",
}

#: 管理员周期写法 → ``Intake.manual_add`` 认识的 recurrence（``_recurrence_kind`` 口径）。
_RECURRENCE_ALIASES = {
    "once": "once", "单次": "once",
    "daily": "daily", "每日": "daily", "每天": "daily",
    "workday": "weekdays", "weekdays": "weekdays", "工作日": "weekdays",
    "weekend": "weekends", "weekends": "weekends", "周末": "weekends",
}
_WEEKLY_RE = re.compile(r"weekly:([0-6])\Z")
_WEEKLY_ALIASES = {
    "每周一": 0, "每周二": 1, "每周三": 2, "每周四": 3,
    "每周五": 4, "每周六": 5, "每周日": 6, "每周天": 6,
}
_ABSOLUTE_RE = re.compile(
    r"(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})(?::(\d{2}))?\Z")

#: ``ReminderEngine.fire`` 回执码 → 客观文案（未确认送达的一律如实说明）。
_FIRE_TEXT = {
    "not_found": "没有这条提醒",
    "paused": "该提醒已暂停，未触发",
    "pending": "该提醒已有在途执行，未重复触发",
    "checking": "已提交二级核查，结果未回（未确认送达）",
    "submitted": "已递交宿主主动回合，结果未回（未确认送达）",
    "delivered": "已送达",
    "stale": "执行期间条目已变更，本次未送达",
    "failed": "触发失败（详见日志）",
    "rejected": "宿主队列拒绝提交，未触发",
    "no_queue": "后台队列不可用（async_worker 未启用），未触发",
    "no_factory": "后台任务卡工厂不可用，未触发",
    "no_host_turn": "宿主主动回合通道不可用，未触发",
    "backoff": "此前派发失败处于退避冷却中，本次未重复触发",
    "awaiting_response": "等待确认是否暂停，本次未追发",
    _schedule.ALREADY_FIRED: "今天已经处理过，未重复触发",
    _schedule.NOT_YET: "还没到时间，未触发",
    _schedule.NOT_TODAY: "今天不在周期内，未触发",
    _schedule.TOO_LATE: "已过当天有效窗口，未触发",
    _schedule.SLEEP_DEFERRED: "处于睡眠静音，周期习惯顺延到清醒后",
    _schedule.DUE: "已判定到期",
}

_MAX_KEYWORDS_SHOWN = 12

__all__ = (
    "ADD_USAGE",
    "COMMAND_NAME",
    "USAGE",
    "handle_command",
)


# ───────────────────────────── 内部工具 ─────────────────────────────


def _warn(message: str, *args: object) -> None:
    try:
        logger.warning(message, *args)
    except Exception:  # pragma: no cover - 日志设施不可用时静默
        pass


def _type_name(exc: object) -> str:
    try:
        name = type(exc).__name__
    except Exception:  # pragma: no cover
        return "unknown"
    return ("".join(c for c in str(name) if c.isalnum() or c == "_") or "unknown")[:64]


def _part(runtime: object, name: str) -> object:
    return getattr(runtime, name, None) if runtime is not None else None


def _store_items(store: object, *, include_archived: bool = False) -> tuple | None:
    """读取清单；失败返回 ``None``（调用方给出失败文案，不猜测内容）。"""
    reader = getattr(store, "list", None)
    if not callable(reader):
        return None
    try:
        items = reader(include_archived=include_archived)
    except TypeError:
        try:
            items = reader()
        except Exception as exc:
            _warn("routine_keeper: reminder list unavailable (error=%s)", _type_name(exc))
            return None
    except Exception as exc:
        _warn("routine_keeper: reminder list unavailable (error=%s)", _type_name(exc))
        return None
    return tuple(items) if isinstance(items, (tuple, list)) else None


def _pending(store: object) -> object | None:
    try:
        return getattr(store, "pending", None)
    except Exception as exc:  # pragma: no cover - 属性读取不应失败
        _warn("routine_keeper: pending clarification unreadable (error=%s)", _type_name(exc))
        return None


def _today(runtime: object) -> str:
    clock = _part(runtime, "now")
    if callable(clock):
        try:
            value = clock()
        except Exception:
            value = None
        if isinstance(value, datetime):
            return value.date().isoformat()
    return datetime.now().date().isoformat()


def _is_awaiting_response(item: object) -> bool:
    return (
        bool(getattr(item, "recurring", False))
        and not getattr(item, "archived", False)
        and not getattr(item, "paused", False)
        and getattr(item, "last_result", None) == "asked"
        and bool(getattr(item, "ignored_count", 0))
    )


def _state_text(item: object) -> str:
    if getattr(item, "archived", False):
        return "已归档"
    if getattr(item, "paused", False):
        return "已暂停"
    if _is_awaiting_response(item):
        return "等待确认是否暂停"
    return "启用"


def _keywords_text(item: object) -> str:
    words = tuple(getattr(item, "keywords", ()) or ())
    if not words:
        return ""
    shown = "、".join(words[:_MAX_KEYWORDS_SHOWN])
    if len(words) > _MAX_KEYWORDS_SHOWN:
        shown += f"…（共 {len(words)} 个）"
    return f"｜关联词表：{shown}"


def _describe(item: object) -> str:
    try:
        return _intake.describe_reminder(item)
    except Exception:  # pragma: no cover - describe 内部只读属性
        return f"{getattr(item, 'date', '')} {getattr(item, 'time', '')}".strip()


def _line(item: object) -> str:
    return (f"#{getattr(item, 'id', '?')} [{_state_text(item)}] "
            f"{_describe(item)} {getattr(item, 'text', '')}{_keywords_text(item)}")


def _outcome_text(outcome: object) -> str:
    """``IntakeOutcome`` → 客观文案；只转写既有结果，不新增承诺。"""
    if outcome is None:
        return "操作未执行（详见日志）"
    feedback = getattr(outcome, "feedback", "") or ""
    if isinstance(feedback, str) and feedback.strip():
        return feedback
    status = getattr(outcome, "status", "")
    reason = getattr(outcome, "reason", "")
    if status == _intake.STATUS_FAILED:
        return "操作失败（详见日志）"
    if status == _intake.STATUS_REJECTED:
        return f"操作未执行：{reason or '参数无效'}"
    return f"操作结果：{status or '未知'}" + (f"（{reason}）" if reason else "")


def _recurrence(token: object) -> str | None:
    if not isinstance(token, str):
        return None
    key = token.strip().lower()
    if key in _RECURRENCE_ALIASES:
        return _RECURRENCE_ALIASES[key]
    if key in _WEEKLY_ALIASES:
        return f"weekly:{_WEEKLY_ALIASES[key]}"
    matched = _WEEKLY_RE.fullmatch(key)
    if matched is not None:
        return f"weekly:{matched.group(1)}"
    return None


def _time_rule(token: str, recurrence: str) -> str:
    """常见写法规范化；无法识别时原样交给 ``Intake`` 走确定性追问（命令层不猜）。"""
    if recurrence == "once":
        matched = _ABSOLUTE_RE.fullmatch(token)
        if matched is not None:
            year, month, day, hour, minute, second = matched.groups()
            return f"{year}-{month}-{day}T{hour}:{minute}:{second or '00'}"
    return token


def _resolve_id(store: object, target: str) -> tuple[str, str]:
    """``fire`` / ``simulate`` 的目标解析：编号优先，其次唯一事项名。

    返回 ``(编号, 错误文案)``；编号为空表示解析失败。
    """
    if store is None:
        return target, ""
    getter = getattr(store, "get", None)
    if callable(getter):
        try:
            if getter(target) is not None:
                return target, ""
        except Exception as exc:
            _warn("routine_keeper: reminder lookup failed (error=%s)", _type_name(exc))
            return "", "提醒清单读取失败（详见日志）"
    items = _store_items(store)
    if items is None:
        return "", "提醒清单读取失败（详见日志）"
    exact = [item for item in items if getattr(item, "text", "") == target]
    if len(exact) == 1:
        return str(getattr(exact[0], "id", "")), ""
    if len(exact) > 1:
        return "", "有不止一条提醒叫这个名，请用编号"
    return "", f"没有这条提醒：{target}"


# ───────────────────────────── 各子命令 ─────────────────────────────


def _status(runtime: object) -> str:
    store = _part(runtime, "store")
    if store is None:
        return "routine_keeper 未激活（缺少 store）"
    active = _store_items(store)
    if active is None:
        return "提醒清单读取失败（详见日志）"
    everything = _store_items(store, include_archived=True)
    if everything is None:
        everything = active
    once = sum(1 for item in active if not getattr(item, "recurring", False))
    recurring = len(active) - once
    paused = sum(1 for item in active if getattr(item, "paused", False))
    awaiting = sum(1 for item in active if _is_awaiting_response(item))
    archived = len(everything) - len(active)
    intake = _part(runtime, "intake")
    busy = bool(getattr(intake, "busy", False)) if intake is not None else False
    pending = _pending(store)
    lines = [
        "routine_keeper 状态",
        f"未归档 {len(active)} 条（单次 {once} / 周期 {recurring}），其中暂停 {paused} 条；已归档 {archived} 条",
        f"等待确认是否暂停：{awaiting} 条",
        f"待澄清托付：{'有' if pending is not None else '无'}",
        f"在途解析：{'有' if busy else '无'}",
        "明细见 /remind list",
    ]
    return "\n".join(lines)


def _list(runtime: object) -> str:
    store = _part(runtime, "store")
    if store is None:
        return "routine_keeper 未激活（缺少 store）"
    items = _store_items(store)
    if items is None:
        return "提醒清单读取失败（详见日志）"
    pending = _pending(store)
    if not items:
        # 空清单也要如实交代未决澄清：否则已发出的追问会被清单早退吞掉。
        lines = ["当前没有提醒或习惯"]
    else:
        lines = [f"共 {len(items)} 条："]
        lines.extend(_line(item) for item in items)
    if pending is not None:
        lines.append(f"待澄清托付：{getattr(pending, 'question', '')}")
    return "\n".join(lines)


def _add(runtime: object, tokens: list[str]) -> str:
    intake = _part(runtime, "intake")
    if intake is None:
        return "routine_keeper 未激活（缺少 intake）"
    recurrence = _recurrence(tokens[-1]) if tokens else None
    rest = tokens[:-1] if recurrence is not None else tokens
    if len(rest) < 2:
        return ADD_USAGE
    date_time = " ".join(rest[-2:])
    time_parts = 2 if _ABSOLUTE_RE.fullmatch(date_time) else 1
    subject = " ".join(rest[:-time_parts]).strip()
    raw_time = date_time if time_parts == 2 else rest[-1]
    if not subject:
        return ADD_USAGE
    if recurrence is None:
        if _ABSOLUTE_RE.fullmatch(raw_time) is not None:
            recurrence = "once"
        else:
            return "周期习惯需要写明周期（once / daily / workday / weekend / weekly:0-6）\n" + ADD_USAGE
    outcome = intake.manual_add(subject, time_rule=_time_rule(raw_time, recurrence),
                               recurrence=recurrence)
    return _outcome_text(outcome)


def _manage(runtime: object, action: str, tokens: list[str]) -> str:
    intake = _part(runtime, "intake")
    if intake is None:
        return "routine_keeper 未激活（缺少 intake）"
    target = " ".join(tokens).strip()
    if not target:
        return f"用法：/remind {action} <编号或事项名>"
    outcome = intake.manage({"pause": "pause", "resume": "resume",
                             "del": "cancel", "done": "complete"}[action], target)
    return _outcome_text(outcome)


def _fire(runtime: object, tokens: list[str]) -> str:
    engine = _part(runtime, "engine")
    if engine is None:
        return "routine_keeper 未激活（缺少 engine）"
    if len(tokens) != 1:
        return "用法：/remind fire <编号>（一次只触发一条）"
    target = tokens[0]
    reminder_id, error = _resolve_id(_part(runtime, "store"), target)
    if error:
        return error
    status = engine.fire(reminder_id)
    text = _FIRE_TEXT.get(status)
    if text is None:
        return f"触发结果未识别：{status}（未确认送达）"
    return f"#{reminder_id}：{text}"


def _simulate(runtime: object, tokens: list[str]) -> str:
    if len(tokens) != 1:
        return "用法：/remind simulate <编号>"
    target = tokens[0]
    store = _part(runtime, "store")
    reminder_id, error = _resolve_id(store, target)
    if error:
        return error
    injected = _part(runtime, "simulate")
    if callable(injected):
        try:
            text = injected(reminder_id)
        except Exception as exc:
            _warn("routine_keeper: simulate failed (error=%s)", _type_name(exc))
            return "模拟失败（详见日志）"
        return text if isinstance(text, str) and text.strip() else "模拟未返回结果"
    if store is None:
        return "routine_keeper 未激活（缺少 store）"
    getter = getattr(store, "get", None)
    item = None
    if callable(getter):
        try:
            item = getter(reminder_id)
        except Exception as exc:
            _warn("routine_keeper: reminder lookup failed (error=%s)", _type_name(exc))
            return "提醒清单读取失败（详见日志）"
    if item is None:
        return f"没有这条提醒：{target}"
    today = _today(runtime)
    handled = getattr(item, "last_handled", None)
    lines = [
        f"模拟（只读预览，不发送、不改状态）：#{getattr(item, 'id', '?')} "
        f"{_describe(item)} {getattr(item, 'text', '')}",
        f"状态：{_state_text(item)}",
        f"今日（{today}）已处理：{'是' if handled == today else '否'}",
    ]
    keywords = _keywords_text(item)
    if keywords:
        lines.append(keywords.lstrip("｜"))
    lines.append("模拟不触发两级核查与主动回合；真实触发用 /remind fire")
    return "\n".join(lines)


# ───────────────────────────── 入口 ─────────────────────────────


def _dispatch(runtime: object, args: object) -> str:
    text = args if isinstance(args, str) else ""
    tokens = text.split()
    if tokens and tokens[0].lower() in (COMMAND_NAME, COMMAND_NAME.lstrip("/")):
        tokens = tokens[1:]
    if not tokens:
        return USAGE
    action = _ACTIONS.get(tokens[0].lower())
    if action is None:
        return f"未知子命令：{tokens[0]}\n{USAGE}"
    rest = tokens[1:]
    if action == "help":
        return USAGE
    if action == "status":
        return _status(runtime)
    if action == "list":
        return _list(runtime)
    if action == "add":
        return _add(runtime, rest)
    if action in ("pause", "resume", "del", "done"):
        return _manage(runtime, action, rest)
    if action == "fire":
        return _fire(runtime, rest)
    return _simulate(runtime, rest)  # pragma: no cover - 动作表已穷尽


def handle_command(runtime: object, args: object) -> str:
    """``/remind`` 处理器：必须返回 ``str``；任何异常 → 1 条脱敏日志 + 失败文案。"""
    try:
        return _dispatch(runtime, args)
    except Exception as exc:
        _warn("routine_keeper: command failed (error=%s)", _type_name(exc))
        return "routine_keeper 命令执行失败（详见日志）"
