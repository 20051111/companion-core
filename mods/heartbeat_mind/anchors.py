"""Detect pending topics and explicit local-time mentions without inference."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal, Sequence
from zoneinfo import ZoneInfo

OUTBOUND_PREFIX = "[heartbeat]"


@dataclass(frozen=True, slots=True)
class Parameters:
    scan_interval_sec: int = 1800
    recent_n: int = 8
    silence_threshold_sec: int = 1800
    stale_threshold_sec: int = 6 * 3600
    min_outbound_gap_sec: int = 6 * 3600
    max_text_chars: int = 200
    excerpt_chars: int = 40
    time_mention_keywords: tuple[str, ...] = ("明天", "今晚", "明早", "晚上", "下午", "中午", "早上")
    time_mention_max_age_sec: int = 12 * 3600


@dataclass(frozen=True, slots=True)
class Message:
    msg_id: int
    ts: int
    role: Literal["user", "assistant"]
    text: str


@dataclass(frozen=True, slots=True)
class Anchor:
    anchor_id: str
    kind: Literal["open_topic", "time_mention"]
    msg_id: int
    ts: int
    silence_sec: int
    excerpt: str
    keyword: str = ""
    wake_at: int | None = None


_ROUGH = {"明天": (1, 10), "今晚": (0, 20), "明早": (1, 8), "后天": (2, 10)}
_PERIODS = {"今晚", "晚上", "下午", "中午", "早上", "明早"}
# Only bridge a short, single clause; the first number must be an hour.
_CLOCK = re.compile(r"(?P<bridge>[^0-9０-９，。！？；、：,.!?;:\r\n]{0,24}?)(?P<hour>[0-9]{1,2})\s*点(?P<half>半)?")
# Reject recognizable credential forms before clipping a quote or recording it.
_CREDENTIAL = re.compile(
    r"sk-[A-Za-z0-9]|AIza[0-9A-Za-z_-]|Bearer\s|ghp_[A-Za-z0-9]|github_pat_|base64,"
    r"|(?:api[_ -]?key|token|secret|password|密钥|密码)\s*[:：=]",
    re.IGNORECASE,
)


def _excerpt(text: str, params: Parameters) -> str:
    if _CREDENTIAL.search(text):
        return ""
    return " ".join(text.split())[:max(0, min(params.excerpt_chars, 40))]


def _local_time(keyword: str, tail: str, mentioned: datetime) -> datetime | None:
    offset, hour = _ROUGH.get(keyword, (0, 0))
    minute = 0
    match = _CLOCK.match(tail)
    if match is not None:
        bridge = match["bridge"]
        # Do not associate a further date, e.g. “今晚说明天 8 点的安排”.
        date_terms = (*_ROUGH, "今天", "前天", "次日", "下周", "下个月")
        if any(term in bridge for term in date_terms):
            return None
        period = next((term for term in sorted(_PERIODS) if term in bridge), keyword)
        hour = int(match["hour"])
        if not 0 <= hour <= 23 or (hour == 0 and period in {"今晚", "晚上", "下午", "中午"}):
            return None
        if period in {"今晚", "晚上", "下午"} and 1 <= hour < 12:
            hour += 12
        elif period == "中午" and 1 <= hour <= 2:
            hour += 12
        if period in {"明早", "早上"} and hour >= 12:
            return None
        minute = 30 if match["half"] else 0
    elif keyword not in _ROUGH or re.match(r"\s*[0-9０-９]", tail):
        return None
    return (mentioned + timedelta(days=offset)).replace(hour=hour, minute=minute, second=0, microsecond=0)


def _time_anchors(msg: Message, now: int, tz: ZoneInfo, keywords: re.Pattern[str], params: Parameters) -> list[Anchor]:
    silence = now - msg.ts
    if not 0 <= silence < params.stale_threshold_sec:
        return []
    try:
        mentioned = datetime.fromtimestamp(msg.ts, tz=tz)
    except (OverflowError, OSError, ValueError):
        return []
    found: dict[str, Anchor] = {}
    end = 0
    for match in keywords.finditer(msg.text):
        if match.start() < end:
            continue
        keyword = match[0]
        tail = msg.text[match.end():]
        # Treat “明天下午 3 点” as a single next-day mention; do not also
        # scan its afternoon qualifier as a separate, same-day reminder.
        qualifier = re.match(r"\s*(中午|下午|晚上|早上)", tail) if keyword in {"明天", "后天"} else None
        end = match.end() + (qualifier.end() if qualifier else 0)
        wake = _local_time(keyword, tail, mentioned)
        if wake is None:
            continue
        wake_at = int(wake.timestamp())
        if now >= wake_at and wake_at - msg.ts < params.time_mention_max_age_sec:
            found.setdefault(keyword, Anchor(
                f"time:{msg.msg_id}:{keyword}", "time_mention", msg.msg_id, msg.ts,
                silence, _excerpt(msg.text, params), keyword, wake_at,
            ))
    return list(found.values())


def scan_anchors(messages: Sequence[Message], now: int, tz: ZoneInfo, params: Parameters) -> tuple[Anchor, ...]:
    """Return due anchors in priority order, so the caller can skip sent IDs."""
    if not messages or params.recent_n < 1:
        return ()
    ordered = sorted(messages, key=lambda msg: msg.msg_id)
    last = ordered[-1]
    users = [msg for msg in ordered if msg.role == "user" and not msg.text.startswith(OUTBOUND_PREFIX)]
    anchors: list[Anchor] = []
    silence = now - last.ts
    if users and last is users[-1] and params.silence_threshold_sec <= silence < params.stale_threshold_sec:
        anchors.append(Anchor(f"open:{last.msg_id}", "open_topic", last.msg_id, last.ts,
                              silence, _excerpt(last.text, params)))
    terms = sorted({*params.time_mention_keywords, "后天"} - {""}, key=lambda term: (-len(term), term))
    keywords = re.compile("|".join(map(re.escape, terms)))
    for msg in reversed(users[-params.recent_n:]):
        anchors.extend(_time_anchors(msg, now, tz, keywords, params))
    return tuple(anchors)
