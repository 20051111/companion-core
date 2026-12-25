"""提醒清单。每个数据目录由宿主串行调用同一个 ReminderStore；写入成功后才发布不可变快照。"""
from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from datetime import date as Date, datetime, time as Time
from pathlib import Path

import yaml

from .params import atomic_write


def _day(value: str) -> None:
    if not isinstance(value, str) or Date.fromisoformat(value).isoformat() != value:
        raise ValueError('日期须为 YYYY-MM-DD')


def _text(value: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError('文本不能为空')


@dataclass(frozen=True, slots=True)
class Reminder:
    """本地 date 为单次到期日或周期起始日；weekly 的星期一为 0，星期日为 6。"""

    id: str
    text: str
    date: str
    time: str
    repeat: str = 'once'
    weekdays: tuple[int, ...] = ()
    keywords: tuple[str, ...] = ()
    paused: bool = False
    archived: bool = False
    last_handled: str | None = None
    last_result: str | None = None
    ignored_count: int = 0

    def __post_init__(self) -> None:
        _text(self.id)
        _text(self.text)
        _day(self.date)
        if (not isinstance(self.time, str) or len(self.time) != 5
                or Time.fromisoformat(self.time).isoformat('minutes') != self.time):
            raise ValueError('时间须为 HH:MM')
        if self.repeat not in ('once', 'daily', 'workday', 'weekend', 'weekly'):
            raise ValueError('未知周期')
        if not isinstance(self.weekdays, (tuple, list)) or any(
            type(day) is not int or not 0 <= day <= 6 for day in self.weekdays
        ) or bool(self.weekdays) != (self.repeat == 'weekly'):
            raise ValueError('仅 weekly 须指定星期集合 0–6')
        object.__setattr__(self, 'weekdays', tuple(sorted(set(self.weekdays))))
        if not isinstance(self.keywords, (tuple, list)):
            raise ValueError('关联词应为列表')
        for word in self.keywords:
            _text(word)
        object.__setattr__(self, 'keywords', tuple(dict.fromkeys(w.strip() for w in self.keywords)))
        if type(self.paused) is not bool or type(self.archived) is not bool:
            raise ValueError('状态应为布尔值')
        if type(self.ignored_count) is not int or self.ignored_count < 0:
            raise ValueError('无视计数无效')
        if self.last_handled is not None:
            _day(self.last_handled)
        if self.last_result not in (None, 'sent', 'done', 'skipped', 'asked'):
            raise ValueError('未知处理结果')

    @property
    def active(self) -> bool:
        return not self.paused and not self.archived

    @property
    def recurring(self) -> bool:
        return self.repeat != 'once'


@dataclass(frozen=True, slots=True)
class PendingClarification:
    """原始托付和提问，保留本地时间锚点供后续解析相对日期。"""

    text: str
    question: str
    created_at: str
    reminder_id: str | None = None

    def __post_init__(self) -> None:
        _text(self.text)
        _text(self.question)
        _text(self.created_at)
        datetime.fromisoformat(self.created_at)
        if self.reminder_id is not None:
            _text(self.reminder_id)


class ReminderStore:
    """按字符串编号管理提醒。损坏的清单抛 ValueError，不用空清单覆盖原始托付。"""

    def __init__(self, data_dir: Path):
        self.path = Path(data_dir) / 'reminders.yaml'
        self.reload()

    def reload(self) -> None:
        if not self.path.exists():
            self._commit({}, 1, None)
            return
        try:
            raw = yaml.safe_load(self.path.read_text(encoding='utf-8'))
            if not isinstance(raw, dict) or not isinstance(raw.get('reminders'), list):
                raise ValueError('缺少提醒列表')
            items = {}
            for row in raw['reminders']:
                item = Reminder(**row)
                if item.id in items:
                    raise ValueError('编号重复')
                items[item.id] = item
            next_id = raw.get('next_id', 1)
            if type(next_id) is not int or next_id < 1:
                raise ValueError('编号无效')
            pending = raw.get('pending')
            if pending is not None:
                pending = PendingClarification(**pending)
        except (TypeError, ValueError, yaml.YAMLError) as exc:
            raise ValueError('routine_keeper: reminders.yaml 格式无效') from exc
        self._items, self._next_id, self._pending = items, next_id, pending

    def _commit(self, items: dict[str, Reminder], next_id: int,
                pending: PendingClarification | None) -> None:
        raw = {
            'next_id': next_id,
            'reminders': [asdict(item) for item in items.values()],
            'pending': asdict(pending) if pending is not None else None,
        }
        atomic_write(self.path, yaml.safe_dump(raw, allow_unicode=True, sort_keys=False))
        self._items, self._next_id, self._pending = items, next_id, pending

    @property
    def pending(self) -> PendingClarification | None:
        return self._pending

    def set_pending(self, pending: PendingClarification | None) -> None:
        self._commit(self._items, self._next_id, pending)

    def list(self, *, include_archived: bool = False) -> tuple[Reminder, ...]:
        return tuple(r for r in self._items.values() if include_archived or not r.archived)

    def get(self, reminder_id: str) -> Reminder | None:
        return self._items.get(reminder_id)

    def add(self, *, text: str, date: str, time: str, repeat: str = 'once',
            weekdays: tuple[int, ...] = (), keywords: tuple[str, ...] = ()) -> Reminder:
        number = self._next_id
        while str(number) in self._items:
            number += 1
        item = Reminder(str(number), text, date, time, repeat, weekdays, keywords)
        self._commit({**self._items, item.id: item}, number + 1, self._pending)
        return item

    def update(self, reminder_id: str, **changes) -> Reminder:
        old = self._items[reminder_id]
        if 'id' in changes or old.archived:
            raise ValueError('不可修改编号或已归档提醒')
        if changes.get('text', old.text) != old.text:
            changes.setdefault('keywords', ())
            changes.setdefault('ignored_count', 0)
        if changes.get('repeat', old.repeat) != 'weekly':
            changes.setdefault('weekdays', ())
        item = replace(old, **changes)
        self._commit({**self._items, reminder_id: item}, self._next_id, self._pending)
        return item

    def pause(self, reminder_id: str) -> Reminder:
        return self.update(reminder_id, paused=True)

    def resume(self, reminder_id: str) -> Reminder:
        old = self._items[reminder_id]
        changes: dict[str, object] = {'paused': False, 'ignored_count': 0}
        if old.last_result == 'asked':
            changes['last_result'] = 'sent'
        return self.update(reminder_id, **changes)

    def delete(self, reminder_id: str) -> Reminder:
        items = self._items.copy()
        item = items.pop(reminder_id)
        pending = self._pending
        if pending and pending.reminder_id == reminder_id:
            pending = None
        self._commit(items, self._next_id, pending)
        return item

    def mark_handled(self, reminder_id: str, day: str, result: str = 'sent') -> Reminder:
        """送达或核查后记录；未送达不调用。单次归档，周期只结清当天。"""
        _day(day)
        item = self._items[reminder_id]
        if result is None:
            raise ValueError('缺少处理结果')
        if item.archived or (item.last_handled and day < item.last_handled):
            return item
        if day == item.last_handled and result != 'done':
            return item
        return self.update(reminder_id, last_handled=day, last_result=result,
                           archived=not item.recurring,
                           ignored_count=0 if result in ('done', 'skipped') else item.ignored_count)

    def complete(self, reminder_id: str, day: str) -> Reminder:
        return self.mark_handled(reminder_id, day, 'done')

    def record_response(self, reminder_id: str, *, ignored: bool) -> Reminder:
        """每轮核实上次习惯提醒的回应后调用一次；送达本身不等于无视。"""
        item = self._items[reminder_id]
        if not item.recurring:
            raise ValueError('仅周期习惯记录连续无视')
        return self.update(reminder_id, ignored_count=item.ignored_count + 1 if ignored else 0)
