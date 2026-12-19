"""``routine_keeper`` 的确定性时间解析与调度底座（纯函数，零 IO、零网络、零模型）。

职责（DESIGN.md §2.1 / §3）：

- **解析必须确定且可复核**：只接受「结构化字段」或「明确中文时间表达」，输出规范化日期、
  时分、周期类型与星期集合；**拿不准就返回需追问**，绝不猜测、绝不擅自把过期单次滚到明天。
- **调度只做判定**：一次到期、周期当日去重、工作日按可选日历属性覆盖周末规则、
  休眠时单次准点穿透而周期醒后当日补发、跨日不重复追发。
- **零外部依赖**：不 import ``app``、不 import 兄弟 mod、**不依赖并行开发的 ``state.py`` /
  ``params.py``**；输入输出全部是普通标量或本模块的结果对象。

所有计算都接受**可注入的 ``now``**（``datetime`` 或 epoch 秒），单测零时钟依赖。
本模块不读任何文件、不起后台执行体、不发起网络或模型调用；是否真的发声由运行态层裁决。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date as _date
from datetime import datetime, time as _time, timedelta
from math import isfinite

# ───────────────────────────── 周期类型 ─────────────────────────────

KIND_ONCE = "once"
KIND_DAILY = "daily"
KIND_WORKDAYS = "workdays"
KIND_WEEKENDS = "weekends"
KIND_WEEKLY = "weekly"

#: 全部合法周期类型。
ALL_KINDS = frozenset({KIND_ONCE, KIND_DAILY, KIND_WORKDAYS, KIND_WEEKENDS, KIND_WEEKLY})

#: 需追问的原因码（**稳定契约**：调用方据此决定怎么问，不解析文案）。
ASK_INVALID_INPUT = "invalid_input"
ASK_MISSING_TIME = "missing_time"
ASK_MISSING_ANCHOR = "missing_anchor"
ASK_AMBIGUOUS_TIME = "ambiguous_time"
ASK_INVALID_TIME = "invalid_time"
ASK_INVALID_DATE = "invalid_date"
ASK_EXPIRED = "expired"
ASK_WEEKDAY_PASSED = "weekday_passed"
ASK_CONFLICT = "conflicting"
ASK_UNKNOWN = "unknown_expression"
ASK_OUT_OF_RANGE = "out_of_range"

#: 调度判定结果码。
DUE = "due"
NOT_YET = "not_yet"
NOT_TODAY = "not_today"
ALREADY_FIRED = "already_fired"
SLEEP_DEFERRED = "sleep_deferred"
TOO_LATE = "too_late"

#: 相对时长上限（30 天）：超出即追问，不做无界推算。
MAX_RELATIVE_MINUTES = 30 * 24 * 60

# ───────────────────────────── 结果对象 ─────────────────────────────


@dataclass(frozen=True, slots=True)
class TimeSpec:
    """规范化后的提醒时间规格（全部为普通标量，可直接持久化为 YAML/JSON）。"""

    kind: str
    hour: int
    minute: int
    date: _date | None = None
    weekdays: tuple[int, ...] = ()

    @property
    def clock_text(self) -> str:
        return f"{self.hour:02d}:{self.minute:02d}"


@dataclass(frozen=True, slots=True)
class ParseResult:
    """解析结果：``ok=True`` 带 :class:`TimeSpec`；否则带需追问的原因码。"""

    ok: bool
    spec: TimeSpec | None = None
    reason: str = ""
    detail: str = ""

    @property
    def need_ask(self) -> bool:
        return not self.ok


@dataclass(frozen=True, slots=True)
class DueDecision:
    """调度判定结果：是否该发、原因码、目标时刻、是否穿透睡眠、是否醒后补发。"""

    fire: bool
    reason: str
    fire_at: datetime | None = None
    penetrate_sleep: bool = False
    catchup: bool = False


# ───────────────────────────── 基础工具 ─────────────────────────────


def coerce_now(now: object = None) -> datetime:
    """把 ``None`` / epoch 秒 / ``datetime`` 收敛成 naive 本地 ``datetime``；非法输入回退当前时刻。"""
    if isinstance(now, datetime):
        return now.replace(tzinfo=None) if now.tzinfo is not None else now
    if type(now) in (int, float) and isfinite(now) and now >= 0:
        try:
            return datetime.fromtimestamp(float(now))
        except (OverflowError, OSError, ValueError):
            return datetime.now()
    return datetime.now()


def coerce_day(value: object) -> _date | None:
    """``date`` / ISO 字符串 → ``date``；``datetime`` 取日期；非法返回 ``None``。"""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, _date):
        return value
    if type(value) is str and value.strip():
        try:
            return _date.fromisoformat(value.strip())
        except ValueError:
            return None
    return None


def _need_ask(reason: str, detail: str = "") -> ParseResult:
    return ParseResult(ok=False, spec=None, reason=reason, detail=detail)


def _ok(spec: TimeSpec) -> ParseResult:
    return ParseResult(ok=True, spec=spec, reason="", detail="")


_CN_DIGITS = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
              "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}

_FULLWIDTH = {ord("０") + i: ord("0") + i for i in range(10)}
_FULLWIDTH[ord("：")] = ord(":")


def _number(text: object) -> int | None:
    """阿拉伯数字或中文数字（0–99）→ ``int``；无法确定返回 ``None``（不做宽容猜测）。"""
    if type(text) is not str:
        return None
    body = text.strip()
    if not body:
        return None
    if body.isdigit():
        return int(body)
    if "十" not in body:
        if len(body) == 1 and body in _CN_DIGITS:
            return _CN_DIGITS[body]
        return None
    head, _, tail = body.partition("十")
    tens = 1 if head == "" else _CN_DIGITS.get(head)
    ones = 0 if tail == "" else _CN_DIGITS.get(tail)
    if tens is None or ones is None:
        return None
    return tens * 10 + ones


_WEEKDAY_CHARS = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "日": 7, "天": 7}


def normalize_weekdays(values: object) -> tuple[int, ...] | None:
    """把星期集合收敛成 ISO 星期（1=周一 … 7=周日）的升序去重元组；非法返回 ``None``。

    接受 ``int``（1–7）或 ``"一"``–``"日"`` / ``"天"`` / ``"周一"`` 形式的字符串。
    """
    if values is None:
        return None
    if type(values) in (int, str):
        values = (values,)
    try:
        items = list(values)  # type: ignore[arg-type]
    except TypeError:
        return None
    if not items:
        return None
    resolved: set[int] = set()
    for item in items:
        if type(item) is int:
            if not 1 <= item <= 7:
                return None
            resolved.add(item)
            continue
        if type(item) is not str:
            return None
        body = item.strip()
        for prefix in ("星期", "礼拜", "周"):
            if body.startswith(prefix):
                body = body[len(prefix):]
                break
        if len(body) != 1 or body not in _WEEKDAY_CHARS:
            return None
        resolved.add(_WEEKDAY_CHARS[body])
    return tuple(sorted(resolved))


def parse_date_fields(year: object, month: object, day: object) -> _date | None:
    """结构化年月日 → ``date``；非法日期（如 2 月 30 日）返回 ``None``，绝不静默修正。"""
    try:
        return _date(int(year), int(month), int(day))
    except (TypeError, ValueError):
        return None


# ───────────────────────────── 结构化入口 ─────────────────────────────


def build_spec(kind: object, *, now: object = None, hour: object = None, minute: object = None,
               date: object = None, weekdays: object = None) -> ParseResult:
    """由结构化字段构造 :class:`TimeSpec`；字段缺失 / 非法 / 已过期一律返回需追问。

    - ``once``：必须给出明确 ``date``（``date`` 对象或 ISO 字符串）；到点时刻不晚于 ``now`` →
      ``expired``（**绝不擅自滚到明天**）。
    - ``weekly``：必须给出非空 ``weekdays``。
    - 其余周期：``weekdays`` 由类型推导，传入值忽略。
    """
    moment = coerce_now(now)
    if type(kind) is not str or kind not in ALL_KINDS:
        return _need_ask(ASK_INVALID_INPUT, "unknown kind")
    if type(hour) is not int or type(minute) is not int:
        return _need_ask(ASK_MISSING_TIME, "hour/minute must be int")
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return _need_ask(ASK_INVALID_TIME, "hour/minute out of range")

    if kind == KIND_ONCE:
        if date is None:
            return _need_ask(ASK_MISSING_ANCHOR, "once requires explicit date")
        target = coerce_day(date)
        if target is None:
            return _need_ask(ASK_INVALID_DATE, "unparsable date")
        fire_at = datetime.combine(target, _time(hour, minute))
        if fire_at <= moment:
            return _need_ask(ASK_EXPIRED, "once target is not in the future")
        return _ok(TimeSpec(kind=KIND_ONCE, hour=hour, minute=minute, date=target, weekdays=()))

    if kind == KIND_WEEKLY:
        resolved = normalize_weekdays(weekdays)
        if resolved is None:
            return _need_ask(ASK_MISSING_ANCHOR, "weekly requires weekdays")
        return _ok(TimeSpec(kind=KIND_WEEKLY, hour=hour, minute=minute, date=None,
                            weekdays=resolved))

    derived = _derived_weekdays(kind)
    return _ok(TimeSpec(kind=kind, hour=hour, minute=minute, date=None, weekdays=derived))


def _derived_weekdays(kind: str) -> tuple[int, ...]:
    if kind == KIND_WORKDAYS:
        return (1, 2, 3, 4, 5)
    if kind == KIND_WEEKENDS:
        return (6, 7)
    return (1, 2, 3, 4, 5, 6, 7)


# ───────────────────────────── 中文表达解析 ─────────────────────────────

_MERIDIEM_AM = frozenset({"凌晨", "清晨", "早上", "早晨", "上午"})
_MERIDIEM_EARLY = frozenset({"凌晨", "清晨"})
_MERIDIEM_NOON = frozenset({"中午"})
_MERIDIEM_PM = frozenset({"下午", "傍晚", "晚上", "夜里", "半夜"})
_MERIDIEM_ALL = _MERIDIEM_AM | _MERIDIEM_NOON | _MERIDIEM_PM

_NUM = r"\d{1,6}|[零〇一二两三四五六七八九十]{1,3}"

_CLOCK_RE = re.compile(
    r"(?P<meridiem>凌晨|清晨|早上|早晨|上午|中午|下午|傍晚|晚上|夜里|半夜)?"
    r"(?P<hour>\d{1,2}|[零〇一二两三四五六七八九十]{1,3})"
    r"(?:[:](?P<colon>\d{1,2})"
    r"|点(?P<dian>半|整|\d{1,2}|[零〇一二两三四五六七八九十]{1,3})?分?)"
)

_RELATIVE_RE = re.compile(
    r"(?:(?P<h>" + _NUM + r")\s*个?\s*)?(?P<half>半)?\s*(?:小时|钟头)"
    r"|(?P<m>" + _NUM + r")\s*分钟"
)

_RELATIVE_SUFFIX_RE = re.compile(r"(?:之后|以后|后)")

_WEEKLY_RE = re.compile(r"每(?:周|星期|礼拜)([一二三四五六日天]+)")
_DAILY_RE = re.compile(r"每天|每日|天天")
_WORKDAY_RE = re.compile(r"工作日")
_WEEKEND_RE = re.compile(r"周末|双休日")
_WEEKDAY_RE = re.compile(r"(?:星期|周|礼拜)([一二三四五六日天]+)")

_YMD_RE = re.compile(r"(\d{4})年(\d{1,2})月(\d{1,2})[日号]")
_ISO_RE = re.compile(r"(\d{4})-(\d{1,2})-(\d{1,2})")
_MD_RE = re.compile(r"(\d{1,2})月(\d{1,2})[日号]")

#: 日期词 → （相对今天的偏移天数, 时段提示）；**按最长优先匹配**。
_DAY_WORDS: tuple[tuple[str, int, str | None], ...] = (
    ("大后天", 3, None),
    ("后天", 2, None),
    ("明天", 1, None),
    ("明日", 1, None),
    ("明早", 1, "早上"),
    ("明晨", 1, "早上"),
    ("明晚", 1, "晚上"),
    ("今天", 0, None),
    ("今日", 0, None),
    ("今早", 0, "早上"),
    ("今晨", 0, "早上"),
    ("今晚", 0, "晚上"),
    ("昨天", -1, None),
    ("昨日", -1, None),
)


def _normalize(text: str) -> str:
    return re.sub(r"\s+", "", text.translate(_FULLWIDTH))


def _resolve_hour(meridiem: str | None, hour: int, colon_form: bool) -> int | None:
    """时段词 + 小时 → 24 小时制小时；拿不准返回 ``None``（交由上层追问）。"""
    if meridiem is None:
        # ``HH:MM`` 是明确的 24 小时制；``N点`` 缺时段词则歧义（3 点是凌晨还是下午？）。
        return hour if colon_form else None
    if meridiem in _MERIDIEM_PM:
        if hour == 12:
            return None  # 「晚上 12 点」既可能是 0 点也可能是 24 点
        return hour + 12 if hour < 12 else hour
    if meridiem in _MERIDIEM_NOON:
        return hour if hour == 12 else (hour + 12 if hour < 12 else hour)
    if meridiem in _MERIDIEM_EARLY and hour == 12:
        return 0
    if hour > 12:
        return None
    return hour


def _parse_clock(text: str, meridiem_hint: str | None = None) -> tuple[int, int, bool] | ParseResult:
    match = _CLOCK_RE.search(text)
    if match is None:
        return _need_ask(ASK_MISSING_TIME, "no clock expression")
    hour_raw = _number(match.group("hour"))
    if hour_raw is None:
        return _need_ask(ASK_INVALID_TIME, "unparsable hour")
    colon = match.group("colon")
    dian = match.group("dian")
    colon_form = colon is not None
    if colon_form:
        minute_raw = _number(colon)
    elif dian in (None, "整"):
        minute_raw = 0
    elif dian == "半":
        minute_raw = 30
    else:
        minute_raw = _number(dian)
    if minute_raw is None:
        return _need_ask(ASK_INVALID_TIME, "unparsable minute")
    explicit_meridiem = match.group("meridiem") is not None
    meridiem = match.group("meridiem") or meridiem_hint
    hour = _resolve_hour(meridiem, hour_raw, colon_form)
    if hour is None:
        return _need_ask(ASK_AMBIGUOUS_TIME, "meridiem missing or conflicting")
    if not (0 <= hour <= 23 and 0 <= minute_raw <= 59):
        return _need_ask(ASK_INVALID_TIME, "hour/minute out of range")
    return hour, minute_raw, explicit_meridiem


def _parse_relative(text: str, moment: datetime) -> ParseResult | None:
    """明确相对时长（``10分钟后`` / ``半小时后`` / ``1小时30分钟后``）；无相对表达返回 ``None``。"""
    suffix = _RELATIVE_SUFFIX_RE.search(text)
    if suffix is None:
        return None
    window = text[:suffix.start()]
    hours = 0
    minutes = 0
    found = False
    for match in _RELATIVE_RE.finditer(window):
        if match.group("m") is not None:
            value = _number(match.group("m"))
            if value is None:
                return _need_ask(ASK_UNKNOWN, "unparsable relative minutes")
            minutes += value
            found = True
            continue
        raw_hours = match.group("h")
        if raw_hours is not None:
            value = _number(raw_hours)
            if value is None:
                return _need_ask(ASK_UNKNOWN, "unparsable relative hours")
            hours += value
            found = True
        if match.group("half") is not None:
            minutes += 30
            found = True
    if not found:
        return None  # 只是句尾的「后」，按普通表达继续解析
    total = hours * 60 + minutes
    if total <= 0:
        return _need_ask(ASK_UNKNOWN, "relative duration must be positive")
    if total > MAX_RELATIVE_MINUTES:
        return _need_ask(ASK_OUT_OF_RANGE, "relative duration too large")
    target = moment + timedelta(minutes=total)
    return _ok(TimeSpec(kind=KIND_ONCE, hour=target.hour, minute=target.minute,
                        date=target.date(), weekdays=()))


def _parse_explicit_date(text: str, moment: datetime) -> tuple[bool, _date | None, str]:
    """明确年月日；返回 ``(是否命中, 日期或 None, 剩余文本)``。

    非法日期（如 2 月 30 日）**命中但不修正**，日期返回 ``None``，由上层追问。
    """
    match = _YMD_RE.search(text) or _ISO_RE.search(text)
    if match is not None:
        target = parse_date_fields(match.group(1), match.group(2), match.group(3))
        return True, target, text[:match.start()] + text[match.end():]
    match = _MD_RE.search(text)
    if match is not None:
        target = parse_date_fields(moment.year, match.group(1), match.group(2))
        return True, target, text[:match.start()] + text[match.end():]
    return False, None, text


def parse_time_expression(text: object, now: object = None) -> ParseResult:
    """解析明确中文时间表达 → :class:`ParseResult`（**确定、可复核、拿不准就追问**）。

    覆盖：今天 / 明天 / 后天 / 大后天、明确年月日、星期几、上午下午、半点、明确相对时长、
    每日 / 工作日 / 周末 / 每周指定星期。缺少必要锚点、时间歧义、非法日期、已过期单次
    一律返回 ``need_ask``，绝不猜测、绝不擅自滚到明天。
    """
    moment = coerce_now(now)
    if type(text) is not str:
        return _need_ask(ASK_INVALID_INPUT, "text must be str")
    body = _normalize(text)
    if not body:
        return _need_ask(ASK_INVALID_INPUT, "empty text")

    relative = _parse_relative(body, moment)
    if relative is not None:
        return relative

    # —— 周期标记 ——
    cycle_kind: str | None = None
    cycle_weekdays: tuple[int, ...] = ()
    weekly_match = _WEEKLY_RE.search(body)
    if weekly_match is not None:
        resolved = normalize_weekdays(tuple(weekly_match.group(1)))
        if resolved is None:
            return _need_ask(ASK_UNKNOWN, "unparsable weekly weekdays")
        cycle_kind, cycle_weekdays = KIND_WEEKLY, resolved
        body = body[:weekly_match.start()] + body[weekly_match.end():]
    elif _DAILY_RE.search(body) is not None:
        cycle_kind = KIND_DAILY
        body = _DAILY_RE.sub("", body)
    elif _WORKDAY_RE.search(body) is not None:
        cycle_kind = KIND_WORKDAYS
        body = _WORKDAY_RE.sub("", body)
    elif _WEEKEND_RE.search(body) is not None:
        cycle_kind = KIND_WEEKENDS
        body = _WEEKEND_RE.sub("", body)

    # —— 单次锚点：日期词 / 明确年月日 / 星期几 ——
    offset_days: int | None = None
    meridiem_hint: str | None = None
    for word, offset, hint in _DAY_WORDS:
        if word in body:
            if offset_days is not None:
                return _need_ask(ASK_CONFLICT, "more than one day word")
            offset_days, meridiem_hint = offset, hint
            body = body.replace(word, "", 1)

    date_hit, explicit_date, body = _parse_explicit_date(body, moment)
    if date_hit and explicit_date is None:
        return _need_ask(ASK_INVALID_DATE, "invalid explicit date")

    weekday_once: tuple[int, ...] = ()
    if cycle_kind is None:
        weekday_match = _WEEKDAY_RE.search(body)
        if weekday_match is not None:
            resolved = normalize_weekdays(tuple(weekday_match.group(1)))
            if resolved is None:
                return _need_ask(ASK_UNKNOWN, "unparsable weekday")
            weekday_once = resolved
            body = body[:weekday_match.start()] + body[weekday_match.end():]

    # —— 冲突裁决：周期与单次锚点不可同时出现 ——
    if cycle_kind is not None and (offset_days is not None or date_hit or weekday_once):
        return _need_ask(ASK_CONFLICT, "cycle and one-shot anchor both present")
    if offset_days is not None and date_hit:
        return _need_ask(ASK_CONFLICT, "day word and explicit date both present")
    if date_hit and weekday_once:
        return _need_ask(ASK_CONFLICT, "explicit date and weekday both present")

    clock = _parse_clock(body, meridiem_hint)
    if isinstance(clock, ParseResult):
        return clock
    hour, minute, explicit_meridiem = clock

    if cycle_kind is not None:
        if cycle_kind == KIND_WEEKLY:
            return _ok(TimeSpec(kind=KIND_WEEKLY, hour=hour, minute=minute, date=None,
                                weekdays=cycle_weekdays))
        return _ok(TimeSpec(kind=cycle_kind, hour=hour, minute=minute, date=None,
                            weekdays=_derived_weekdays(cycle_kind)))

    if explicit_date is not None:
        fire_at = datetime.combine(explicit_date, _time(hour, minute))
        if fire_at <= moment:
            return _need_ask(ASK_EXPIRED, "explicit date already passed")
        return _ok(TimeSpec(kind=KIND_ONCE, hour=hour, minute=minute, date=explicit_date,
                            weekdays=()))

    if offset_days is not None:
        if offset_days < 0:
            return _need_ask(ASK_EXPIRED, "past day word")
        target = moment.date() + timedelta(days=offset_days)
        fire_at = datetime.combine(target, _time(hour, minute))
        if fire_at <= moment:
            return _need_ask(ASK_EXPIRED, "today's time already passed")
        return _ok(TimeSpec(kind=KIND_ONCE, hour=hour, minute=minute, date=target, weekdays=()))

    if weekday_once:
        if len(weekday_once) > 1:
            return _need_ask(ASK_AMBIGUOUS_TIME, "several weekdays without cycle marker")
        iso = weekday_once[0]
        delta = (iso - moment.isoweekday()) % 7
        target = moment.date() + timedelta(days=delta)
        fire_at = datetime.combine(target, _time(hour, minute))
        if delta == 0 and fire_at <= moment:
            # 今天就是这一天但时刻已过：绝不擅自滚到下周，交回追问。
            return _need_ask(ASK_WEEKDAY_PASSED, "same weekday already passed")
        if fire_at <= moment:
            return _need_ask(ASK_EXPIRED, "weekday target already passed")
        return _ok(TimeSpec(kind=KIND_ONCE, hour=hour, minute=minute, date=target, weekdays=()))

    if explicit_meridiem:
        # 明确中文时段词 + 钟点（如“晚上十一点”“下午三点”）缺日期词时：
        # 当天该时刻仍在未来则默认按今天落盘；若今天已过绝不擅自滚到明天，交回追问哪一天。
        today = moment.date()
        fire_at = datetime.combine(today, _time(hour, minute))
        if fire_at > moment:
            return _ok(TimeSpec(kind=KIND_ONCE, hour=hour, minute=minute, date=today, weekdays=()))
    return _need_ask(ASK_MISSING_ANCHOR, "no date, weekday or cycle marker")


# ───────────────────────────── 调度判定 ─────────────────────────────

_CALENDAR_DATE_KEY = "date"
_CALENDAR_REST_KEY = "is_rest_day"
_CALENDAR_KIND_KEY = "day_kind"
_REST_KINDS = frozenset({"weekend", "holiday"})
_WORK_KINDS = frozenset({"workday", "makeup_workday"})


def calendar_rest_override(day: object, calendar_state: object = None) -> bool | None:
    """只读消费 ``life_calendar`` 暴露状态 → 当日是否休息；无法判定返回 ``None``。

    状态自带日期且与被判定日期不一致（陈旧快照 / 模拟日期）时不采信。
    """
    target = coerce_day(day)
    if target is None or not isinstance(calendar_state, dict):
        return None
    raw_date = calendar_state.get(_CALENDAR_DATE_KEY)
    if isinstance(raw_date, str) and raw_date.strip():
        if coerce_day(raw_date) != target:
            return None
    rest = calendar_state.get(_CALENDAR_REST_KEY)
    if type(rest) is bool:
        return rest
    kind = calendar_state.get(_CALENDAR_KIND_KEY)
    if isinstance(kind, str) and kind.strip().lower() in (_REST_KINDS | _WORK_KINDS):
        return kind.strip().lower() in _REST_KINDS
    return None


def day_applies(spec: TimeSpec, day: object, calendar_state: object = None) -> bool:
    """该规格在 ``day`` 当天是否生效。

    - ``once``：仅在目标日生效；
    - ``daily`` / ``weekly``：恒按星期判定（显式选择不被日历覆盖）；
    - ``workdays`` / ``weekends``：日历属性优先，取不到按周六日兜底。
    """
    target = coerce_day(day)
    if target is None:
        return False
    if spec.kind == KIND_ONCE:
        return spec.date == target
    if spec.kind in (KIND_DAILY, KIND_WEEKLY):
        return target.isoweekday() in (spec.weekdays or _derived_weekdays(spec.kind))
    override = calendar_rest_override(target, calendar_state)
    if spec.kind == KIND_WORKDAYS:
        base = target.isoweekday() <= 5
        return base if override is None else (not override)
    if spec.kind == KIND_WEEKENDS:
        base = target.isoweekday() >= 6
        return base if override is None else override
    return False


def once_fire_at(spec: TimeSpec) -> datetime | None:
    """单次提醒的绝对触发时刻；非单次或日期缺失返回 ``None``。"""
    if spec.kind != KIND_ONCE or spec.date is None:
        return None
    return datetime.combine(spec.date, _time(spec.hour, spec.minute))


def daily_fire_at(spec: TimeSpec, day: object) -> datetime | None:
    """周期提醒在 ``day`` 当天的触发时刻；日期非法返回 ``None``。"""
    target = coerce_day(day)
    if target is None or spec.kind == KIND_ONCE:
        return None
    return datetime.combine(target, _time(spec.hour, spec.minute))


def evaluate_due(spec: TimeSpec, now: object = None, *, last_fired_day: object = None,
                 once_delivered: object = False, sleeping: object = False,
                 calendar_state: object = None,
                 max_lateness_minutes: object = None) -> DueDecision:
    """到点判定（纯函数）：返回是否该发、原因码与目标时刻。

    - **单次**：到点即发（``sleeping=True`` 也准点穿透静音，只送达这一条）；
      已送达或未到点不重发。
    - **周期**：仅判定**今天**这一次（跨日不重复追发）；当天已发过去重；
      休眠时返回 ``sleep_deferred``（醒来后当日补发）；今天不生效返回 ``not_today``。
    """
    moment = coerce_now(now)
    if spec.kind == KIND_ONCE:
        fire_at = once_fire_at(spec)
        if fire_at is None:
            return DueDecision(fire=False, reason=NOT_TODAY, fire_at=None)
        if once_delivered is True:
            return DueDecision(fire=False, reason=ALREADY_FIRED, fire_at=fire_at)
        if moment < fire_at:
            return DueDecision(fire=False, reason=NOT_YET, fire_at=fire_at)
        return DueDecision(fire=True, reason=DUE, fire_at=fire_at, penetrate_sleep=True)

    today = moment.date()
    if not day_applies(spec, today, calendar_state):
        return DueDecision(fire=False, reason=NOT_TODAY, fire_at=None)
    fire_at = daily_fire_at(spec, today)
    if fire_at is None:  # pragma: no cover - 上面已保证 today 合法
        return DueDecision(fire=False, reason=NOT_TODAY, fire_at=None)
    if moment < fire_at:
        return DueDecision(fire=False, reason=NOT_YET, fire_at=fire_at)
    if coerce_day(last_fired_day) == today:
        return DueDecision(fire=False, reason=ALREADY_FIRED, fire_at=fire_at)
    if sleeping is True:
        return DueDecision(fire=False, reason=SLEEP_DEFERRED, fire_at=fire_at)
    if type(max_lateness_minutes) is int and max_lateness_minutes >= 0:
        if (moment - fire_at) > timedelta(minutes=max_lateness_minutes):
            return DueDecision(fire=False, reason=TOO_LATE, fire_at=fire_at)
    return DueDecision(fire=True, reason=DUE, fire_at=fire_at,
                       catchup=moment - fire_at > timedelta(minutes=1))


# ───────────────────────────── 描述 ─────────────────────────────

_WEEKDAY_LABELS = {1: "一", 2: "二", 3: "三", 4: "四", 5: "五", 6: "六", 7: "日"}


def describe_spec(spec: TimeSpec) -> str:
    """给 ``/remind list`` 用的单行客观描述（只陈述时间规则，不含任何拟人借口）。"""
    clock = spec.clock_text
    if spec.kind == KIND_ONCE:
        day = spec.date.isoformat() if spec.date is not None else "未知日期"
        return f"单次 {day} {clock}"
    if spec.kind == KIND_DAILY:
        return f"每日 {clock}"
    if spec.kind == KIND_WORKDAYS:
        return f"工作日 {clock}"
    if spec.kind == KIND_WEEKENDS:
        return f"周末 {clock}"
    if spec.kind == KIND_WEEKLY:
        labels = "、".join(_WEEKDAY_LABELS.get(day, "?") for day in spec.weekdays)
        return f"每周{labels} {clock}"
    return f"未知周期 {clock}"


__all__ = (
    "ALL_KINDS",
    "ASK_AMBIGUOUS_TIME",
    "ASK_CONFLICT",
    "ASK_EXPIRED",
    "ASK_INVALID_DATE",
    "ASK_INVALID_INPUT",
    "ASK_INVALID_TIME",
    "ASK_MISSING_ANCHOR",
    "ASK_MISSING_TIME",
    "ASK_OUT_OF_RANGE",
    "ASK_UNKNOWN",
    "ASK_WEEKDAY_PASSED",
    "DUE",
    "DueDecision",
    "KIND_DAILY",
    "KIND_ONCE",
    "KIND_WEEKDAYS",
    "KIND_WEEKENDS",
    "KIND_WEEKLY",
    "NOT_TODAY",
    "NOT_YET",
    "ALREADY_FIRED",
    "ParseResult",
    "SLEEP_DEFERRED",
    "TOO_LATE",
    "TimeSpec",
    "build_spec",
    "calendar_rest_override",
    "coerce_day",
    "coerce_now",
    "daily_fire_at",
    "day_applies",
    "describe_spec",
    "evaluate_due",
    "normalize_weekdays",
    "once_fire_at",
    "parse_date_fields",
    "parse_time_expression",
)
