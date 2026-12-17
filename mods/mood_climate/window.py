"""Deterministic evaluation slicing for ``mood_climate`` (DESIGN.md §3.2).

Pure function module: no file IO, no host handles, no model calls, no logging, no threads and no
timers. ``select_batch`` only reads the immutable snapshot the caller already took from the host
read-only view (``host.active_window()``, i.e. ``RawMessage(msg_id, ts, role, text, media_refs)``);
it never mutates the input and never advances the watermark itself — the caller decides whether to
persist ``end_id``.

Known limitation (deferred by L1): history outside the active window cannot be re-read, so the
cursor only covers messages present in the snapshot and ``context`` may be empty or partial.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Protocol

from .climate import is_unix_time

__all__ = (
    "CONTEXT_TURNS", "THIN_TEXT_CHARS", "EvaluationBatch", "select_batch",
)

# 只读前情最多回看的完整轮数（一轮 = 连续 user 消息及其后的一组 assistant 回复）。
CONTEXT_TURNS = 3
# 单轮一问一答且总字数低于该阈值时视为“明显单薄的极短事务性交互”，暂缓评估（不丢弃）。
THIN_TEXT_CHARS = 60

_ROLES = ("user", "assistant")


class _Message(Protocol):
    """Structural view of the host ``RawMessage``; this module never imports ``app``."""

    msg_id: int
    ts: int
    role: str
    text: str


@dataclass(frozen=True, slots=True)
class EvaluationBatch:
    """One evaluation slice: read-only preamble, newly consumed bilateral segment, watermark."""

    context: tuple
    new: tuple
    end_id: int


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _ordered(messages: Iterable[_Message] | None) -> tuple[_Message, ...]:
    """Stable sort by ``msg_id`` plus de-duplication; unusable entries are skipped."""
    try:
        candidates = list(messages) if messages is not None else []
    except TypeError:
        return ()
    accepted = [
        message for message in candidates
        if _is_int(getattr(message, "msg_id", None))
        and _is_int(getattr(message, "ts", None))
        and getattr(message, "role", None) in _ROLES
        and isinstance(getattr(message, "text", None), str)
    ]
    accepted.sort(key=lambda message: message.msg_id)  # stable: 相同 msg_id 保留首次出现
    unique: list[_Message] = []
    seen: set[int] = set()
    for message in accepted:
        if message.msg_id in seen:
            continue
        seen.add(message.msg_id)
        unique.append(message)
    return tuple(unique)


def _complete_turns(messages: tuple[_Message, ...]) -> tuple[list[int], int]:
    """返回已获回复的各组 user 起点，以及最后一条回复之后的切片边界。"""
    starts: list[int] = []
    pending = None
    stop = 0
    for index, message in enumerate(messages):
        if message.role == "user":
            if pending is None:
                pending = index
        else:
            if pending is not None:
                starts.append(pending)
                pending = None
            stop = index + 1
    return starts, stop


def _context(before: tuple[_Message, ...]) -> tuple[_Message, ...]:
    starts, stop = _complete_turns(before)
    if not starts:
        return ()
    return before[starts[max(0, len(starts) - CONTEXT_TURNS)]:stop]


def select_batch(
    messages: Iterable[_Message] | None,
    *,
    cursor: int,
    now: float,
    last_eval_at: float = 0,
    cooldown_seconds: int = 900,
    long_chat_seconds: int = 3600,
    min_turns: int = 8,
    force: bool = False,
) -> EvaluationBatch | None:
    """Cut one evaluation batch, or ``None`` when there is nothing (yet) worth evaluating.

    - ``new`` only holds messages after ``cursor`` up to the last assistant reply; a trailing user
      message without a reply stays for the next round, and the slice must contain both roles.
    - ``end_id`` is exactly the ``msg_id`` of the last consumed message.
    - Normal trigger: quiet for ``cooldown_seconds`` since the newest interaction.
    - Long-chat fallback: only when the new slice holds at least ``min_turns`` complete turns and
      ``long_chat_seconds`` elapsed since ``last_eval_at`` (first long chat anchors on the first new
      message's ``ts``).
    - Thin single-turn transactional exchanges are deferred, never dropped.
    - ``force`` skips the waiting and thin-interaction throttling only; it never bypasses the
      cursor or the bilateral requirement.
    """
    if not _is_int(cursor) or not is_unix_time(now) or not is_unix_time(last_eval_at):
        return None
    ordered = _ordered(messages)
    if not ordered:
        return None
    before = tuple(message for message in ordered if message.msg_id <= cursor)
    after = tuple(message for message in ordered if message.msg_id > cursor)

    starts, stop = _complete_turns(after)
    turns = len(starts)
    if not turns:
        return None
    new = after[:stop]

    if not force:
        last_activity = max(message.ts for message in ordered)
        if now - last_activity < cooldown_seconds:
            anchor = last_eval_at if last_eval_at > 0 else new[0].ts
            if turns < min_turns or now - anchor < long_chat_seconds:
                return None
        if turns <= 1 and sum(len(message.text) for message in new) < THIN_TEXT_CHARS:
            return None

    return EvaluationBatch(context=_context(before), new=new, end_id=new[-1].msg_id)
