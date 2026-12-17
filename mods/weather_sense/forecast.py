"""``weather_sense`` 气象解析归一层（Stage 2 · 纯函数业务层）。

职责边界（严格）：

- **纯函数**：只做「受控 Open-Meteo ``/v1/forecast`` 响应 → 今 / 明 / 昨客观气象 + 连续阴雨日数」
  的解析与归一，**零 IO、零日志、零网络、零时钟**；
- **异常不外泄**：``parse_forecast`` 对任何输入（含被篡改 / 截断 / 类型错乱的第三方正文）
  一律整体返回 ``None``，**绝不部分解析、绝不抛异常**；上层据此降级为「沿用旧缓存 / 无数据」；
- **零依赖**：只用标准库，不 import ``app``、不 import 其它 mod、不起任何后台执行体；
- **不进静态头部**：本模块产出的任何事实都只允许经动态区尾部注入，**绝不进**
  ``system_instruction``；
- **零虚构编造**：只归一客观数值与 WMO 天气代码，不生成任何主观描述、线下经历或情绪借口；
  无数据即 ``None``（No-Anchor, No-Speak）。

术语口径：

- ``DayFacts``：单日客观气象（日期 / 气温 / 体感 / 降水 / 最大风速 / 湿度 / WMO 代码 / 是否阴雨）；
- ``Forecast``：今 + 明 + 昨（可选）+ 连续阴雨日数 + 今日较昨日同档位温差；
- ``is_grey``：阴雨判定 —— WMO 代码命中 ``OVERCAST_CODES`` **或** 当日降水
  ``>= GREY_PRECIPITATION_MM``。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date as _calendar_date
from math import isfinite

__all__ = [
    "GREY_PRECIPITATION_MM",
    "MAX_PAST_DAYS",
    "OVERCAST_CODES",
    "WEATHER_CODE_MAX",
    "WEATHER_CODE_MIN",
    "DayFacts",
    "Forecast",
    "is_grey",
    "parse_forecast",
]

#: WMO 天气代码合法范围（与 ``params.py`` 保持一致）。
WEATHER_CODE_MIN = 0
WEATHER_CODE_MAX = 99

#: 阴雨判定：当日降水量达到该毫米数即视为阴雨（即使代码只是阴天）。
GREY_PRECIPITATION_MM = 1.0

#: ``past_days`` 允许的最大值（与 ``net.build_forecast_url`` 的 0..16 口径一致）。
MAX_PAST_DAYS = 16

#: 阴 / 雾 / 毛毛雨 / 雨 / 冻雨 / 雪 / 阵雨阵雪 / 雷暴（含冰雹）的 WMO 代码集合。
#: 晴（0）、少云（1）、多云（2）**不在**其中。
OVERCAST_CODES = frozenset({
    3,
    45, 48,
    51, 53, 55, 56, 57,
    61, 63, 65, 66, 67,
    71, 73, 75, 77,
    80, 81, 82, 85, 86,
    95, 96, 99,
})

#: ``daily`` 中各客观量的候选字段名（按优先级；同组至少要有一个存在且合法）。
_TEMPERATURE_MAX_KEYS = ("temperature_2m_max",)
_TEMPERATURE_MIN_KEYS = ("temperature_2m_min",)
_APPARENT_MAX_KEYS = ("apparent_temperature_max",)
_APPARENT_MIN_KEYS = ("apparent_temperature_min",)
_PRECIPITATION_KEYS = ("precipitation_sum",)
_WIND_MAX_KEYS = ("wind_speed_10m_max", "windspeed_10m_max")
_HUMIDITY_KEYS = ("relative_humidity_2m_max", "relative_humidity_2m_mean", "relative_humidity_2m")
_WEATHER_CODE_KEYS = ("weather_code", "weathercode")

_NUMBER_FIELDS = (
    "temp_max",
    "temp_min",
    "apparent_max",
    "apparent_min",
    "precipitation_mm",
    "wind_max_kmh",
    "humidity_max",
)


# --------------------------------------------------------------------------- 原子校验


def _is_int(value: object) -> bool:
    """真 ``int``；``bool`` 是 ``int`` 子类，必须显式排除。"""
    return type(value) is int


def _finite_number(value: object) -> bool:
    """有限数值；拒绝 ``bool`` / 字符串 / ``None`` / ``nan`` / ``inf``。"""
    return type(value) in (int, float) and isfinite(value)


def _is_valid_date(value: object) -> bool:
    """严格的 ``YYYY-MM-DD`` 且必须为真实日历日。"""
    if type(value) is not str or len(value) != 10:
        return False
    if value[4] != "-" or value[7] != "-":
        return False
    year, month, day = value[:4], value[5:7], value[8:10]
    if not (year.isdigit() and month.isdigit() and day.isdigit()):
        return False
    if not (year.isascii() and month.isascii() and day.isascii()):
        return False
    try:
        _calendar_date(int(year), int(month), int(day))
    except ValueError:
        return False
    return True


def is_grey(code: object, precipitation_mm: object) -> bool:
    """阴雨判定（纯函数，永不抛异常）：代码命中 ``OVERCAST_CODES`` 或降水达到阈值。

    入参类型非法时一律返回 ``False``（由调用方在解析阶段先行严格校验）。
    """
    try:
        if _is_int(code) and code in OVERCAST_CODES:
            return True
        if _finite_number(precipitation_mm) and float(precipitation_mm) >= GREY_PRECIPITATION_MM:
            return True
    except Exception:
        return False
    return False


# --------------------------------------------------------------------------- 数据结构


@dataclass(frozen=True, slots=True)
class DayFacts:
    """单日客观气象（全部数值字段必须为有限数值，非法即 ``ValueError``）。"""

    date: str
    temp_max: float
    temp_min: float
    apparent_max: float
    apparent_min: float
    precipitation_mm: float
    wind_max_kmh: float
    humidity_max: float
    weather_code: int
    is_grey: bool

    def __post_init__(self) -> None:
        if not _is_valid_date(self.date):
            raise ValueError("DayFacts.date must be a real YYYY-MM-DD calendar day")
        for name in _NUMBER_FIELDS:
            value = getattr(self, name)
            if not _finite_number(value):
                raise ValueError(f"DayFacts.{name} must be a finite number")
            object.__setattr__(self, name, float(value))
        if not _is_int(self.weather_code) or not WEATHER_CODE_MIN <= self.weather_code <= WEATHER_CODE_MAX:
            raise ValueError("DayFacts.weather_code must be an int within the WMO range")
        if type(self.is_grey) is not bool:
            raise ValueError("DayFacts.is_grey must be a bool")


@dataclass(frozen=True, slots=True)
class Forecast:
    """今 / 明 / 昨（可选）客观气象 + 连续阴雨日数 + 今日较昨日同档位温差。"""

    today: DayFacts
    tomorrow: DayFacts
    yesterday: DayFacts | None
    overcast_streak_days: int
    delta_max: float | None
    delta_min: float | None

    def __post_init__(self) -> None:
        if not isinstance(self.today, DayFacts) or not isinstance(self.tomorrow, DayFacts):
            raise ValueError("Forecast.today / tomorrow must be DayFacts")
        if self.yesterday is not None and not isinstance(self.yesterday, DayFacts):
            raise ValueError("Forecast.yesterday must be DayFacts or None")
        if not _is_int(self.overcast_streak_days) or self.overcast_streak_days < 0:
            raise ValueError("Forecast.overcast_streak_days must be a non-negative int")
        for name in ("delta_max", "delta_min"):
            value = getattr(self, name)
            if value is None:
                continue
            if not _finite_number(value):
                raise ValueError(f"Forecast.{name} must be a finite number or None")
            object.__setattr__(self, name, float(value))


# --------------------------------------------------------------------------- 解析


def _numbers(raw: object, length: int) -> list[float] | None:
    """把一个 ``daily`` 数值数组校验为 ``list[float]``；任一项非法即 ``None``。"""
    if not isinstance(raw, list) or len(raw) != length:
        return None
    values: list[float] = []
    for item in raw:
        if not _finite_number(item):
            return None
        values.append(float(item))
    return values


def _series(daily: dict, keys: tuple[str, ...], length: int) -> list[list[float]] | None:
    """取出一组候选字段的数值数组；**一个都不存在**或**存在的任何一个非法**即 ``None``。"""
    found: list[list[float]] = []
    for key in keys:
        if key not in daily:
            continue
        values = _numbers(daily.get(key), length)
        if values is None:
            return None
        found.append(values)
    if not found:
        return None
    return found


def _first(series: list[list[float]] | None) -> list[float] | None:
    return None if series is None else series[0]


def _elementwise_max(series: list[list[float]] | None) -> list[float] | None:
    if series is None:
        return None
    return [max(column) for column in zip(*series)]


def _codes(daily: dict, length: int) -> list[int] | None:
    """天气代码数组；一个都不存在或任何一个非法即 ``None``。"""
    found: list[int] | None = None
    for key in _WEATHER_CODE_KEYS:
        if key not in daily:
            continue
        raw = daily.get(key)
        if not isinstance(raw, list) or len(raw) != length:
            return None
        values: list[int] = []
        for item in raw:
            if not _is_int(item) or not WEATHER_CODE_MIN <= item <= WEATHER_CODE_MAX:
                return None
            values.append(item)
        if found is None:
            found = values
    return found


def _day(index: int, times: list[str], numbers: dict[str, list[float]], codes: list[int]) -> DayFacts:
    precipitation = numbers["precipitation_mm"][index]
    code = codes[index]
    return DayFacts(
        date=times[index],
        temp_max=numbers["temp_max"][index],
        temp_min=numbers["temp_min"][index],
        apparent_max=numbers["apparent_max"][index],
        apparent_min=numbers["apparent_min"][index],
        precipitation_mm=precipitation,
        wind_max_kmh=numbers["wind_max_kmh"][index],
        humidity_max=numbers["humidity_max"][index],
        weather_code=code,
        is_grey=is_grey(code, precipitation),
    )


def _parse(payload: object, past_days: object) -> Forecast | None:
    if not isinstance(payload, dict):
        return None
    daily = payload.get("daily")
    if not isinstance(daily, dict):
        return None
    if not _is_int(past_days) or not 0 <= past_days <= MAX_PAST_DAYS:
        return None

    raw_times = daily.get("time")
    if not isinstance(raw_times, list) or not raw_times:
        return None
    times: list[str] = []
    for item in raw_times:
        if not _is_valid_date(item):
            return None
        times.append(item)
    length = len(times)

    today_index = past_days
    tomorrow_index = past_days + 1
    if tomorrow_index >= length:
        return None

    numbers: dict[str, list[float]] = {
        "temp_max": _first(_series(daily, _TEMPERATURE_MAX_KEYS, length)),
        "temp_min": _first(_series(daily, _TEMPERATURE_MIN_KEYS, length)),
        "apparent_max": _first(_series(daily, _APPARENT_MAX_KEYS, length)),
        "apparent_min": _first(_series(daily, _APPARENT_MIN_KEYS, length)),
        "precipitation_mm": _first(_series(daily, _PRECIPITATION_KEYS, length)),
        "wind_max_kmh": _first(_series(daily, _WIND_MAX_KEYS, length)),
        "humidity_max": _elementwise_max(_series(daily, _HUMIDITY_KEYS, length)),
    }
    if any(values is None for values in numbers.values()):
        return None
    codes = _codes(daily, length)
    if codes is None:
        return None

    today = _day(today_index, times, numbers, codes)  # type: ignore[arg-type]
    tomorrow = _day(tomorrow_index, times, numbers, codes)  # type: ignore[arg-type]

    yesterday: DayFacts | None = None
    delta_max: float | None = None
    delta_min: float | None = None
    if past_days >= 1:
        yesterday_index = past_days - 1
        yesterday = _day(yesterday_index, times, numbers, codes)  # type: ignore[arg-type]
        delta_max = today.temp_max - yesterday.temp_max
        delta_min = today.temp_min - yesterday.temp_min

    streak = 0
    index = past_days - 1
    while index >= 0 and is_grey(codes[index], numbers["precipitation_mm"][index]):  # type: ignore[index]
        streak += 1
        index -= 1

    return Forecast(
        today=today,
        tomorrow=tomorrow,
        yesterday=yesterday,
        overcast_streak_days=streak,
        delta_max=delta_max,
        delta_min=delta_min,
    )


def parse_forecast(payload: object, *, past_days: int = 1) -> Forecast | None:
    """把受控 Open-Meteo ``/v1/forecast`` 响应严格解析归一为 :class:`Forecast`。

    定位口径：``today = days[past_days]``、``yesterday = days[past_days - 1]``（``past_days >= 1``）、
    ``tomorrow = days[past_days + 1]``；``overcast_streak_days`` 只统计紧邻今日之前（向过去方向）
    的连续阴雨日数，**今日自身不计入**。

    任何缺失 / 长度不齐 / 类型非法 / 非有限数值 / 日期格式非法 / 越界索引 / 结构错乱，
    一律**整体返回 ``None``**：绝不部分解析、绝不抛异常、绝不写日志。
    """
    try:
        return _parse(payload, past_days)
    except Exception:
        return None
