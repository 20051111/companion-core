"""夜间反刍的纯函数增量切片；无文件 IO、宿主依赖、日志或模型调用。

只消费调用方已经从 ``host.active_window()`` 取得的不可变快照。游标之后必须出现完整的
双边交互（用户发言及助手回应），且文本具有实质内容，才返回批次；否则返回 ``None``，
由调用方保证零后台模型调用。末尾尚未回应的用户消息保留到下一晚，不推进水位。

已知限制（L1 已裁决的降级）：无法读取活跃窗口以外的历史，游标只能覆盖当前窗口中的
``msg_id``。停服过久导致旧消息退出窗口时，本模块不会伪造游标、猜测缺失文本或自行打开
``raw_logs.jsonl``；可见新增消息仍按水位严格防重，缺失部分记录为交付遗留限制。
"""
from __future__ import annotations

from dataclasses import dataclass
from math import isfinite
from typing import Iterable, Protocol

__all__ = (
    "MIN_SUBSTANTIVE_CHARS", "DigestBatch", "substantive_length", "select_batch",
)

#: 去除空白与标点后的最少有效字符数。短寒暄、几个“嗯”及连续表情不会触发模型。
MIN_SUBSTANTIVE_CHARS = 24


class _Message(Protocol):
    msg_id: int
    ts: int
    role: str
    text: str


@dataclass(frozen=True, slots=True)
class DigestBatch:
    """一次可消费的增量批次；``start_id`` 是原水位，``end_id`` 是精确新水位。"""

    new: tuple
    start_id: int
    end_id: int

    @property
    def messages(self) -> tuple:
        """兼容面向调用方的语义名称；与 ``new`` 指向同一只读元组。"""
        return self.new


def _is_int(value: object) -> bool:
    return type(value) is int


def _time(value: object) -> bool:
    return _is_int(value) or (type(value) is float and isfinite(value))


def _ordered(messages: Iterable[_Message] | None) -> tuple[_Message, ...]:
    try:
        candidates = list(messages) if messages is not None else []
    except (TypeError, ValueError):
        return ()
    accepted = []
    for message in candidates:
        if (
            _is_int(getattr(message, "msg_id", None))
            and _time(getattr(message, "ts", None))
            and getattr(message, "role", None) in ("user", "assistant")
            and isinstance(getattr(message, "text", None), str)
        ):
            accepted.append(message)
    accepted.sort(key=lambda item: item.msg_id)
    result = []
    seen: set[int] = set()
    for message in accepted:
        if message.msg_id in seen:
            continue
        seen.add(message.msg_id)
        result.append(message)
    return tuple(result)


def substantive_length(text: object) -> int:
    """计算字母、数字及 CJK 等实义字符；忽略空白、标点与 emoji。"""
    if not isinstance(text, str):
        return 0
    # 第一类 Unicode category：L=letter、N=number。其它文字符号不单独构成反刍锚点。
    return sum(1 for char in text if char.isalnum())


def _last_complete_exchange(messages: tuple[_Message, ...]) -> tuple[int, bool]:
    """返回最后一条助手消息后的边界，以及是否存在 user → assistant 的完整次序。"""
    stop = 0
    pending_user = False
    complete = False
    for index, message in enumerate(messages):
        if message.role == "user":
            pending_user = True
        else:
            if pending_user:
                complete = True
            stop = index + 1
    return stop, complete


def select_batch(
    messages: Iterable[_Message] | None,
    *,
    cursor: int,
    min_substantive_chars: int = MIN_SUBSTANTIVE_CHARS,
) -> DigestBatch | None:
    """仅切出水位后的新增完整双边片段；无实质新增时 ``None``。

    不按日历日或本地午夜硬切，因此跨凌晨与停服后可见的新增消息都不会漏在水位前。
    ``end_id`` 始终是本次真正消费的最后一条消息，而不是窗口最大 ID；未回应的尾部不会
    被意外吞掉。重复/乱序条目按 ``msg_id`` 稳定去重排序。
    """
    if not _is_int(cursor) or cursor < 0:
        return None
    if not _is_int(min_substantive_chars) or not 1 <= min_substantive_chars <= 10000:
        return None
    fresh = tuple(message for message in _ordered(messages) if message.msg_id > cursor)
    if not fresh:
        return None
    stop, complete = _last_complete_exchange(fresh)
    if not complete or not stop:
        return None
    new = fresh[:stop]
    if sum(substantive_length(message.text) for message in new) < min_substantive_chars:
        return None
    return DigestBatch(new=new, start_id=cursor, end_id=new[-1].msg_id)
