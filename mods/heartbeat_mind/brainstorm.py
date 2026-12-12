"""Request and validate one structured batch, without mutating the pool."""
from __future__ import annotations

import json
from typing import Protocol

from .ideas import Idea, from_model
from .prompting import IDEA_SYSTEM_INSTRUCTION


class BackgroundClient(Protocol):
    def chat(self, *, system_instruction: str, history: list[dict], user_text: str) -> str: ...


def _parse_ideas(raw: str) -> list:
    payload = json.loads(raw)
    if isinstance(payload, dict):
        payload = payload.get("ideas")
    if not isinstance(payload, list):
        raise ValueError("ideas must be an array")
    return payload


def brainstorm(client: BackgroundClient, material: str, *, now: int, day: str,
               max_text_chars: int) -> tuple[dict[str, Idea], int, str | None]:
    try:
        raw = client.chat(system_instruction=IDEA_SYSTEM_INSTRUCTION, history=[], user_text=material)
    except Exception:
        return {}, 0, "client_error"
    try:
        rows = _parse_ideas(raw)
    except Exception:
        return {}, 0, "bad_json"

    drafts = {}
    rejected = 0
    for row in rows:
        idea = from_model(row, now=now, day=day, max_text_chars=max_text_chars)
        if idea is None:
            rejected += 1
        else:
            drafts[idea.idea_id] = idea
    return drafts, rejected, None
