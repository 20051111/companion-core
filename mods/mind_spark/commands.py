"""``mind_spark`` 管理员命令解析与格式化（``/spark``，CC-03）。

本模块只做**三件事**：解析管理员输入、调用运行层既有入口、把结果格式化成客观文本。

- **不依赖未完成的 ``runtime.py``**：运行态通过 :func:`handle_command` 的 ``runtime`` 参数
  注入（鸭子类型，见下方「入口适配契约」），本模块不 import 宿主、不 import 兄弟 mod。
- **不自行调用模型、不自行发信**：提取只走 ``runtime.extract()``，主动开口演练只走
  ``runtime.trigger(scene)``（是否排队、是否过四道滤网、是否送达全部由运行层与宿主裁决）。
- **不伪造成功**：运行层没给出明确结果时，一律写「结果未回（未确认）」。
- **非法参数不触发业务**：参数不合法只回帮助文案，一次运行层调用都不发生。
- **失败隔离**：任何异常 → 1 条脱敏 WARNING + 失败文案，绝不抛给宿主。

入口适配契约（``runtime`` 需提供的方法，缺失即返回「未激活」文案而不是崩溃）：

====================  ==========================================================
方法                  约定
====================  ==========================================================
``status()``          返回一次只读快照（``dict`` 或带同名属性的对象），字段：
                      ``awaiting_reply``（未回复熔断）、``last_proactive_at``、
                      ``cooldowns``（标签 → 截止时间，Unix 秒）、
                      ``open_loops``（``key`` / ``evidence`` / ``due_at`` / ``expires_at``）、
                      ``notes``（``key`` / ``summary`` / ``expires_at`` / ``rolls``）、
                      ``now``（可选，Unix 秒；缺省取 ``runtime.now``）
``extract()``         跳过回合冷却，立刻做一次短期挂念快筛与提取；返回可展示文本或 ``None``
``trigger(scene)``    跳过静默冷却，立刻跑一次四道滤网与主动开口演练；
                      ``scene`` ∈ ``normal`` / ``morning`` / ``night``
``reset_lock()``      调试专用，清除未回复熔断锁；返回 ``bool`` / 文本 / ``None``
``list_reminders()``  只读列出待提醒事项，返回文本
``scan_reminders()``  立即扫描，仍经滤网、熔断与主动冷却，返回文本
``reset_reminders()`` 清空提醒账本，保留熔断与主动冷却，返回文本
``now``（可选）       Unix 秒（数值或可调用对象），仅用于状态里的剩余时间换算
====================  ==========================================================
"""

from __future__ import annotations

import logging
from datetime import datetime

logger = logging.getLogger(__name__)

COMMAND_NAME = "/spark"

USAGE = ("/spark status | extract | trigger [普通|早安|晚安] | reset_lock\n"
         "reminders（待提醒清单） | scan_reminders（立即扫描） | reset_reminders（仅清空提醒账本）")

_REMINDER_METHODS = {
    "reminders": "list_reminders",
    "scan_reminders": "scan_reminders",
    "reset_reminders": "reset_reminders",
}

TRIGGER_USAGE = "用法：/spark trigger [普通|早安|晚安]（也可用 normal / morning / night，缺省普通）"

#: 子命令别名 → 内部动作（全部小写比较）。
_ACTIONS = {
    "status": "status", "状态": "status",
    "extract": "extract", "提取": "extract",
    "trigger": "trigger", "触发": "trigger", "演练": "trigger",
    "reset_lock": "reset_lock", "reset": "reset_lock", "解锁": "reset_lock",
    "help": "help", "帮助": "help",
}

#: 场景别名 → 运行层认识的场景名。
_SCENES = {
    "normal": "normal", "普通": "normal", "日常": "normal",
    "morning": "morning", "早安": "morning",
    "night": "night", "晚安": "night",
}

_MAX_ITEMS_SHOWN = 8

