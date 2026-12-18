"""C7d 只读事实筛选与本地送达账本。调用方串行扫描，仅在宿主确认送达后登记。"""
from __future__ import annotations

import json
import logging
import math
from collections.abc import Mapping
from dataclasses import asdict, dataclass, replace
from pathlib import Path

_log = logging.getLogger(__name__)
FACTS_KEY = 'c7.upcoming_facts'


def _text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _time(value: object) -> bool:
    return type(value) in (int, float) and 0 <= value < math.inf


@dataclass(frozen=True, slots=True)
class ReminderCandidate:
    fact_id: str
    text: str
    target_time: float
    followup: bool = False


@dataclass(frozen=True, slots=True)
class Delivery:
    text: str
    target_time: float
    reminded_at: float
    followed_up_at: float | None = None

    def __post_init__(self) -> None:
        if not (_text(self.text) and _time(self.target_time) and _time(self.reminded_at)):
            raise ValueError('提醒快照无效')
        if self.followed_up_at is not None and not _time(self.followed_up_at):
            raise ValueError('跟进时间无效')


def select_candidates(
    facts: tuple[Mapping[str, object], ...], *, now: float, window_hours: float = 24,
    deliveries: Mapping[str, Delivery] | None = None, followup_enabled: bool = False,
    followup_cooldown_hours: float = 24,
) -> tuple[ReminderCandidate, ...]:
    """未来窗口含两端。宿主只列近期事实，过期项可从送达快照跟进，但空视图始终静默。"""
    if not isinstance(facts, tuple) or not facts or not _time(now) or not _time(window_hours):
        return ()
    deliveries = deliveries or {}
    blocked = set()
    pending = {}
    has_valid_fact = False
    for row in facts:
        if not isinstance(row, Mapping):
            continue
        key = row.get('fact_id')
        if not _text(key):
            continue
        reminded = row.get('reminded')
        if row.get('status') != 'active' or type(reminded) is not int or reminded != 0:
            blocked.add(key)
            continue
        text, target = row.get('text'), row.get('target_time')
        if not _text(text) or not _time(target):
            continue
        has_valid_fact = True
        if key in deliveries:
            # 同一 ID 若已改期，不拿旧日程快照跟进。
            if target != deliveries[key].target_time:
                blocked.add(key)
            continue
        if now <= target <= now + window_hours * 3600:
            if key not in pending or target < pending[key].target_time:
                pending[key] = ReminderCandidate(key, text, target)

    if followup_enabled and has_valid_fact and _time(followup_cooldown_hours):
        for key, sent in deliveries.items():
            if (sent.followed_up_at is None and sent.target_time < now
                    and now - max(sent.target_time, sent.reminded_at) >= followup_cooldown_hours * 3600):
                pending[key] = ReminderCandidate(key, sent.text, sent.target_time, followup=True)
    return tuple(sorted((item for key, item in pending.items() if key not in blocked),
                        key=lambda item: item.target_time))


class ReminderLedger:
    """每个 fact_id 保存首次送达快照及可选跟进时间。账本不可读时禁止生成候选。"""

    def __init__(self, data_dir: Path):
        self.path = Path(data_dir) / 'reminders.json'
        self._records: dict[str, Delivery] = {}
        self.load()

    def load(self) -> bool:
        self.available = False
        try:
            raw = json.loads(self.path.read_text(encoding='utf-8'))
            if not isinstance(raw, dict) or not all(_text(key) for key in raw):
                raise ValueError('提醒账本格式无效')
            self._records = {key: Delivery(**item) for key, item in raw.items()}
        except FileNotFoundError:
            self._records = {}
        except (OSError, ValueError, TypeError):
            _log.exception('读取 mind_spark 提醒账本失败：%s', self.path)
            return False
        self.available = True
        return True

    def get(self, fact_id: str) -> Delivery | None:
        return self._records.get(fact_id)

    def candidates(self, facts: tuple[Mapping[str, object], ...], *, now: float,
                   window_hours: float = 24, followup_enabled: bool = False,
                   followup_cooldown_hours: float = 24) -> tuple[ReminderCandidate, ...]:
        if not self.available:
            return ()
        return select_candidates(facts, now=now, window_hours=window_hours, deliveries=self._records,
                                 followup_enabled=followup_enabled,
                                 followup_cooldown_hours=followup_cooldown_hours)

    def record_success(self, candidate: ReminderCandidate, now: float) -> bool:
        """重复确认不改变原始送达时间；写失败仍保留进程内去重。"""
        key = candidate.fact_id
        if not self.available or not _text(key) or not _time(now):
            return False
        previous = self.get(key)
        if candidate.followup:
            if previous is None or previous.followed_up_at is not None or now <= previous.target_time:
                return False
            self._records[key] = replace(previous, followed_up_at=now)
        else:
            if previous is not None or not _text(candidate.text) or not _time(candidate.target_time):
                return False
            self._records[key] = Delivery(candidate.text, candidate.target_time, now)
        return self._save(self._records)

    def reset(self) -> bool:
        if not self._save({}):
            return False
        self._records.clear()
        self.available = True
        return True

    def _save(self, records: dict[str, Delivery]) -> bool:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temp = self.path.with_suffix('.tmp')
            payload = {key: asdict(item) for key, item in records.items()}
            temp.write_text(json.dumps(payload, ensure_ascii=False, allow_nan=False), encoding='utf-8')
            temp.replace(self.path)
            return True
        except (OSError, ValueError, TypeError):
            _log.exception('保存 mind_spark 提醒账本失败：%s', self.path)
            return False
