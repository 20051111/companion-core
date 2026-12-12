"""Validation and state transitions for the heartbeat idea pool."""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, replace
from typing import Literal

from .anchors import _CREDENTIAL

# Mirrors the credential prefixes in app.mod_host._SECRET; keep in sync.
_HOST_SECRET = re.compile(
    r"sk-[A-Za-z0-9]|AIza[0-9A-Za-z_-]|Bearer |ghp_[A-Za-z0-9]|github_pat_|base64,",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class Idea:
    idea_id: str
    direction: str
    text: str
    score: int
    reason: str
    anchor_msg_id: int
    state: Literal["shelved", "sent", "expired"]
    created_at: int
    sent_at: int | None


def has_credential(text: str) -> bool:
    return _CREDENTIAL.search(text) is not None or _HOST_SECRET.search(text) is not None


def _nonempty(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _valid_score(score: object) -> bool:
    return type(score) is int and 0 <= score <= 10


def from_model(row: object, *, now: int, day: str, max_text_chars: int) -> Idea | None:
    if not isinstance(row, dict):
        return None
    direction, text, reason = row.get("direction"), row.get("text"), row.get("reason")
    score, anchor = row.get("score"), row.get("anchor_msg_id")
    if (not _valid_score(score) or type(anchor) is not int
            or not all(map(_nonempty, (direction, text, reason)))
            or any(char in text for char in "()（）*") or has_credential(text)):
        return None
    direction, text, reason = direction.strip()[:20].rstrip(), text.strip()[:max_text_chars].rstrip(), reason.strip()[:60].rstrip()
    try:
        key = f"{direction}|{anchor}|{day}".encode()
        text.encode()
        reason.encode()
    except UnicodeError:
        return None
    return Idea(hashlib.sha1(key).hexdigest()[:12], direction, text, score, reason, anchor, "shelved", now, None)


def from_record(row: object) -> Idea:
    """Decode one record or raise if the persisted pool is malformed."""
    if not isinstance(row, dict):
        raise ValueError("invalid idea record")
    idea = Idea(**row)
    identity = idea.idea_id
    if (not isinstance(identity, str) or len(identity) != 12 or any(c not in "0123456789abcdef" for c in identity)
            or not all(map(_nonempty, (idea.direction, idea.text, idea.reason)))
            or len(idea.direction) > 20 or len(idea.reason) > 60 or not _valid_score(idea.score)
            or type(idea.anchor_msg_id) is not int or type(idea.created_at) is not int
            or idea.state not in ("shelved", "sent", "expired")
            or (type(idea.sent_at) is not int if idea.state == "sent" else idea.sent_at is not None)):
        raise ValueError("invalid idea record")
    return idea


def expire(pool: dict[str, Idea], now: int, ttl: int) -> dict[str, Idea]:
    return {key: replace(idea, state="expired") if idea.state == "shelved" and now - idea.created_at > ttl
            else idea for key, idea in pool.items()}


def merge(pool: dict[str, Idea], drafts: dict[str, Idea]) -> None:
    for key, draft in drafts.items():
        old = pool.get(key)
        if old is None:
            pool[key] = draft
        elif old.state != "sent":
            pool[key] = replace(old, text=draft.text, score=draft.score, reason=draft.reason)


def trim(pool: dict[str, Idea], limit: int) -> None:
    overflow = len(pool) - limit
    if overflow <= 0:
        return
    victims = sorted((idea for idea in pool.values() if idea.state != "sent"),
                     key=lambda idea: (idea.state != "expired", idea.created_at))
    for idea in victims[:overflow]:
        del pool[idea.idea_id]
