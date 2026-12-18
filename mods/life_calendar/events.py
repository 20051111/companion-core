"""``life_calendar`` 个人重大事件手动清单（``modsdata/life_calendar/events.yaml``）。

本模块只负责**清单的读写与筛选**，不碰宿主、不碰网络、不起任何后台执行体：

- **模块级零 IO**：import 本模块不读文件、不写文件、不打日志；只有显式调用
  ``load_events`` / ``save_events`` / ``add_event`` / ``remove_event`` / ``update_event`` 才碰磁盘。
- **写入边界**：所有写入只落在**调用方给定的文件路径所在目录**内（运行时即
  ``modsdata/life_calendar/``），绝不创建仓库内文件，也不触碰 ``memory/`` / ``data/``。
- **绝不覆盖损坏文件**：加载失败（不可读 / YAML 损坏 / 顶层非映射）时返回空清单 + 1 条脱敏
  WARNING（只记阶段标识与异常类型名，不记文件内容），**不写任何字节**。
- **原子保存**：同目录临时文件 + ``os.replace``，避免半写。
- **常规错误处理**：日期格式非法、缺字段、类型不对、id 冲突 → 返回带明确失败原因的结果对象，
  不抛异常；不做任何安全靶场式加码。
- **零新增依赖**：只用标准库与既有 ``yaml``；不 import ``app``、不 import 兄弟 mod。

``events.yaml`` 结构::

    events:
      - id: user_birthday          # 稳定 id（唯一；缺省时由名称生成）
        name: 用户生日
        kind: annual               # annual 每年循环 / single 单次 / range 日期段
        date: "1998-05-20"         # ISO YYYY-MM-DD；annual 只取月日（也接受 "MM-DD"）
        end_date: null             # 仅 range 需要，且不得早于 date
        note: ""                   # 可选备注
        major: true                # 是否重大（触发引信）
"""
from __future__ import annotations

import logging
import os
import re
import tempfile
from dataclasses import dataclass, replace
from datetime import date as _date
from datetime import datetime as _datetime
from datetime import timedelta as _timedelta
from pathlib import Path

import yaml

logger = logging.getLogger(__name__)

#: 清单文件名（位于 ``modsdata/life_calendar/``）。
EVENTS_FILE_NAME = "events.yaml"

#: 顶层键名。
EVENTS_KEY = "events"

#: 支持的事件类型。
KIND_ANNUAL = "annual"
KIND_SINGLE = "single"
KIND_RANGE = "range"
KINDS: tuple[str, ...] = (KIND_ANNUAL, KIND_SINGLE, KIND_RANGE)

#: annual 缺少年份时使用的占位年份（闰年，保证 ``02-29`` 可解析；annual 只取月日）。
_PLACEHOLDER_YEAR = 2000

#: 名称长度与备注长度上限（常规防呆，避免把整段正文塞进清单）。
MAX_NAME_LENGTH = 64
MAX_NOTE_LENGTH = 280
MAX_ID_LENGTH = 64

_ID_ALLOWED = re.compile(r"^[0-9A-Za-z_\-\u4e00-\u9fff]+$")
_ID_STRIP = re.compile(r"[^0-9A-Za-z_\-\u4e00-\u9fff]+")


# ---------------------------------------------------------------------- 数据结构


@dataclass(frozen=True, slots=True)
class Event:
    """一条个人重大事件 / 纪念日。

    ``annual`` 只使用 ``date`` 的月日；``range`` 使用 ``date``（起）与 ``end_date``（止）。
    """

    id: str
    name: str
    kind: str
    date: _date
    end_date: _date | None = None
    note: str = ""
    major: bool = False

    def to_mapping(self) -> dict:
        """转成可安全 ``yaml.safe_dump`` 的普通映射（日期用 ISO 字符串）。"""
        return {
            "id": self.id,
            "name": self.name,
            "kind": self.kind,
            "date": self.date.isoformat(),
            "end_date": self.end_date.isoformat() if self.end_date is not None else None,
            "note": self.note,
            "major": bool(self.major),
        }


@dataclass(frozen=True, slots=True)
class Occurrence:
    """某个事件在「今天起 N 天内」的一次具体落点。"""

    event: Event
    start: _date
    end: _date
    days_until: int
    ongoing: bool = False

    @property
    def is_today(self) -> bool:
        return self.days_until <= 0 or self.ongoing


