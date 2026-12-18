"""``shared_shelf`` 夜间任务卡的事件协议与来源核验；不持有注册器或对话窗口。

**模块级零 IO、零 import ``app`` / 兄弟 mod**；任何异常都不外抛：校验失败返回空元组，
并至多记 1 条脱敏 WARNING（只记阶段标识与异常类型名，绝不记对话原文或异常消息）。
``night_digest`` 未启用 / 未回传 / 槽位被丢弃时**静默零写入**，不影响白天能力。
"""
from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


def completion_event(period: str, task: str) -> str:
    """周期任务完成事件的公开命名约定：``on_<周期>_<任务>_done``。"""
    return f"on_{period}_{task}_done"


#: 夜间总线完成事件名（与 ``night_digest`` 公开广播口径一致）。
DIGEST_DONE = completion_event(period="night", task="digest")


def _type_name(exc: object) -> str:
    """异常类型名（只保留字母数字下划线并截断），绝不取异常消息。"""
    try:
        name = type(exc).__name__
    except Exception:  # pragma: no cover - type() 不应失败
        return "unknown"
    cleaned = "".join(char for char in str(name) if char.isalnum() or char == "_")
    return (cleaned or "unknown")[:64]


def register_card(register, card: dict) -> bool:
    """只接受公开三参数注册器明确确认（返回 ``True``）的卡；异常记 1 条脱敏 WARNING。"""
    try:
        return register(card["slot"], card["prompt_fragment"], card["schema"]) is True
    except Exception as exc:
        logger.warning("shared_shelf: digest card registration failed (error=%s)", _type_name(exc))
        return False


def verified_items(payload: dict, slot: str, view, normalize_items) -> tuple[dict, ...]:
    """先按本批游标校验，再排除助手行、空正文和已退出活跃窗口的来源。

    槽位不在 ``payload.slots`` 或出现在 ``payload.dropped`` 时直接返回空元组（不读窗口）。
    """
    try:
        if not isinstance(payload, dict):
            return ()
        slots = payload.get("slots")
        dropped = payload.get("dropped", ())
        if not isinstance(slots, dict) or slot not in slots:
            return ()
        if not isinstance(dropped, (list, tuple)) or slot in dropped:
            return ()
        items = normalize_items(slots[slot], payload.get("start_id"), payload.get("end_id"))
        if not items:
            return ()

        reader = getattr(view, "active_window", None)
        if not callable(reader):
            return ()
        user_ids = set()
        for row in reader():
            if isinstance(row, dict):
                ident, role, text = row.get("msg_id"), row.get("role"), row.get("text")
            else:
                ident = getattr(row, "msg_id", None)
                role = getattr(row, "role", None)
                text = getattr(row, "text", None)
            if type(ident) is int and role == "user" and isinstance(text, str) and text.strip():
                user_ids.add(ident)
        return tuple(
            item for item in items
            if isinstance(item, dict) and item.get("source_msg_id") in user_ids
        )
    except Exception as exc:
        logger.warning("shared_shelf: digest delivery verification failed (error=%s)", _type_name(exc))
        return ()
