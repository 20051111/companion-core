"""``life_calendar`` 纯代码日历底座（公历 / 农历 / 法定节假日与调休补班）。

设计红线（mods/AGENTS.md + DESIGN.md / LINKAGE.md）：

- **纯标准库**：只使用 ``dataclasses`` / ``datetime`` / ``types`` / ``typing`` 等标准库，
  零第三方依赖、零网络出口、零模型调用。
- **模块级零 IO**：import 本模块不读文件、不写文件、不打日志，不启动任何后台执行体；
  所有函数均为纯计算，不碰磁盘。
- **安全降级**：缺表年份按「周末即休息日、无节假日」处理；超出农历表范围返回 ``None``，
  绝不抛异常。
- **结果不可变且 JSON 友好**：:func:`describe_date` 返回冻结的 ``types.MappingProxyType``，
  字段全部是 ``str`` / ``int`` / ``bool`` / ``list`` 等可直接 ``json.dumps`` 的值。

覆盖范围：

1. 公历日期属性：普通工作日 / 周末 / 法定节假日 / 调休补班（补班日落在周六日也判工作日）；
2. 「今日是否按休息日作息」布尔值（法定节假日与普通周末为 ``True``，调休补班为 ``False``）；
3. 内置中国法定节假日与调休补班年度表（2020–2027，国务院办公厅公开安排），
   支持外部覆盖映射（``holidays_override.yaml`` 由后续 Stage 读入后以 ``Mapping`` 传入）；
4. 农历换算（1900–2099，公开年份压缩表算法）：公历→农历与农历→公历双向；
5. 重要传统节日（春节、除夕、元宵、端午、中秋、冬至、跨年）与
   假期节点（放假前夕、假期首日、假期最后一天、连休中）判定。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date as _date
from datetime import datetime as _datetime
from datetime import timedelta as _timedelta
from types import MappingProxyType
from typing import Mapping

__all__ = [
    "DateDescription",
    "LunarDate",
    "DAY_KIND_WORKDAY",
    "DAY_KIND_WEEKEND",
    "DAY_KIND_HOLIDAY",
    "DAY_KIND_MAKEUP_WORKDAY",
    "NODE_HOLIDAY_EVE",
    "NODE_HOLIDAY_FIRST_DAY",
    "NODE_HOLIDAY_LAST_DAY",
    "NODE_HOLIDAY_MIDDLE",
    "HOLIDAY_TABLE_YEARS",
    "LUNAR_TABLE_YEARS",
    "day_kind",
    "is_rest_day",
    "describe_date",
    "solar_to_lunar",
    "lunar_to_solar",
    "traditional_festival",
    "holiday_nodes",
]

# ---------------------------------------------------------------------- 常量

DAY_KIND_WORKDAY = "workday"
DAY_KIND_WEEKEND = "weekend"
DAY_KIND_HOLIDAY = "holiday"
DAY_KIND_MAKEUP_WORKDAY = "makeup_workday"

NODE_HOLIDAY_EVE = "holiday_eve"
NODE_HOLIDAY_FIRST_DAY = "holiday_first_day"
NODE_HOLIDAY_LAST_DAY = "holiday_last_day"
NODE_HOLIDAY_MIDDLE = "holiday_middle"

#: 法定节假日名称（用于 ``describe_date`` 的 ``holiday_name`` 字段）。
HOLIDAY_NEW_YEAR = "元旦"
HOLIDAY_SPRING_FESTIVAL = "春节"
HOLIDAY_QINGMING = "清明节"
HOLIDAY_LABOUR_DAY = "劳动节"
HOLIDAY_DRAGON_BOAT = "端午节"
HOLIDAY_MID_AUTUMN = "中秋节"
HOLIDAY_NATIONAL_DAY = "国庆节"

#: 传统节日名称（用于 ``traditional_festival`` / ``describe_date`` 的 ``festival`` 字段）。
FESTIVAL_CHUXI = "除夕"
FESTIVAL_SPRING = "春节"
FESTIVAL_LANTERN = "元宵节"
FESTIVAL_DRAGON_BOAT = "端午节"
FESTIVAL_QIXI = "七夕"
FESTIVAL_MID_AUTUMN = "中秋节"
FESTIVAL_CHONGYANG = "重阳节"
FESTIVAL_LABA = "腊八节"
FESTIVAL_WINTER_SOLSTICE = "冬至"
FESTIVAL_NEW_YEAR_EVE = "跨年"

_ONE_DAY = _timedelta(days=1)


# ---------------------------------------------------------------------- 农历年份压缩表
#
# 每年一个整数，公开算法（与 calendar.js / lunar-javascript 一致）：
#   - bit0..bit3   : 闰月月份（0 表示无闰月）；
#   - bit4..bit15  : 1–12 月大小（1 = 大月 30 天，0 = 小月 29 天）；
#   - bit16        : 闰月大小（1 = 大月 30 天，0 = 小月 29 天；无闰月时忽略）。
#
# 覆盖 1900–2099；基准日 1900-01-31 = 农历 1900 年正月初一。

_LUNAR_YEAR_INFOS: tuple[int, ...] = (
    0x04BD8, 0x04AE0, 0x0A570, 0x054D5, 0x0D260, 0x0D950, 0x16554, 0x056A0, 0x09AD0, 0x055D2,  # 1900-1909
    0x04AE0, 0x0A5B6, 0x0A4D0, 0x0D250, 0x1D255, 0x0B540, 0x0D6A0, 0x0ADA2, 0x095B0, 0x14977,  # 1910-1919
    0x04970, 0x0A4B0, 0x0B4B5, 0x06A50, 0x06D40, 0x1AB54, 0x02B60, 0x09570, 0x052F2, 0x04970,  # 1920-1929
    0x06566, 0x0D4A0, 0x0EA50, 0x06E95, 0x05AD0, 0x02B60, 0x186E3, 0x092E0, 0x1C8D7, 0x0C950,  # 1930-1939
    0x0D4A0, 0x1D8A6, 0x0B550, 0x056A0, 0x1A5B4, 0x025D0, 0x092D0, 0x0D2B2, 0x0A950, 0x0B557,  # 1940-1949
    0x06CA0, 0x0B550, 0x15355, 0x04DA0, 0x0A5B0, 0x14573, 0x052B0, 0x0A9A8, 0x0E950, 0x06AA0,  # 1950-1959
    0x0AEA6, 0x0AB50, 0x04B60, 0x0AAE4, 0x0A570, 0x05260, 0x0F263, 0x0D950, 0x05B57, 0x056A0,  # 1960-1969
    0x096D0, 0x04DD5, 0x04AD0, 0x0A4D0, 0x0D4D4, 0x0D250, 0x0D558, 0x0B540, 0x0B6A0, 0x195A6,  # 1970-1979
    0x095B0, 0x049B0, 0x0A974, 0x0A4B0, 0x0B27A, 0x06A50, 0x06D40, 0x0AF46, 0x0AB60, 0x09570,  # 1980-1989
    0x04AF5, 0x04970, 0x064B0, 0x074A3, 0x0EA50, 0x06B58, 0x055C0, 0x0AB60, 0x096D5, 0x092E0,  # 1990-1999
    0x0C960, 0x0D954, 0x0D4A0, 0x0DA50, 0x07552, 0x056A0, 0x0ABB7, 0x025D0, 0x092D0, 0x0CAB5,  # 2000-2009
    0x0A950, 0x0B4A0, 0x0BAA4, 0x0AD50, 0x055D9, 0x04BA0, 0x0A5B0, 0x15176, 0x052B0, 0x0A930,  # 2010-2019
    0x07954, 0x06AA0, 0x0AD50, 0x05B52, 0x04B60, 0x0A6E6, 0x0A4E0, 0x0D260, 0x0EA65, 0x0D530,  # 2020-2029
    0x05AA0, 0x076A3, 0x096D0, 0x04AFB, 0x04AD0, 0x0A4D0, 0x1D0B6, 0x0D250, 0x0D520, 0x0DD45,  # 2030-2039
    0x0B5A0, 0x056D0, 0x055B2, 0x049B0, 0x0A577, 0x0A4B0, 0x0AA50, 0x1B255, 0x06D20, 0x0ADA0,  # 2040-2049
    0x14B63, 0x09370, 0x049F8, 0x04970, 0x064B0, 0x168A6, 0x0EA50, 0x06B20, 0x1A6C4, 0x0AAE0,  # 2050-2059
    0x0A2E0, 0x0D2E3, 0x0C960, 0x0D557, 0x0D4A0, 0x0DA50, 0x05D55, 0x056A0, 0x0A6D0, 0x055D4,  # 2060-2069
    0x052D0, 0x0A9B8, 0x0A950, 0x0B4A0, 0x0B6A6, 0x0AD50, 0x055A0, 0x0ABA4, 0x0A5B0, 0x052B0,  # 2070-2079
    0x0B273, 0x06930, 0x07337, 0x06AA0, 0x0AD50, 0x14B55, 0x04B60, 0x0A570, 0x054E4, 0x0D160,  # 2080-2089
    0x0E968, 0x0D520, 0x0DAA0, 0x16AA6, 0x056D0, 0x04AE0, 0x0A9D4, 0x0A2D0, 0x0D150, 0x0F252,  # 2090-2099
)

_LUNAR_BASE_YEAR = 1900
_LUNAR_BASE_DATE = _date(1900, 1, 31)  # 农历 1900 年正月初一
# 表共 200 项，对应农历 1900–2099 年。
_LUNAR_MAX_YEAR = _LUNAR_BASE_YEAR + len(_LUNAR_YEAR_INFOS) - 1  # 2099

#: 农历表覆盖的公历年份区间（左闭右闭，按正月初一所在公历年计）。
LUNAR_TABLE_YEARS: tuple[int, int] = (_LUNAR_BASE_YEAR, _LUNAR_MAX_YEAR)

# 农历月份 / 日的中文名（纯展示用）。
_LUNAR_MONTH_NAMES = ("正", "二", "三", "四", "五", "六", "七", "八", "九", "十", "冬", "腊")
_LUNAR_DAY_PREFIXES = ("初", "十", "廿", "卅")
_LUNAR_DAY_NUMS = ("一", "二", "三", "四", "五", "六", "七", "八", "九", "十")


def _lunar_year_days(year: int) -> int:
    """农历 ``year`` 全年天数（含闰月）。"""
    total = 348  # 12 个小月
    info = _LUNAR_YEAR_INFOS[year - _LUNAR_BASE_YEAR]
    for mask in (0x8000, 0x4000, 0x2000, 0x1000, 0x800, 0x400, 0x200, 0x100, 0x80, 0x40, 0x20, 0x10):
        if info & mask:
            total += 1
    leap = _lunar_leap_month(year)
    if leap:
        total += _lunar_leap_days(year)
    return total


def _lunar_leap_month(year: int) -> int:
    """闰月月份（0 表示无闰月）。"""
    return _LUNAR_YEAR_INFOS[year - _LUNAR_BASE_YEAR] & 0xF


def _lunar_leap_days(year: int) -> int:
    """闰月天数（无闰月返回 0）。"""
    if not _lunar_leap_month(year):
        return 0
    return 30 if _LUNAR_YEAR_INFOS[year - _LUNAR_BASE_YEAR] & 0x10000 else 29


def _lunar_month_days(year: int, month: int) -> int:
    """农历 ``year`` 年 ``month`` 月（1–12，不含闰月）天数。"""
    info = _LUNAR_YEAR_INFOS[year - _LUNAR_BASE_YEAR]
    return 30 if info & (0x10000 >> month) else 29


def _lunar_month_name(month: int, is_leap: bool) -> str:
    return ("闰" if is_leap else "") + _LUNAR_MONTH_NAMES[month - 1] + "月"


def _lunar_day_name(day: int) -> str:
    if day == 10:
        return "初十"
    if day == 20:
        return "二十"
    if day == 30:
        return "三十"
    prefix = _LUNAR_DAY_PREFIXES[(day - 1) // 10]
    return prefix + _LUNAR_DAY_NUMS[(day - 1) % 10]


@dataclass(frozen=True, slots=True)
class LunarDate:
    """农历日期（``year`` / ``month`` / ``day`` 均为农历数值；``is_leap_month`` 是否闰月）。"""

    year: int
    month: int
    day: int
    is_leap_month: bool = False

    @property
    def month_name(self) -> str:
        return _lunar_month_name(self.month, self.is_leap_month)

    @property
    def day_name(self) -> str:
        return _lunar_day_name(self.day)

    def to_dict(self) -> dict:
        return {
            "year": self.year,
            "month": self.month,
            "day": self.day,
            "is_leap_month": self.is_leap_month,
            "month_name": self.month_name,
            "day_name": self.day_name,
        }


def _coerce_date(value: object) -> _date | None:
    """宽松接受 ``date`` / ``datetime`` / ISO 字符串；其余返回 ``None``。"""
    if isinstance(value, _datetime):
        return value.date()
    if isinstance(value, _date):
        return value
    if isinstance(value, str):
        try:
            return _date.fromisoformat(value.strip())
        except ValueError:
            return None
    return None


def _in_lunar_range(year: int) -> bool:
    return _LUNAR_BASE_YEAR <= year <= _LUNAR_MAX_YEAR


def solar_to_lunar(day: object) -> LunarDate | None:
    """公历 → 农历；超出表范围（1900-01-31 之前或 2099 年农历结束之后）返回 ``None``。"""
    target = _coerce_date(day)
    if target is None or target < _LUNAR_BASE_DATE:
        return None
    offset = (target - _LUNAR_BASE_DATE).days

    year = _LUNAR_BASE_YEAR
    while year <= _LUNAR_MAX_YEAR:
        days = _lunar_year_days(year)
        if offset < days:
            break
        offset -= days
        year += 1
    else:
        return None  # 超出 2099 年农历年末

    leap = _lunar_leap_month(year)
    month = 1
    is_leap = False
    while month <= 12:
        span = _lunar_leap_days(year) if is_leap else _lunar_month_days(year, month)
        if offset < span:
            break
        offset -= span
        if leap == month and not is_leap:
            is_leap = True
        else:
            if is_leap:
                is_leap = False
            month += 1
    else:  # pragma: no cover - 年长度与月长度一致，不会走到
        return None
    return LunarDate(year=year, month=month, day=offset + 1, is_leap_month=is_leap)


def lunar_to_solar(
    year: object,
    month: object,
    day: object,
    is_leap_month: object = False,
) -> _date | None:
    """农历 → 公历；参数非法或超出表范围返回 ``None``。

    ``is_leap_month`` 为真且该年无对应闰月时返回 ``None``（不静默落到普通月）。
    """
    if isinstance(year, bool) or isinstance(month, bool) or isinstance(day, bool):
        return None
    try:
        y, m, d = int(year), int(month), int(day)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    leap = bool(is_leap_month)
    if not _in_lunar_range(y) or not 1 <= m <= 12 or d < 1:
        return None
    actual_leap = _lunar_leap_month(y)
    if leap and actual_leap != m:
        return None
    max_day = _lunar_leap_days(y) if leap else _lunar_month_days(y, m)
    if d > max_day:
        return None

    offset = sum(_lunar_year_days(item) for item in range(_LUNAR_BASE_YEAR, y))
    for current in range(1, m):
        offset += _lunar_month_days(y, current)
        if actual_leap == current:
            offset += _lunar_leap_days(y)
    if leap:
        offset += _lunar_month_days(y, m)
    offset += d - 1
    return _LUNAR_BASE_DATE + _timedelta(days=offset)


# ---------------------------------------------------------------------- 法定节假日与调休补班年度表
#
# 依据国务院办公厅历年《部分节假日安排的通知》整理（2020–2027）。
# 每条记录：``(起, 止, 节日名)``，起止均为公历 ``(月, 日)``，区间闭区间。
# 调休补班：``(月, 日)`` 列表，落在周六日也按工作日处理。
#
# 缺表年份（不在 ``_HOLIDAY_TABLE`` 内）安全降级为「周末即休息日、无节假日」。

def _d(month: int, day: int) -> tuple[int, int]:
    return (month, day)


#: ``{年份: {"holidays": [((月,日), (月,日), 名称), ...], "makeup": [(月,日), ...]}}``
_HOLIDAY_TABLE: dict[int, dict[str, object]] = {
    2020: {
        "holidays": [
            (_d(1, 1), _d(1, 1), HOLIDAY_NEW_YEAR),
            (_d(1, 24), _d(1, 30), HOLIDAY_SPRING_FESTIVAL),
            (_d(4, 4), _d(4, 6), HOLIDAY_QINGMING),
            (_d(5, 1), _d(5, 5), HOLIDAY_LABOUR_DAY),
            (_d(6, 25), _d(6, 27), HOLIDAY_DRAGON_BOAT),
            (_d(10, 1), _d(10, 8), HOLIDAY_NATIONAL_DAY),  # 与中秋连休
        ],
        "makeup": [_d(1, 19), _d(4, 26), _d(5, 9), _d(6, 28), _d(9, 27), _d(10, 10)],
    },
    2021: {
        "holidays": [
            (_d(1, 1), _d(1, 3), HOLIDAY_NEW_YEAR),
            (_d(2, 11), _d(2, 17), HOLIDAY_SPRING_FESTIVAL),
            (_d(4, 3), _d(4, 5), HOLIDAY_QINGMING),
            (_d(5, 1), _d(5, 5), HOLIDAY_LABOUR_DAY),
            (_d(6, 12), _d(6, 14), HOLIDAY_DRAGON_BOAT),
            (_d(9, 19), _d(9, 21), HOLIDAY_MID_AUTUMN),
            (_d(10, 1), _d(10, 7), HOLIDAY_NATIONAL_DAY),
        ],
        "makeup": [_d(2, 7), _d(2, 20), _d(4, 25), _d(5, 8), _d(9, 18), _d(9, 26), _d(10, 9)],
    },
    2022: {
        "holidays": [
            (_d(1, 1), _d(1, 3), HOLIDAY_NEW_YEAR),
            (_d(1, 31), _d(2, 6), HOLIDAY_SPRING_FESTIVAL),
            (_d(4, 3), _d(4, 5), HOLIDAY_QINGMING),
            (_d(4, 30), _d(5, 4), HOLIDAY_LABOUR_DAY),
            (_d(6, 3), _d(6, 5), HOLIDAY_DRAGON_BOAT),
            (_d(9, 10), _d(9, 12), HOLIDAY_MID_AUTUMN),
            (_d(10, 1), _d(10, 7), HOLIDAY_NATIONAL_DAY),
        ],
        "makeup": [_d(1, 29), _d(1, 30), _d(4, 2), _d(4, 24), _d(5, 7), _d(10, 8), _d(10, 9)],
    },
    2023: {
        "holidays": [
            (_d(1, 1), _d(1, 2), HOLIDAY_NEW_YEAR),  # 2022-12-31 亦休，见跨年特例
            (_d(1, 21), _d(1, 27), HOLIDAY_SPRING_FESTIVAL),
            (_d(4, 5), _d(4, 5), HOLIDAY_QINGMING),
            (_d(4, 29), _d(5, 3), HOLIDAY_LABOUR_DAY),
            (_d(6, 22), _d(6, 24), HOLIDAY_DRAGON_BOAT),
            (_d(9, 29), _d(10, 6), HOLIDAY_NATIONAL_DAY),  # 中秋国庆连休
        ],
        "makeup": [_d(1, 28), _d(1, 29), _d(4, 23), _d(5, 6), _d(6, 25), _d(10, 7), _d(10, 8)],
    },
    2024: {
        "holidays": [
            (_d(1, 1), _d(1, 1), HOLIDAY_NEW_YEAR),
            (_d(2, 10), _d(2, 17), HOLIDAY_SPRING_FESTIVAL),
            (_d(4, 4), _d(4, 6), HOLIDAY_QINGMING),
            (_d(5, 1), _d(5, 5), HOLIDAY_LABOUR_DAY),
            (_d(6, 8), _d(6, 10), HOLIDAY_DRAGON_BOAT),
            (_d(9, 15), _d(9, 17), HOLIDAY_MID_AUTUMN),
            (_d(10, 1), _d(10, 7), HOLIDAY_NATIONAL_DAY),
        ],
        "makeup": [_d(2, 4), _d(2, 18), _d(4, 7), _d(4, 28), _d(5, 11), _d(9, 14), _d(9, 29), _d(10, 12)],
    },
    2025: {
        "holidays": [
            (_d(1, 1), _d(1, 1), HOLIDAY_NEW_YEAR),
            (_d(1, 28), _d(2, 4), HOLIDAY_SPRING_FESTIVAL),
            (_d(4, 4), _d(4, 6), HOLIDAY_QINGMING),
            (_d(5, 1), _d(5, 5), HOLIDAY_LABOUR_DAY),
            (_d(5, 31), _d(6, 2), HOLIDAY_DRAGON_BOAT),
            (_d(10, 1), _d(10, 8), HOLIDAY_NATIONAL_DAY),  # 与中秋连休
        ],
        "makeup": [_d(1, 26), _d(2, 8), _d(4, 27), _d(9, 28), _d(10, 11)],
    },
    2026: {
        "holidays": [
            (_d(1, 1), _d(1, 3), HOLIDAY_NEW_YEAR),
            (_d(2, 15), _d(2, 23), HOLIDAY_SPRING_FESTIVAL),
            (_d(4, 4), _d(4, 6), HOLIDAY_QINGMING),
            (_d(5, 1), _d(5, 5), HOLIDAY_LABOUR_DAY),
            (_d(6, 19), _d(6, 21), HOLIDAY_DRAGON_BOAT),
            (_d(9, 25), _d(9, 27), HOLIDAY_MID_AUTUMN),
            (_d(10, 1), _d(10, 7), HOLIDAY_NATIONAL_DAY),
        ],
        "makeup": [_d(1, 4), _d(2, 14), _d(2, 28), _d(5, 9), _d(9, 20), _d(10, 10)],
    },
    2027: {
        "holidays": [
            (_d(1, 1), _d(1, 3), HOLIDAY_NEW_YEAR),
            (_d(2, 5), _d(2, 11), HOLIDAY_SPRING_FESTIVAL),
            (_d(4, 3), _d(4, 5), HOLIDAY_QINGMING),
            (_d(5, 1), _d(5, 5), HOLIDAY_LABOUR_DAY),
            (_d(6, 9), _d(6, 11), HOLIDAY_DRAGON_BOAT),
            (_d(9, 15), _d(9, 17), HOLIDAY_MID_AUTUMN),
            (_d(10, 1), _d(10, 7), HOLIDAY_NATIONAL_DAY),
        ],
        "makeup": [_d(2, 6), _d(2, 13)],
    },
}

#: 跨年假期特例：上一年度安排的假期延伸进本表未覆盖的次年 1 月。
#: ``{(年, 月, 日): 节日名}``（只登记无法由当年区间表达的零散日期）。
_CROSS_YEAR_HOLIDAYS: dict[tuple[int, int, int], str] = {
    (2022, 12, 31): HOLIDAY_NEW_YEAR,  # 2023 年元旦假期（2022-12-31 至 2023-01-02）
}

#: 内置表覆盖的公历年份区间。
HOLIDAY_TABLE_YEARS: tuple[int, int] = (min(_HOLIDAY_TABLE), max(_HOLIDAY_TABLE))


@dataclass(frozen=True, slots=True)
class _HolidaySpan:
    start: _date
    end: _date
    name: str


def _expand_builtin_table() -> tuple[frozenset[_date], dict[_date, str], tuple[_HolidaySpan, ...]]:
    holidays: dict[_date, str] = {}
    makeup: set[_date] = set()
    spans: list[_HolidaySpan] = []
    for year, block in _HOLIDAY_TABLE.items():
        for start_md, end_md, name in block["holidays"]:  # type: ignore[index]
            start = _date(year, start_md[0], start_md[1])
            end = _date(year, end_md[0], end_md[1])
            spans.append(_HolidaySpan(start, end, name))
            cursor = start
            while cursor <= end:
                holidays[cursor] = name
                cursor += _ONE_DAY
        for month, day in block["makeup"]:  # type: ignore[index]
            makeup.add(_date(year, month, day))
    for (year, month, day), name in _CROSS_YEAR_HOLIDAYS.items():
        holidays[_date(year, month, day)] = name
    return frozenset(makeup), holidays, tuple(spans)


_MAKEUP_DATES, _HOLIDAY_NAMES, _HOLIDAY_SPANS = _expand_builtin_table()


def _parse_md(value: object) -> tuple[int, int] | None:
    """解析覆盖表里的日期键：支持 ``MM-DD`` / ``YYYY-MM-DD`` 字符串与 ``date``。"""
    coerced = _coerce_date(value)
    if coerced is not None:
        return (coerced.month, coerced.day)
    if isinstance(value, str):
        text = value.strip()
        if len(text) == 5 and text[2] == "-":
            try:
                month, day = int(text[:2]), int(text[3:])
                _date(2000, month, day)  # 借闰年校验月日合法性
                return (month, day)
            except ValueError:
                return None
    return None


def _override_entries(
    overrides: Mapping | None,
    target: _date,
) -> tuple[dict[_date, str], set[_date], tuple[_HolidaySpan, ...]]:
    """把外部覆盖映射解析成「目标日期附近」的节假日 / 补班信息。

    支持的覆盖映射形态（键名宽松识别）::

        {
          "holidays": {"01-01": "元旦", "2026-10-01": "国庆节", ...},
          "makeup_workdays": ["01-04", "2026-02-14", ...],
          # 可选：显式区间（优先级高于单日期键）
          "spans": [{"start": "2026-10-01", "end": "2026-10-07", "name": "国庆节"}],
          # 可选：取消内置节假日 / 补班（还原为普通日）
          "cancel_holidays": ["10-03", ...],
          "cancel_makeup_workdays": ["02-14", ...],
        }

    只提取与 ``target`` 同年（或前一年 12 月 / 后一年 1 月，用于跨年节点判定）的条目；
    非法条目静默忽略，绝不抛异常。
    """
    if not isinstance(overrides, Mapping):
        return {}, set(), ()

    years = (target.year - 1, target.year, target.year + 1)

    def relevant(md: tuple[int, int]) -> list[_date]:
        result = []
        for year in years:
            try:
                result.append(_date(year, md[0], md[1]))
            except ValueError:
                continue
        return result

    def iter_dates(raw: object):
        if isinstance(raw, Mapping):
            keys = list(raw.keys())
        elif isinstance(raw, (list, tuple, set, frozenset)):
            keys = list(raw)
        else:
            return
        for item in keys:
            md = _parse_md(item)
            if md is None:
                continue
            yield item, md

    holidays: dict[_date, str] = {}
    makeup: set[_date] = set()
    spans: list[_HolidaySpan] = []

    raw_holidays = None
    for key in ("holidays", "holiday", "rest_days", "days_off"):
        if key in overrides:
            raw_holidays = overrides[key]
            break
    if isinstance(raw_holidays, Mapping):
        for item, md in iter_dates(raw_holidays):
            name = raw_holidays[item]
            if not isinstance(name, str) or not name.strip():
                name = "法定节假日"
            for day in relevant(md):
                holidays[day] = name.strip() if isinstance(name, str) else "法定节假日"
    elif isinstance(raw_holidays, (list, tuple, set, frozenset)):
        for _item, md in iter_dates(raw_holidays):
            for day in relevant(md):
                holidays[day] = "法定节假日"

    for key in ("makeup_workdays", "makeup", "workdays", "workday_overrides"):
        if key in overrides:
            for _item, md in iter_dates(overrides[key]):
                makeup.update(relevant(md))
            break

    raw_spans = overrides.get("spans")
    if isinstance(raw_spans, (list, tuple)):
        for entry in raw_spans:
            if not isinstance(entry, Mapping):
                continue
            start = _coerce_date(entry.get("start"))
            end = _coerce_date(entry.get("end"))
            name = entry.get("name")
            if start is None or end is None or end < start:
                continue
            if not (start.year in years or end.year in years):
                continue
            label = name.strip() if isinstance(name, str) and name.strip() else "法定节假日"
            spans.append(_HolidaySpan(start, end, label))
            cursor = start
            while cursor <= end:
                holidays[cursor] = label
                cursor += _ONE_DAY

    for key in ("cancel_holidays", "cancel_holiday"):
        if key in overrides:
            for _item, md in iter_dates(overrides[key]):
                for day in relevant(md):
                    holidays[day] = ""  # 空串 = 显式取消
                    makeup.discard(day)
    for key in ("cancel_makeup_workdays", "cancel_makeup"):
        if key in overrides:
            for _item, md in iter_dates(overrides[key]):
                for day in relevant(md):
                    makeup.discard(day)
    return holidays, makeup, tuple(spans)


# ---------------------------------------------------------------------- 日期属性判定


@dataclass(frozen=True, slots=True)
class _DayInfo:
    kind: str
    holiday_name: str | None
    rest_day: bool
    overridden: bool


def _day_info(target: _date, overrides: Mapping | None) -> _DayInfo:
    over_holidays, over_makeup, _ = _override_entries(overrides, target)
    if target in over_holidays or target in over_makeup:
        name = over_holidays.get(target)
        if name == "":
            # 显式取消：退回普通日 / 周末判定
            kind = DAY_KIND_WEEKEND if target.weekday() >= 5 else DAY_KIND_WORKDAY
            return _DayInfo(kind, None, kind == DAY_KIND_WEEKEND, True)
        if target in over_makeup and not name:
            return _DayInfo(DAY_KIND_MAKEUP_WORKDAY, None, False, True)
        if name:
            return _DayInfo(DAY_KIND_HOLIDAY, name, True, True)
        return _DayInfo(DAY_KIND_MAKEUP_WORKDAY, None, False, True)

    if target in _MAKEUP_DATES:
        return _DayInfo(DAY_KIND_MAKEUP_WORKDAY, None, False, False)
    if target in _HOLIDAY_NAMES:
        return _DayInfo(DAY_KIND_HOLIDAY, _HOLIDAY_NAMES[target], True, False)
    if target.weekday() >= 5:
        return _DayInfo(DAY_KIND_WEEKEND, None, True, False)
    return _DayInfo(DAY_KIND_WORKDAY, None, False, False)


def day_kind(day: object, overrides: Mapping | None = None) -> str | None:
    """返回日期属性：``workday`` / ``weekend`` / ``holiday`` / ``makeup_workday``。

    调休补班优先级最高（即使落在周六日也判为工作日）；非法输入返回 ``None``。
    """
    target = _coerce_date(day)
    if target is None:
        return None
    return _day_info(target, overrides).kind


def is_rest_day(day: object, overrides: Mapping | None = None) -> bool | None:
    """「今日是否按休息日作息」：法定节假日与普通周末为 ``True``，调休补班为 ``False``。"""
    target = _coerce_date(day)
    if target is None:
        return None
    return _day_info(target, overrides).rest_day


# ---------------------------------------------------------------------- 传统节日


def _winter_solstice(year: int) -> _date | None:
    """冬至近似公式（21 世纪 12/21 或 12/22；1901–2099 内误差 ≤ 1 天，足够节点提示用）。

    公式：``day = floor(Y * 0.2422 + 21.94) - floor(Y / 4)``，``Y`` 为年份后两位。
    """
    if not 1901 <= year <= 2099:
        return None
    short = year % 100
    day = int(short * 0.2422 + 21.94) - short // 4
    # 已知例外（通用近似公式的修正项，公开历法资料）：
    if year == 2021:
        day -= 1
    try:
        return _date(year, 12, day)
    except ValueError:  # pragma: no cover
        return None


def traditional_festival(day: object, overrides: Mapping | None = None) -> str | None:
    """重要传统节日判定；普通日返回 ``None``（冷门小节一律忽略）。

    覆盖：除夕、春节、元宵、端午、中秋、冬至、跨年（12-31）。
    除夕优先于春节（同一天不会重复）；法定节假日名与节日名相互独立。
    """
    target = _coerce_date(day)
    if target is None:
        return None
    if target.month == 12 and target.day == 31:
        return FESTIVAL_NEW_YEAR_EVE

    solstice = _winter_solstice(target.year)
    if solstice is not None and target == solstice:
        return FESTIVAL_WINTER_SOLSTICE

    lunar = solar_to_lunar(target)
    if lunar is None:
        return None
    if lunar.month == 1 and lunar.day == 1 and not lunar.is_leap_month:
        return FESTIVAL_SPRING
    if lunar.month == 1 and lunar.day == 15 and not lunar.is_leap_month:
        return FESTIVAL_LANTERN
    if lunar.month == 5 and lunar.day == 5 and not lunar.is_leap_month:
        return FESTIVAL_DRAGON_BOAT
    if lunar.month == 8 and lunar.day == 15 and not lunar.is_leap_month:
        return FESTIVAL_MID_AUTUMN
    # 除夕 = 农历正月初一前一天（腊月廿九或三十，依当年腊月大小而定）。
    next_day = solar_to_lunar(target + _ONE_DAY)
    if next_day is not None and next_day.month == 1 and next_day.day == 1 and not next_day.is_leap_month:
        return FESTIVAL_CHUXI
    return None


# ---------------------------------------------------------------------- 假期节点


def _collect_spans(overrides: Mapping | None, target: _date) -> tuple[_HolidaySpan, ...]:
    _, _, extra = _override_entries(overrides, target)
    if not extra:
        return _HOLIDAY_SPANS
    return _HOLIDAY_SPANS + extra


def holiday_nodes(day: object, overrides: Mapping | None = None) -> tuple[str, ...]:
    """假期节点判定，可能同时命中多个标签（顺序固定）：

    - ``holiday_eve``：放假前夕（明天是某段假期首日，且今天不休该段假）；
    - ``holiday_first_day``：假期首日；
    - ``holiday_last_day``：假期最后一天；
    - ``holiday_middle``：连休中（非首非尾的假期日）。

    普通日返回空元组。调休补班日不算连休中（即使被假期包围）。
    """
    target = _coerce_date(day)
    if target is None:
        return ()
    info = _day_info(target, overrides)
    spans = _collect_spans(overrides, target)
    nodes: list[str] = []

    if info.kind == DAY_KIND_HOLIDAY:
        for span in spans:
            if span.start <= target <= span.end and span.name == info.holiday_name:
                if target == span.start:
                    nodes.append(NODE_HOLIDAY_FIRST_DAY)
                if target == span.end:
                    nodes.append(NODE_HOLIDAY_LAST_DAY)
                if span.start < target < span.end:
                    nodes.append(NODE_HOLIDAY_MIDDLE)

    tomorrow = target + _ONE_DAY
    tomorrow_info = _day_info(tomorrow, overrides)
    if tomorrow_info.kind == DAY_KIND_HOLIDAY and info.kind != DAY_KIND_HOLIDAY:
        for span in spans:
            if span.start == tomorrow and span.name == tomorrow_info.holiday_name:
                nodes.append(NODE_HOLIDAY_EVE)
                break
    return tuple(nodes)


# ---------------------------------------------------------------------- 统一入口


class DateDescription(Mapping):
    """不可变的日期描述结果（``Mapping`` 视图，字段全部 JSON 友好）。

    字段一览：

    ================ =====================================================
    ``date``         ISO 公历日期字符串
    ``weekday``      0=周一 … 6=周日
    ``weekday_name`` 中文星期名（如 ``周三``）
    ``day_kind``     ``workday`` / ``weekend`` / ``holiday`` / ``makeup_workday``
    ``is_rest_day``  是否按休息日作息
    ``holiday_name`` 法定节假日名（无则 ``None``）
    ``festival``     重要传统节日名（无则 ``None``）
    ``holiday_nodes`` 假期节点标签列表（可能为空）
    ``lunar``        农历信息 dict；超出表范围为 ``None``
    ``lunar_text``   农历简述（如 ``正月初一`` / ``闰二月十五``）；无表为 ``None``
    ``overridden``   本次判定是否使用了外部覆盖映射
    ================ =====================================================
    """

    __slots__ = ("_data",)

    _WEEKDAY_NAMES = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")

    def __init__(self, target: _date, overrides: Mapping | None = None) -> None:
        info = _day_info(target, overrides)
        lunar = solar_to_lunar(target)
        nodes = holiday_nodes(target, overrides)
        lunar_dict = lunar.to_dict() if lunar is not None else None
        data = {
            "date": target.isoformat(),
            "weekday": target.weekday(),
            "weekday_name": self._WEEKDAY_NAMES[target.weekday()],
            "day_kind": info.kind,
            "is_rest_day": info.rest_day,
            "holiday_name": info.holiday_name,
            "festival": traditional_festival(target, overrides),
            "holiday_nodes": list(nodes),
            "lunar": lunar_dict,
            "lunar_text": (lunar.month_name + lunar.day_name) if lunar is not None else None,
            "overridden": info.overridden,
        }
        object.__setattr__(self, "_data", MappingProxyType(data))

    # -- Mapping 协议 -------------------------------------------------
    def __getitem__(self, key: str):
        return self._data[key]

    def __iter__(self):
        return iter(self._data)

    def __len__(self) -> int:
        return len(self._data)

    def __repr__(self) -> str:  # pragma: no cover - 调试便利
        return f"DateDescription({dict(self._data)!r})"

    def __setattr__(self, name: str, value: object) -> None:
        raise AttributeError("DateDescription is immutable")

    # -- 便捷属性 -----------------------------------------------------
    @property
    def date(self) -> _date:
        return _date.fromisoformat(self._data["date"])

    @property
    def day_kind(self) -> str:
        return self._data["day_kind"]

    @property
    def is_rest_day(self) -> bool:
        return self._data["is_rest_day"]

    @property
    def holiday_name(self) -> str | None:
        return self._data["holiday_name"]

    @property
    def festival(self) -> str | None:
        return self._data["festival"]

    @property
    def lunar(self) -> LunarDate | None:
        raw = self._data["lunar"]
        if raw is None:
            return None
        return LunarDate(year=raw["year"], month=raw["month"], day=raw["day"],
                         is_leap_month=raw["is_leap_month"])

    @property
    def lunar_text(self) -> str | None:
        return self._data["lunar_text"]

    @property
    def holiday_nodes(self) -> tuple[str, ...]:
        return tuple(self._data["holiday_nodes"])

    def to_dict(self) -> dict:
        """返回普通 dict 深拷贝（``list`` / ``dict`` 字段已复制，可安全修改）。"""
        result = dict(self._data)
        result["holiday_nodes"] = list(self._data["holiday_nodes"])
        if self._data["lunar"] is not None:
            result["lunar"] = dict(self._data["lunar"])
        return result


def describe_date(day: object, overrides: Mapping | None = None) -> DateDescription | None:
    """统一入口：描述某天的公历 / 农历 / 节假日 / 调休 / 传统节日 / 假期节点。

    ``day`` 接受 ``datetime.date`` / ``datetime.datetime`` / ISO ``YYYY-MM-DD`` 字符串；
    非法输入返回 ``None``（绝不抛异常）。

    ``overrides`` 为可选的外部覆盖映射（后续由 ``holidays_override.yaml`` 读入），
    结构见 :func:`_override_entries` 文档字符串。
    """
    target = _coerce_date(day)
    if target is None:
        return None
    return DateDescription(target, overrides)