@dataclass(frozen=True, slots=True)
class Result:
    """增删改结果：``ok`` 为假时 ``reason`` 给出明确失败原因。"""

    ok: bool
    reason: str = ""
    event: Event | None = None
    events: tuple[Event, ...] = ()


# ---------------------------------------------------------------------- 内部工具


def _type_name(exc: object) -> str:
    """异常类型名（只保留字母数字下划线并截断），绝不取异常消息。"""
    try:
        name = type(exc).__name__
    except Exception:  # pragma: no cover - type() 不应失败
        return "unknown"
    cleaned = "".join(char for char in str(name) if char.isalnum() or char == "_")
    return (cleaned or "unknown")[:64]


def _as_path(path: object) -> Path | None:
    try:
        return Path(path)  # type: ignore[arg-type]
    except Exception:
        return None


def _parse_date(value: object, *, allow_month_day: bool = False) -> _date | None:
    """解析 ISO 日期；``yaml`` 可能已把裸日期解析成 ``date`` / ``datetime``。"""
    if isinstance(value, _datetime):
        return value.date()
    if isinstance(value, _date):
        return value
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if allow_month_day and len(text) == 5 and text[2] == "-":
        text = f"{_PLACEHOLDER_YEAR}-{text}"
    try:
        return _date.fromisoformat(text)
    except ValueError:
        return None


def _safe_date(year: int, month: int, day: int) -> _date:
    """构造日期；``02-29`` 落在平年时退到 ``02-28``（annual 的常规处理）。"""
    try:
        return _date(year, month, day)
    except ValueError:
        return _date(year, month, day - 1)


def _normalize_text(value: object, *, limit: int) -> str | None:
    if value is None:
        return ""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if len(text) > limit:
        return None
    return text


