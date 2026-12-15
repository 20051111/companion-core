"""Build the static prompt head and dynamic XML conversation tail."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.media import HISTORY_MEDIA_PLACEHOLDER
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


def _local_datetime(ts: int, timezone_name: str) -> datetime:
    try:
        return datetime.fromtimestamp(ts, _get_zone(timezone_name))
    except (OverflowError, OSError, ValueError) as exc:
        raise ContextBuildError(f"invalid timestamp: {ts!r}") from exc


def format_local_time(ts: int, timezone_name: str) -> str:
    """Format a UTC Unix timestamp in the requested IANA local timezone."""
    if isinstance(ts, bool) or not isinstance(ts, int):
        raise ContextBuildError("timestamp must be an integer")
    if not isinstance(timezone_name, str) or not timezone_name:
        raise ContextBuildError("timezone name must be a non-empty string")
    local = _local_datetime(ts, timezone_name)
    weekday = ("一", "二", "三", "四", "五", "六", "日")[local.weekday()]
    return f"{local:%Y-%m-%d %H:%M:%S} 星期{weekday}"


BUBBLE_CONTRACT = (
    "\n\n<output_contract>\n"
    "真正说出口的每条消息，各自独立包在 <bubble>...</bubble> 标签内。"
    "标签之外的任何文字都是内部草稿，不会被发送。\n"
    "</output_contract>"
)


def build_system_instruction(soul_text: str, user_profile_text: str, *, bubble_contract: bool = False) -> str:
    """Build the immutable prompt-cache head from the two profile documents.

    Both documents are trusted static files owned by the user, so they are spliced
    verbatim: ``SOUL.md`` and ``USER.md`` may legitimately contain XML tags such as
    ``<protocol>`` or ``<examples>``, which must reach the model unescaped.

    ``bubble_contract`` appends the B6 output contract. It is static text (no timestamp,
    no dynamic state), so the prompt-cache head stays stable; with the default ``False``
    the head is byte-identical to the pre-B6 build.
    """
    if not isinstance(soul_text, str) or not isinstance(user_profile_text, str):
        raise TypeError("profile texts must be strings")
    head = f"<soul>\n{soul_text}\n</soul>\n<user_profile>\n{user_profile_text}\n</user_profile>"
    return head + BUBBLE_CONTRACT if bubble_contract else head


# Silence longer than this between a user message and its predecessor is spelled out in the
# history (and between the previous message and *now* in <turn_context>), so the model can
# tell a closed topic from one still in progress. Module constant on purpose: not a config field.
_TIME_GAP_SECONDS = 20 * 60

_PACE_REMINDER = (
    "回复节奏：简短回应或收尾直接 1 条（不用 |||），日常 1~2 条为主，仅在需要展开或分步解释时才用 3 条。"
)


def format_gap(seconds: int) -> str:
    """Deterministically describe a silence length as ``N 分钟`` / ``X 小时 Y 分钟``."""
    minutes = (seconds + 30) // 60
    if minutes < 120:
        return f"{minutes} 分钟"
    hours, rest = divmod(minutes, 60)
    if rest == 60:  # Defensive carry; divmod currently guarantees rest < 60.
        hours, rest = hours + 1, 0
    return f"{hours} 小时 {rest} 分钟" if rest else f"{hours} 小时"


def format_history_stamp(ts: int, timezone_name: str) -> str:
    """Format a message timestamp as a compact ``MM-DD HH:MM`` local-time anchor."""
    return f"{_local_datetime(ts, timezone_name):%m-%d %H:%M}"


def _history_text(message: RawMessage, prev: RawMessage | None, timezone_name: str) -> str:
    """Render one history row; only *user* rows get an immutable time anchor.

    Assistant rows are returned byte-for-byte unchanged so the model never learns to open
    its own replies with a timestamp (self-regressive imitation). The silence marker only
    depends on the two stored timestamps, never on the current time, which keeps every
    history row stable across turns and therefore KV-cache friendly.
    """
    if message.role != "user":
        return message.text
    stamp = format_history_stamp(message.ts, timezone_name)
    if prev is not None and message.ts - prev.ts >= _TIME_GAP_SECONDS:
        return f"[{stamp} · 距上一条 {format_gap(message.ts - prev.ts)}] {message.text}"
    return f"[{stamp}] {message.text}"


_SUMMARY_INT_FIELDS = ("ts", "first_msg_id", "last_msg_id", "user_turns")
_SUMMARY_STR_FIELDS = ("text", "model")
_SUMMARY_FIELDS = {*_SUMMARY_INT_FIELDS, *_SUMMARY_STR_FIELDS}


def load_session_summaries(path: str | Path) -> list[dict]:
    """Read valid summary rows in file order, without changing the file."""
    summaries = []
    try:
        with Path(path).open(encoding="utf-8") as stream:
            for line_no, line in enumerate(stream, start=1):
                try:
                    row = json.loads(line)
                except (ValueError, RecursionError):
                    logger.warning("invalid session summary JSON at %s:%d", path, line_no)
                    continue
                if (
                    not isinstance(row, dict)
                    or row.keys() != _SUMMARY_FIELDS
                    or any(type(row[key]) is not int or row[key] <= 0 for key in _SUMMARY_INT_FIELDS)
                    or any(not isinstance(row[key], str) for key in _SUMMARY_STR_FIELDS)
                ):
                    logger.warning("invalid session summary fields at %s:%d", path, line_no)
                    continue
                summaries.append(row)
    except FileNotFoundError:
        return []
    except (OSError, UnicodeError) as exc:
        logger.warning("cannot read session summaries at %s: %s", path, exc)
        return []
    return summaries


def format_session_summaries(summaries: list[dict], timezone_name: str) -> str:
    """Render the dynamic summary block using only stored timestamps."""
    if not summaries:
        return ""
    zone = _get_zone(timezone_name)
    lines = ["<recent_sessions>"]
    for row in summaries:
        ts = row["ts"]
        if type(ts) is not int or ts <= 0:
            raise ContextBuildError(f"invalid timestamp: {ts!r}")
        try:
            local = datetime.fromtimestamp(ts, zone)
        except (OverflowError, OSError, ValueError) as exc:
            raise ContextBuildError(f"invalid timestamp: {ts!r}") from exc
        lines.append(f"- [{local:%Y-%m-%d %H:%M}] {xml_escape(row['text'])}")
    lines.append("</recent_sessions>\n")
    return "\n".join(lines)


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
        turn_diagnostics: bool = False,
        bubble_contract: bool = False,
        media_placeholder: bool = False,
    ) -> None:
        self._raw_log = raw_log
        self._store = store
        self._retriever = retriever
        self._memory_dir = Path(memory_dir)
        self._timezone_name = timezone_name
        self._clock = clock
        self._turn_diagnostics = turn_diagnostics
        # C2a: history media is only ever rendered as a placeholder, never re-sent. Off by default,
        # so the built prompt stays byte-identical to the pre-C2a build.
        self._media_placeholder = media_placeholder
        try:
            soul = (self._memory_dir / "SOUL.md").read_text(encoding="utf-8")
            profile = (self._memory_dir / "USER.md").read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            raise ContextBuildError(f"cannot read prompt profile: {exc}") from exc
        self._system_instruction = build_system_instruction(soul, profile, bubble_contract=bubble_contract)

    @property
    def system_instruction(self) -> str:
        return self._system_instruction

    @staticmethod
    def _previous_message(window: list[RawMessage]) -> RawMessage | None:
        """The row right before this turn's input: ``window[-2]`` if the window ends on a
        user row (that row *is* the input), otherwise ``window[-1]``. ``None`` when absent."""
        if not window:
            return None
        index = -2 if window[-1].role == "user" else -1
        return window[index] if len(window) >= -index else None

    def _history(
        self, window: list[RawMessage], turn_msg_ids: frozenset[int] = frozenset(),
        media_placeholder: bool | None = None,
    ) -> tuple[list[dict], str | None]:
        if window and window[-1].role == "user":
            messages = window[:-1]
            final_user_text = window[-1].text
            final_user_message = window[-1]
        else:
            messages = window
            final_user_text = None
            final_user_message = None
        placeholder = self._placeholder_for(media_placeholder)
        history = [
            {
                "role": message.role,
                "text": _history_text(message, window[index - 1] if index else None, self._timezone_name)
                + self._media_marker(message, turn_msg_ids, placeholder),
            }
            for index, message in enumerate(messages)
        ]
        if final_user_message is not None:
            final_user_text += self._media_marker(final_user_message, turn_msg_ids, placeholder)
        return (history, final_user_text)

    def _placeholder_for(self, override: bool | None = None) -> str | None:
        # Rows of the current batch (``turn_msg_ids``) are the live input and keep their own path;
        # every other user row with media, pending or historical, only gets the placeholder.
        # ``override`` lets the coordinator decide per turn (media live or not) without touching
        # the constructor switch; ``None`` keeps the constructor behaviour byte-for-byte.
        active = self._media_placeholder if override is None else bool(override)
        return HISTORY_MEDIA_PLACEHOLDER if active else None

    @staticmethod
    def _media_marker(message: RawMessage, turn_msg_ids: frozenset[int], placeholder: str | None) -> str:
        if placeholder is None or message.role != "user" or not message.media_refs or message.msg_id in turn_msg_ids:
            return ""
        return f" {placeholder}"

    def _turn_context(self, now: int, prev: RawMessage | None) -> str:
        lines = [f"当前时间：{format_local_time(now, self._timezone_name)}"]
        if prev is not None:
            prev_local = _local_datetime(prev.ts, self._timezone_name)
            now_local = _local_datetime(now, self._timezone_name)
            anchor = f"上一条消息：{prev_local:%m-%d %H:%M}"
            if prev.ts <= now and prev_local.year == now_local.year:
                days = (now_local.date() - prev_local.date()).days
                label = {0: "今天", 1: "昨天"}.get(days, f"{days} 天前")
                anchor += f"（{label}）"
            lines.append(anchor)
        if prev is not None and now - prev.ts >= _TIME_GAP_SECONDS:
            lines.append(f"距上一条消息：{format_gap(now - prev.ts)}")
        lines.append(_PACE_REMINDER)
        return "<turn_context>\n" + "\n".join(lines) + "\n</turn_context>"

    def build(
        self, user_text: str, *, mark_accessed: bool = True, last_msg_id: int | None = None,
        injected_blocks: tuple[str, ...] = (), turn_msg_ids: tuple[int, ...] = (),
        media_placeholder: bool | None = None, media_note: str = "",
    ) -> BuiltContext:
        if not isinstance(user_text, str):
            raise ContextBuildError("user_text must be a string")
        if not isinstance(media_note, str):
            raise ContextBuildError("media_note must be a string")
        now = self._clock()
        cursor = self._store.get_active_cursor()
        window = self._raw_log.active_window(cursor)
        if last_msg_id is not None:
            window = [message for message in window if message.msg_id <= last_msg_id]
        hits = self._retriever.search(user_text, mark_accessed=mark_accessed)

        recalled_lines = []
        glossary_lines = []
        for hit in hits:
            fact = xml_escape(hit.memory.fact_text)
            if hit.channel == "glossary":
                glossary_lines.append(f"- {fact}\n")
            else:
                prefix = "[邻居] " if hit.channel == "neighbor" else ""
                recalled_lines.append(f"- {prefix}{fact}\n")

        recalled_body = "\n" + "".join(recalled_lines) if recalled_lines else ""
        recalled = f"<recalled_memories>{recalled_body}</recalled_memories>"
        glossary_block = (
            "<glossary>\n" + "".join(glossary_lines) + "</glossary>\n" if glossary_lines else ""
        )
        recent_sessions = format_session_summaries(
            load_session_summaries(self._memory_dir / "session_summaries.jsonl"), self._timezone_name
        )
        prev = self._previous_message(window)
        turn_context = self._turn_context(now, prev)

        history, window_user_text = self._history(window, frozenset(turn_msg_ids), media_placeholder)
        final_user_text = user_text if window_user_text is None else window_user_text
        # C2b: a per-turn note about media that was degraded or stripped (e.g. audio that could
        # not be sent) must reach the model. It rides on the *request* text only: it is appended
        # after the final user text (both branches above) and escaped with it below, so it never
        # enters the static prompt-cache head, never enters a history row, and never rewrites
        # raw_logs (append-only). The default empty value keeps the built prompt byte-identical.
        if media_note:
            final_user_text = f"{final_user_text} {media_note}"
        injected = ""
        if injected_blocks:
            injected = "".join(
                f"<injected_blocks>\n{xml_escape(block)}\n</injected_blocks>\n"
                for block in injected_blocks
            )
        assembled_user_text = (
            f"{recalled}\n{glossary_block}{recent_sessions}{turn_context}\n{injected}{xml_escape(final_user_text)}"
        )
        context = BuiltContext(
            system_instruction=self._system_instruction,
            history=history,
            user_text=assembled_user_text,
            recalled_ids=tuple(hit.memory.id for hit in hits),
            cursor=cursor,
            window_msg_ids=tuple(message.msg_id for message in window),
        )
        if self._turn_diagnostics:
            logger.info(json.dumps({
                "window_first": window[0].msg_id if window else None,
                "window_last": window[-1].msg_id if window else None,
                "window_count": len(window),
                "cursor": cursor,
                "recalled_ids": list(context.recalled_ids),
                "gap_seconds": now - prev.ts if prev is not None else None,
            }))
        return context
