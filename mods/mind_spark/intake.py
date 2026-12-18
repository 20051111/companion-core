"""统一外部引信入口。调用方串行操作；仅显式消耗时更新持久态冷却。"""
from __future__ import annotations

from dataclasses import dataclass
from math import isfinite

from .params import Params
from .state import SparkState

SIGNAL_NAME = 'spark_signal'


@dataclass(frozen=True, slots=True)
class SparkSignal:
    source: str
    fact: str
    cooldown_label: str
    generated_at: float
    expires_at: float
    kind: str = ''
    scene: str = ''

    @property
    def ttl_seconds(self) -> float:
        return self.expires_at - self.generated_at

    def valid_at(self, now: float) -> bool:
        return self.generated_at <= now < self.expires_at


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ''


def _seconds(value: object) -> bool:
    return type(value) in (int, float) and isfinite(value) and value >= 0


def parse_signal(payload: object, now: float) -> SparkSignal | None:
    """宿主事件名由调用方匹配。只取事实字段；两个截止条件并存时取较早者。"""
    if not isinstance(payload, dict) or payload.get('signal', SIGNAL_NAME) != SIGNAL_NAME:
        return None
    source = _text(payload.get('source'))
    fact = _text(payload.get('fact'))
    label = _text(payload.get('cooldown_label'))
    start = payload.get('generated_at')
    end = payload.get('expires_at')
    ttl = payload.get('ttl_seconds')
    if not (source and fact and label and _seconds(start)):
        return None
    if end is not None and not _seconds(end):
        return None
    if ttl is not None:
        if not _seconds(ttl) or ttl == 0:
            return None
        end = start + ttl if end is None else min(end, start + ttl)
    if not _seconds(end):
        return None
    signal = SparkSignal(source, fact, label, start, end,
                         _text(payload.get('kind')), _text(payload.get('scene')))
    return signal if signal.valid_at(now) else None


class SignalInbox:
    """按同类标签排队，重复投递不续期。仅存内存，不保留任何待发稿。"""

    def __init__(self, limit: int = 32) -> None:
        if limit < 1:
            raise ValueError('引信容量必须为正')
        self.limit = limit
        self._items: dict[str, SparkSignal] = {}

    def prune(self, state: SparkState, now: float) -> None:
        self._items = {
            label: item for label, item in self._items.items()
            if item.valid_at(now) and state.cooldowns.get(label, 0) <= now
        }

    def receive(self, payload: object, state: SparkState, now: float) -> bool:
        self.prune(state, now)
        signal = parse_signal(payload, now)
        if signal is None:
            return False
        label = signal.cooldown_label
        if label in self._items or state.cooldowns.get(label, 0) > now:
            return False
        if len(self._items) >= self.limit:
            del self._items[next(iter(self._items))]
        self._items[label] = signal
        return True

    def pending(self, state: SparkState, now: float) -> tuple[SparkSignal, ...]:
        """可评估快照，不代表允许发送；熔断期间只清理，不交付。"""
        self.prune(state, now)
        return () if state.awaiting_reply else tuple(self._items.values())

    def discard(self, signal: SparkSignal) -> bool:
        """放弃本条，不产生冷却，也不误删同标签的后续引信。"""
        if self._items.get(signal.cooldown_label) != signal:
            return False
        del self._items[signal.cooldown_label]
        return True

    def consume(self, signal: SparkSignal, state: SparkState, params: Params, now: float) -> bool:
        """由运行时明确确认消耗；仅此处起算同类冷却。"""
        self.prune(state, now)
        if not self.discard(signal):
            return False
        state.cooldowns[signal.cooldown_label] = now + params.signal_cooldown_hours * 3600
        return True
