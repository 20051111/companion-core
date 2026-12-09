"""Build the static prompt head and dynamic XML conversation tail."""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.rawlog import RawLog
from app.retrieval import Retriever
from app.store import Store

if TYPE_CHECKING:
    from app.rawlog import RawMessage

logger = logging.getLogger(__name__)


class ContextBuildError(Exception):
    """Raised when the static prompt files or dynamic context are invalid."""


def xml_escape(text: str) -> str:
    """Escape text for insertion into an XML text node."""
    if not isinstance(text, str):
        raise TypeError("text must be a string")
    return escape(text)


@lru_cache(maxsize=16)
def _get_zone(timezone_name: str) -> ZoneInfo:
    try:
        return ZoneInfo(timezone_name)
    except (KeyError, ZoneInfoNotFoundError, ValueError) as exc:
        raise ContextBuildError(f"invalid timezone: {timezone_name!r}") from exc


def format_local_time(ts: int, timezone_name: str) -> str:
    """Format a UTC Unix timestamp in the requested IANA local timezone."""
    if isinstance(ts, bool) or not isinstance(ts, int):
        raise ContextBuildError("timestamp must be an integer")
    if not isinstance(timezone_name, str) or not timezone_name:
        raise ContextBuildError("timezone name must be a non-empty string")
    try:
        local = datetime.fromtimestamp(ts, _get_zone(timezone_name))
    except (OverflowError, OSError, ValueError) as exc:
        raise ContextBuildError(f"invalid timestamp: {ts!r}") from exc
    weekday = ("一", "二", "三", "四", "五", "六", "日")[local.weekday()]
    return f"{local:%Y-%m-%d %H:%M:%S} 星期{weekday}"


def build_system_instruction(soul_text: str, user_profile_text: str) -> str:
    """Build the immutable prompt-cache head from the two profile documents."""
    return (
        f"<soul>\n{xml_escape(soul_text)}\n</soul>\n"
        f"<user_profile>\n{xml_escape(user_profile_text)}\n</user_profile>"
    )


from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class BuiltContext:
    system_instruction: str
    history: list[dict]
    user_text: str
    recalled_ids: tuple[str, ...]
    cursor: int
    window_msg_ids: tuple[int, ...]


class ContextBuilder:
    def __init__(
        self,
        *,
        raw_log: RawLog,
        store: Store,
        retriever: Retriever,
        memory_dir: str | Path,
        timezone_name: str,
        clock: Callable[[], int],
    ) -> None:
        self._raw_log = raw_log
        self._store = store
        self._retriever = retriever
        self._memory_dir = Path(memory_dir)
        self._timezone_name = timezone_name
        self._clock = clock
        try:
            soul = (self._memory_dir / "SOUL.md").read_text(encoding="utf-8")
            profile = (self._memory_dir / "USER.md").read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            raise ContextBuildError(f"cannot read prompt profile: {exc}") from exc
        self._system_instruction = build_system_instruction(soul, profile)

    @property
    def system_instruction(self) -> str:
        return self._system_instruction

    @staticmethod
    def _history(window: list[RawMessage]) -> tuple[list[dict], str | None]:
        if window and window[-1].role == "user":
            messages = window[:-1]
            final_user_text = window[-1].text
        else:
            messages = window
            final_user_text = None
        return ([{"role": message.role, "text": message.text} for message in messages], final_user_text)

    def build(
        self, user_text: str, *, mark_accessed: bool = True, last_msg_id: int | None = None,
    ) -> BuiltContext:
        if not isinstance(user_text, str):
            raise ContextBuildError("user_text must be a string")
        now = self._clock()
        cursor = self._store.get_active_cursor()
        window = self._raw_log.active_window(cursor)
        if last_msg_id is not None:
            window = [message for message in window if message.msg_id <= last_msg_id]
        hits = self._retriever.search(user_text, mark_accessed=mark_accessed)

        if hits:
            recalled = "<recalled_memories>\n" + "".join(
                f"- {xml_escape(hit.memory.fact_text)}\n" for hit in hits
            ) + "</recalled_memories>"
        else:
            recalled = "<recalled_memories></recalled_memories>"
        turn_context = (
            "<turn_context>\n"
            f"当前时间：{format_local_time(now, self._timezone_name)}\n"
            "</turn_context>"
        )

        history, window_user_text = self._history(window)
        final_user_text = user_text if window_user_text is None else window_user_text
        assembled_user_text = (
            f"{recalled}\n{turn_context}\n{xml_escape(final_user_text)}"
        )
        return BuiltContext(
            system_instruction=self._system_instruction,
            history=history,
            user_text=assembled_user_text,
            recalled_ids=tuple(hit.memory.id for hit in hits),
            cursor=cursor,
            window_msg_ids=tuple(message.msg_id for message in window),
        )