__all__ = ("COMMAND_NAME", "TRIGGER_USAGE", "USAGE", "handle_command")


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


def _require(runtime: object, name: str):
    """返回 ``(可调用对象, 错误文案)``；错误文案非空表示不可用。"""
    method = getattr(runtime, name, None) if runtime is not None else None
    if not callable(method):
        return None, f"mind_spark 未激活（缺少 {name}）"
    return method, ""


def _field(source: object, name: str, default: object = None) -> object:
    if isinstance(source, dict):
        return source.get(name, default)
    return getattr(source, name, default)


def _num(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return float(value)
    except (TypeError, ValueError, OverflowError):  # pragma: no cover - 数值转换兜底
        return None


def _clock(runtime: object, snapshot: object) -> float | None:
    now = _num(_field(snapshot, "now", None))
    if now is not None:
        return now
    source = getattr(runtime, "now", None) if runtime is not None else None
    if callable(source):
        try:
            source = source()
        except Exception:
            return None
    return _num(source)


def _items(value: object) -> tuple:
    if isinstance(value, (list, tuple)):
        return tuple(value)
    return ()


def _stamp(value: object) -> str:
    seconds = _num(value)
    if seconds is None:
        return "未知"
    try:
        return datetime.fromtimestamp(seconds).strftime("%m-%d %H:%M")
    except (OverflowError, OSError, ValueError):
        return "未知"


def _remaining(deadline: object, now: float | None) -> str:
    end = _num(deadline)
    if end is None or now is None:
        return ""
    left = end - now
    if left <= 0:
        return "已结束"
    minutes = int(left // 60)
    if minutes >= 60:
        return f"剩 {minutes // 60} 小时 {minutes % 60} 分"
    return f"剩 {minutes} 分" if minutes else "剩不到 1 分"


def _ago(value: object, now: float | None) -> str:
    seconds = _num(value)
    if seconds is None or now is None:
        return ""
    minutes = int(max(0.0, now - seconds) // 60)
    if minutes >= 60:
        return f"（{minutes // 60} 小时 {minutes % 60} 分前）"
    return f"（{minutes} 分钟前）"


def _clip(text: object, limit: int = 60) -> str:
    raw = text if isinstance(text, str) else str(text)
    raw = raw.strip().replace("\n", " ")
    return raw if len(raw) <= limit else raw[:limit] + "…"


def _result_text(value: object, empty_text: str) -> str:
    """运行层返回值 → 客观文案；没有明确结果时如实说明未确认。"""
    if value is None:
        return empty_text
    if isinstance(value, str):
        return value.strip() or empty_text
    if isinstance(value, dict):
        lines = [f"{key}：{item}" for key, item in value.items()]
        return "\n".join(lines) if lines else empty_text
    text = str(value).strip()
    return text or empty_text


# ───────────────────────────── 各子命令 ─────────────────────────────


def _status(runtime: object) -> str:
    method, error = _require(runtime, "status")
    if error:
        return error
    snapshot = method()
    if snapshot is None:
        return "mind_spark 状态读取失败（详见日志）"
    now = _clock(runtime, snapshot)

    awaiting = bool(_field(snapshot, "awaiting_reply", False))
    lines = ["mind_spark 状态",
             "未回复熔断：" + ("生效中（用户未回，不会有下一条）" if awaiting else "未生效")]

    last = _field(snapshot, "last_proactive_at", None)
    lines.append("上次主动：" + (_stamp(last) + _ago(last, now) if _num(last) is not None else "无"))

    cooldowns = _field(snapshot, "cooldowns", {}) or {}
    active = []
    if isinstance(cooldowns, dict):
        for label, deadline in cooldowns.items():
            left = _remaining(deadline, now)
            if left == "已结束":
                continue
            active.append(f"{label}（{_stamp(deadline)}{'，' + left if left else ''}）")
    lines.append("同类冷却：" + ("；".join(active[:_MAX_ITEMS_SHOWN]) if active else "无"))

    loops = _items(_field(snapshot, "open_loops", ()))
    if loops:
        lines.append(f"短期挂念 {len(loops)} 条：")
        for loop in loops[:_MAX_ITEMS_SHOWN]:
            lines.append(
                f"· {_clip(_field(loop, 'key', '?'))}｜原话：{_clip(_field(loop, 'evidence', ''))}"
                f"｜回响 {_stamp(_field(loop, 'due_at', None))} 起，{_stamp(_field(loop, 'expires_at', None))} 止")
    else:
        lines.append("短期挂念：无")

    notes = _items(_field(snapshot, "notes", ()))
    if notes:
        lines.append(f"滚动笔记 {len(notes)} 条：")
        for note in notes[:_MAX_ITEMS_SHOWN]:
            rolls = _num(_field(note, "rolls", 0)) or 0
            lines.append(
                f"· {_clip(_field(note, 'key', '?'))}｜{_clip(_field(note, 'summary', ''))}"
                f"｜已酝酿 {int(rolls)} 次，{_stamp(_field(note, 'expires_at', None))} 过期")
    else:
        lines.append("滚动笔记：无")
    return "\n".join(lines)


def _extract(runtime: object, rest: list[str]) -> str:
    if rest:
        return "用法：/spark extract（不带参数）\n" + USAGE
    method, error = _require(runtime, "extract")
    if error:
        return error
    return _result_text(method(), "已提交短期挂念提取，结果未回（未确认完成）")


def _trigger(runtime: object, rest: list[str]) -> str:
    if len(rest) > 1:
        return TRIGGER_USAGE
    scene = "normal"
    if rest:
        scene = _SCENES.get(rest[0].lower())
        if scene is None:
            return f"未知场景：{rest[0]}\n" + TRIGGER_USAGE
    method, error = _require(runtime, "trigger")
    if error:
        return error
    return _result_text(method(scene), "已提交主动开口演练，结果未回（未确认送达）")


def _reset_lock(runtime: object, rest: list[str]) -> str:
    if rest:
        return "用法：/spark reset_lock（不带参数）\n" + USAGE
    method, error = _require(runtime, "reset_lock")
    if error:
        return error
    value = method()
    if isinstance(value, bool):
        return "已清除未回复熔断锁" if value else "熔断锁未清除（当前无锁或操作未生效）"
    return _result_text(value, "熔断锁未清除（未确认结果）")


# ───────────────────────────── 入口 ─────────────────────────────


def _dispatch(runtime: object, args: object) -> str:
    text = args if isinstance(args, str) else ""
    tokens = text.split()
    if tokens and tokens[0].lower() in (COMMAND_NAME, COMMAND_NAME.lstrip("/")):
        tokens = tokens[1:]
    if not tokens:
        return USAGE
    command = tokens[0].lower()
    rest = tokens[1:]
    if command in _REMINDER_METHODS:
        if rest:
            return f"用法：/spark {command}（不带参数）\n{USAGE}"
        method, error = _require(runtime, _REMINDER_METHODS[command])
        if error:
            return error
        return _result_text(method(), "提醒操作结果未回（未确认）")
    action = _ACTIONS.get(command)
    if action is None:
        return f"未知子命令：{tokens[0]}\n{USAGE}"
    if action == "help":
        return USAGE
    if action == "status":
        return _status(runtime)
    if action == "extract":
        return _extract(runtime, rest)
    if action == "trigger":
        return _trigger(runtime, rest)
    return _reset_lock(runtime, rest)


def handle_command(runtime: object, args: object) -> str:
    """``/spark`` 处理器：必须返回 ``str``；任何异常 → 1 条脱敏日志 + 失败文案。"""
    try:
        return _dispatch(runtime, args)
    except Exception as exc:
        _warn("mind_spark: command failed (error=%s)", _type_name(exc))
        return "mind_spark 命令执行失败（详见日志）"
