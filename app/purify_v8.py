"""Opt-in agy v8 material and all-or-nothing validation; no persistence here."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from app.hard_facts import HardFact
from app.profile_writer import ProfileDelta, _batch as _profile_batch
from app.prompts import PURIFY_V8_ENABLED, validate_purify_v8_batch

C7_ENABLED = PURIFY_V8_ENABLED
ACTIVE_LIMIT = 50


def v8_enabled(config: Any) -> bool:
    """v8 三项分流契约是否生效。

    agy CLI 与 OpenAI 兼容通道是**等价的提纯后端**（2026-12-22 用户拍板）：两者都提供 v8
    所需的结构化输出硬约束——agy 走 json_schema 任务卡，API 通道走
    ``_StructuredBackgroundClient``（提示词内嵌同一份 JSON Schema + 严格 JSON 解析 + 结果槽类型校验）。
    API 通道反而是更标准的后台提纯方式，因此不再按后端种类区分。
    """
    backend = getattr(config, 'purify_backend', None)
    return (getattr(config, 'c7_enabled', C7_ENABLED) is True
            and getattr(backend, 'kind', None) in ('agy_cli', 'openai'))


@dataclass(frozen=True)
class V8Context:
    text: str
    active_ids: frozenset[str]


def render_context(active: Iterable[HardFact], *, now: datetime, limit: int = ACTIVE_LIMIT) -> V8Context:
    """Keep the ID allowlist tied to the exact snapshot shown to the model."""
    if now.utcoffset() is None or type(limit) is not int or limit < 0:
        raise ValueError('expected local aware datetime and non-negative limit')

    def local(epoch: int | None) -> str | None:
        return None if epoch is None else datetime.fromtimestamp(epoch, now.tzinfo).isoformat()

    rows = []
    for fact in active:
        if len(rows) >= min(limit, ACTIVE_LIMIT):
            break
        if fact.status == 'active':
            rows.append(dict(fact_id=fact.fact_id, kind=fact.kind, text=fact.text,
                             target_time=local(fact.target_time), valid_until=local(fact.valid_until)))
    weekday = '一二三四五六日'[now.weekday()]
    text = (f'当前本地时间：{now.isoformat(timespec="seconds")} 星期{weekday}\n'
            f'现有 active 硬事实：{json.dumps(rows, ensure_ascii=False)}')
    return V8Context(text, frozenset(row['fact_id'] for row in rows))


@dataclass
class V8Batch:
    hard_facts: list[dict[str, Any]]  # pop action from a copy; remaining kwargs go to HardFactStore
    profiles: list[ProfileDelta]
    episodes: list[dict[str, Any]]

    @property
    def counts(self) -> dict[str, int]:
        return dict(hard_fact=len(self.hard_facts), profile=len(self.profiles), episode=len(self.episodes))


def _epoch(value: str | None) -> int | None:
    # The wire validator already requires an explicit offset or Z.
    return None if value is None else int(datetime.fromisoformat(value).timestamp())


def parse_batch(
    items: list, *, active_ids: frozenset[str], source_msg_ids: Sequence[int],
    validate_episode: Callable[[dict], dict],
) -> V8Batch:
    """Validate the unwrapped facts list. The legacy callback normalizes one episode.

    Routes may coexist in one batch: hard_fact, profile and episode items are dispatched to
    their own tables in a single transaction. The wire validator already rejects any single
    item that matches two route rules, so no batch-level mutual exclusion is applied here.
    """
    checked = validate_purify_v8_batch({'facts': items}, active_fact_ids=active_ids)
    hard, profiles, episodes = [], [], []
    source_ids = tuple(source_msg_ids)
    for item in checked:
        route = item.pop('route')
        if route == 'hard_fact':
            if item['action'] == 'upsert':
                if not source_ids or any(type(mid) is not int for mid in source_ids):
                    raise ValueError('caller must supply integer source_msg_ids')
                item.setdefault('fact_id', None)
                item['text'] = item['text'].strip()
                item['source_msg_ids'] = source_ids
                for key in ('target_time', 'valid_until'):
                    item[key] = _epoch(item.get(key))
            hard.append(item)
        elif route == 'profile':
            profiles.append(ProfileDelta(**item))
        elif route == 'episode':
            episodes.append(validate_episode(item))
        else:
            raise ValueError('invalid route')
    normalized = [delta for group in _profile_batch(profiles).values() for delta in group]
    return V8Batch(hard, normalized, episodes)