def _normalize_id(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or len(text) > MAX_ID_LENGTH or not _ID_ALLOWED.match(text):
        return None
    return text


def _generate_id(name: str, taken: set[str]) -> str:
    """由名称生成稳定 id；冲突时追加 ``_2`` / ``_3`` …。"""
    base = _ID_STRIP.sub("_", name).strip("_")[:MAX_ID_LENGTH] or "event"
    candidate = base
    suffix = 2
    while candidate in taken:
        tail = f"_{suffix}"
        candidate = f"{base[:max(1, MAX_ID_LENGTH - len(tail))]}{tail}"
        suffix += 1
    return candidate


def _parse_entry(raw: object) -> Event | None:
    """单条条目解析；任何不合法都返回 ``None``（由调用方记脱敏 WARNING）。"""
    if not isinstance(raw, dict):
        return None
    event_id = _normalize_id(raw.get("id"))
    name = _normalize_text(raw.get("name"), limit=MAX_NAME_LENGTH)
    kind = raw.get("kind")
    if event_id is None or not name or kind not in KINDS:
        return None
    start = _parse_date(raw.get("date"), allow_month_day=(kind == KIND_ANNUAL))
    if start is None:
        return None
    end_raw = raw.get("end_date")
    end: _date | None = None
    if kind == KIND_RANGE:
        end = _parse_date(end_raw)
        if end is None or end < start:
            return None
    elif end_raw not in (None, ""):
        return None  # end_date 仅适用于 range
    note = _normalize_text(raw.get("note"), limit=MAX_NOTE_LENGTH)
    if note is None:
        return None
    major = raw.get("major", False)
    if not isinstance(major, bool):
        return None
    return Event(id=event_id, name=name, kind=kind, date=start, end_date=end, note=note, major=major)


# ---------------------------------------------------------------------- 读写


def load_events(path: Path | str) -> tuple[Event, ...]:
    """读取清单；**永不抛异常、永不写入、绝不记录文件内容**。

    - 文件不存在 → 返回空清单（不创建文件）。
    - 不可读 / YAML 损坏 / 顶层非映射 / ``events`` 不是列表 → 空清单 + 1 条脱敏 WARNING。
    - 单条条目不合法 → 跳过该条 + 1 条脱敏 WARNING（只记序号，不记内容）。
    """
    target = _as_path(path)
    if target is None:
        logger.warning("life_calendar: invalid events.yaml path; treating list as empty")
        return ()
    try:
        raw = yaml.safe_load(target.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return ()
    except Exception as exc:
        logger.warning("life_calendar: unreadable events.yaml (error=%s); treating list as empty",
                       _type_name(exc))
        return ()

    if raw is None:
        return ()
    if not isinstance(raw, dict):
        logger.warning("life_calendar: invalid events.yaml top level; treating list as empty")
        return ()
    entries = raw.get(EVENTS_KEY, [])
    if entries is None:
        return ()
    if not isinstance(entries, list):
        logger.warning("life_calendar: invalid events.yaml entry list; treating list as empty")
        return ()

    events: list[Event] = []
    seen: set[str] = set()
    for index, entry in enumerate(entries):
        event = _parse_entry(entry)
        if event is None:
            logger.warning("life_calendar: skipping invalid events.yaml entry (index=%s)", index)
            continue
        if event.id in seen:
            logger.warning("life_calendar: skipping duplicate events.yaml id (index=%s)", index)
            continue
        seen.add(event.id)
        events.append(event)
    return tuple(events)


def _render(events: tuple[Event, ...]) -> str:
    body = yaml.safe_dump(
        {EVENTS_KEY: [event.to_mapping() for event in events]},
        sort_keys=False,
        allow_unicode=True,
        default_flow_style=False,
    )
    header = "# life_calendar 个人重大事件清单（手动维护；请勿写入任何密钥）\n"
    return header + body


def save_events(path: Path | str, events: tuple[Event, ...] | list[Event]) -> bool:
    """原子保存清单（临时文件 + ``os.replace``）；失败返回 ``False`` 并记 1 条脱敏 WARNING。

    只会在 ``path`` 所在目录内创建 / 替换文件，不写任何其它位置。
    """
    target = _as_path(path)
    if target is None:
        logger.warning("life_calendar: invalid events.yaml path; nothing saved")
        return False
    try:
        items = tuple(events)
    except Exception:
        logger.warning("life_calendar: invalid event collection; nothing saved")
        return False
    for event in items:
        if not isinstance(event, Event):
            logger.warning("life_calendar: invalid event object; nothing saved")
            return False

    temporary: Path | None = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w", dir=target.parent, prefix=".events-", suffix=".yaml",
            encoding="utf-8", delete=False,
        ) as stream:
            temporary = Path(stream.name)
            stream.write(_render(items))
        os.replace(temporary, target)
        temporary = None
        return True
    except Exception as exc:
        logger.warning("life_calendar: saving events.yaml failed (error=%s)", _type_name(exc))
        return False
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except Exception:  # pragma: no cover - 清理失败不影响结果
                pass


# ---------------------------------------------------------------------- 增删改查


def list_events(path: Path | str) -> tuple[Event, ...]:
    """列表查询（等价于 :func:`load_events`，语义上供 ``/cal list`` 使用）。"""
    return load_events(path)


def add_event(
    path: Path | str,
    *,
    name: object,
    kind: object,
    date: object,
    end_date: object = None,
    note: object = "",
    major: object = False,
    event_id: object = None,
) -> Result:
    """新增一条事件；校验失败 / id 冲突 / 保存失败都返回 ``ok=False`` + 明确原因。"""
    current = load_events(path)

    clean_name = _normalize_text(name, limit=MAX_NAME_LENGTH)
    if not clean_name:
        return Result(False, "名称缺失或超长（需为 1–64 个字符的文本）")
    if kind not in KINDS:
        return Result(False, f"类型非法（仅支持 {' / '.join(KINDS)}）")
    start = _parse_date(date, allow_month_day=(kind == KIND_ANNUAL))
    if start is None:
        return Result(False, "日期格式非法（需 ISO YYYY-MM-DD；annual 也接受 MM-DD）")
    end: _date | None = None
    if kind == KIND_RANGE:
        end = _parse_date(end_date)
        if end is None:
            return Result(False, "日期段缺少合法的结束日期（需 ISO YYYY-MM-DD）")
        if end < start:
            return Result(False, "结束日期不得早于开始日期")
    elif end_date not in (None, ""):
        return Result(False, "end_date 仅适用于 range 类型")
    clean_note = _normalize_text(note, limit=MAX_NOTE_LENGTH)
    if clean_note is None:
        return Result(False, "备注非法（需为不超过 280 个字符的文本）")
    if not isinstance(major, bool):
        return Result(False, "major 必须为 true / false")

    taken = {event.id for event in current}
    if event_id is None or (isinstance(event_id, str) and not event_id.strip()):
        new_id = _generate_id(clean_name, taken)
    else:
        new_id = _normalize_id(event_id)
        if new_id is None:
            return Result(False, "id 非法（仅允许字母、数字、中文、下划线与连字符，最长 64）")
        if new_id in taken:
            return Result(False, f"id 已存在：{new_id}")

    event = Event(id=new_id, name=clean_name, kind=kind, date=start, end_date=end,
                  note=clean_note, major=major)
    updated = current + (event,)
    if not save_events(path, updated):
        return Result(False, "保存失败（详见日志）")
    return Result(True, "", event, updated)


def remove_event(path: Path | str, event_id: object) -> Result:
    """按 id 删除一条事件。"""
    current = load_events(path)
    target_id = _normalize_id(event_id)
    if target_id is None:
        return Result(False, "id 非法")
    remaining = tuple(event for event in current if event.id != target_id)
    if len(remaining) == len(current):
        return Result(False, f"未找到 id：{target_id}")
    if not save_events(path, remaining):
        return Result(False, "保存失败（详见日志）")
    return Result(True, "", None, remaining)


def update_event(
    path: Path | str,
    event_id: object,
    *,
    name: object = None,
    kind: object = None,
    date: object = None,
    end_date: object = None,
    note: object = None,
    major: object = None,
    new_id: object = None,
) -> Result:
    """按 id 更新一条事件；未传入的字段保持不变。

    ``end_date`` 传空字符串表示清空（仅 ``range`` 可保留非空值）。
    """
    current = load_events(path)
    target_id = _normalize_id(event_id)
    if target_id is None:
        return Result(False, "id 非法")
    existing = next((event for event in current if event.id == target_id), None)
    if existing is None:
        return Result(False, f"未找到 id：{target_id}")

    final_kind = existing.kind if kind is None else kind
    if final_kind not in KINDS:
        return Result(False, f"类型非法（仅支持 {' / '.join(KINDS)}）")

    if name is None:
        final_name = existing.name
    else:
        final_name = _normalize_text(name, limit=MAX_NAME_LENGTH)
        if not final_name:
            return Result(False, "名称缺失或超长（需为 1–64 个字符的文本）")

    if date is None:
        final_start = existing.date
    else:
        final_start = _parse_date(date, allow_month_day=(final_kind == KIND_ANNUAL))
        if final_start is None:
            return Result(False, "日期格式非法（需 ISO YYYY-MM-DD；annual 也接受 MM-DD）")

    if end_date is None:
        final_end = existing.end_date
    elif isinstance(end_date, str) and not end_date.strip():
        final_end = None
    else:
        final_end = _parse_date(end_date)
        if final_end is None:
            return Result(False, "结束日期格式非法（需 ISO YYYY-MM-DD）")

    if final_kind == KIND_RANGE:
        if final_end is None:
            return Result(False, "日期段缺少合法的结束日期（需 ISO YYYY-MM-DD）")
        if final_end < final_start:
            return Result(False, "结束日期不得早于开始日期")
    else:
        if final_end is not None:
            return Result(False, "end_date 仅适用于 range 类型")

    if note is None:
        final_note = existing.note
    else:
        final_note = _normalize_text(note, limit=MAX_NOTE_LENGTH)
        if final_note is None:
            return Result(False, "备注非法（需为不超过 280 个字符的文本）")

    final_major = existing.major if major is None else major
    if not isinstance(final_major, bool):
        return Result(False, "major 必须为 true / false")

    if new_id is None:
        final_id = existing.id
    else:
        final_id = _normalize_id(new_id)
        if final_id is None:
            return Result(False, "新 id 非法（仅允许字母、数字、中文、下划线与连字符，最长 64）")
        if final_id != existing.id and any(event.id == final_id for event in current):
            return Result(False, f"id 已存在：{final_id}")

    updated_event = replace(
        existing,
        id=final_id,
        name=final_name,
        kind=final_kind,
        date=final_start,
        end_date=final_end,
        note=final_note,
        major=final_major,
    )
    updated = tuple(updated_event if event.id == target_id else event for event in current)
    if not save_events(path, updated):
        return Result(False, "保存失败（详见日志）")
    return Result(True, "", updated_event, updated)


# ---------------------------------------------------------------------- 筛选


def is_archived(event: Event, today: _date) -> bool:
    """单次 / 日期段在「今天」之前已结束 → 归入归档，不再出现在当前背景。"""
    if not isinstance(event, Event) or not isinstance(today, _date):
        return True
    if event.kind == KIND_ANNUAL:
        return False
    if event.kind == KIND_RANGE:
        return event.end_date is not None and event.end_date < today
    return event.date < today


def active_events(events: tuple[Event, ...] | list[Event], today: _date) -> tuple[Event, ...]:
    """未归档（仍可能影响当前背景）的事件。"""
    return tuple(event for event in events if isinstance(event, Event) and not is_archived(event, today))


def archived_events(events: tuple[Event, ...] | list[Event], today: _date) -> tuple[Event, ...]:
    """已过期归档的事件（单次 / 日期段）。"""
    return tuple(event for event in events if isinstance(event, Event) and is_archived(event, today))


def _annual_occurrence(event: Event, today: _date, horizon: int) -> Occurrence | None:
    """annual 按今年滚动；今年已过且窗口跨年时看明年；``02-29`` 平年退到 ``02-28``。"""
    for year in (today.year, today.year + 1):
        start = _safe_date(year, event.date.month, event.date.day)
        days_until = (start - today).days
        if 0 <= days_until <= horizon:
            return Occurrence(event=event, start=start, end=start, days_until=days_until)
        if days_until > horizon:
            return None
    return None


def upcoming_occurrences(
    events: tuple[Event, ...] | list[Event],
    today: _date,
    days: int = 2,
) -> tuple[Occurrence, ...]:
    """返回「今天与未来 ``days`` 天内」的临近 / 当天事件落点。

    - ``annual``：按今年（必要时明年）滚动，跨年边界正确；
    - ``single``：仅当落在窗口内；
    - ``range``：今天落在区间内记为 ``ongoing``；未开始且起点在窗口内按起点计；
    - 已过期的单次 / 日期段不会出现（自动归档）。

    结果按 ``days_until`` 升序、同日按 ``start`` 升序、再按 id 稳定排序。
    """
    if not isinstance(today, _date) or isinstance(today, _datetime):
        return ()
    try:
        horizon = int(days)
    except Exception:
        return ()
    if horizon < 0:
        return ()

    found: list[Occurrence] = []
    for event in events if isinstance(events, (tuple, list)) else ():
        if not isinstance(event, Event) or is_archived(event, today):
            continue
        if event.kind == KIND_ANNUAL:
            occurrence = _annual_occurrence(event, today, horizon)
            if occurrence is not None:
                found.append(occurrence)
            continue
        if event.kind == KIND_RANGE and event.end_date is not None:
            if event.date <= today:
                found.append(Occurrence(event=event, start=event.date, end=event.end_date,
                                        days_until=0, ongoing=True))
                continue
            days_until = (event.date - today).days
            if days_until <= horizon:
                found.append(Occurrence(event=event, start=event.date, end=event.end_date,
                                        days_until=days_until))
            continue
        days_until = (event.date - today).days
        if 0 <= days_until <= horizon:
            found.append(Occurrence(event=event, start=event.date, end=event.date,
                                    days_until=days_until))

    found.sort(key=lambda item: (item.days_until, item.start, item.event.id))
    return tuple(found)


def upcoming_events(
    events: tuple[Event, ...] | list[Event],
    today: _date,
    days: int = 2,
) -> tuple[Event, ...]:
    """:func:`upcoming_occurrences` 的事件视图（按落点去重，保持排序）。"""
    seen: set[str] = set()
    picked: list[Event] = []
    for occurrence in upcoming_occurrences(events, today, days):
        if occurrence.event.id in seen:
            continue
        seen.add(occurrence.event.id)
        picked.append(occurrence.event)
    return tuple(picked)


def window_end(today: _date, days: int = 2) -> _date:
    """窗口末日（含），供上层拼文案与断言使用。"""
    try:
        return today + _timedelta(days=max(0, int(days)))
    except Exception:
        return today
