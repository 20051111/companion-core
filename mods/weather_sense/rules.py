"""``weather_sense`` 气象异动纯规则层（Stage 2 · 纯函数业务层）。

职责边界（严格）：

- **纯规则、零 LLM**：四类气象异动（断崖式升降温 / 体感背离 / 恶劣降水或强天气 / 久阴骤晴）
  全部由确定性阈值判定，**绝不调用任何模型**；
- **零 IO、零日志、零网络、零时钟**：本模块只做「已归一的客观气象 → 判定 / 文本 / 载荷」，
  不读文件、不写文件、不打日志、不发起网络、不读系统时间（时效基准一律由入参 ``now`` 提供）；
- **不进静态头部**：本模块产出的任何事实与文本都只允许经动态区尾部注入，
  **绝不进入** ``system_instruction``；
- **无锚点不发言（No-Anchor, No-Speak）**：没有有效客观气象即返回空元组 / 空字符串 / 空载荷，
  绝不凭想象补一句「今天好像挺冷」；
- **零虚构编造**：文本只陈述客观数值与 WMO 天气类型，不含第二人称心理描写、不含舞台动作、
  不含情绪借口、不编造任何线下经历或肉身剧情；
- **绝不抛异常**：``detect`` / 文本构造 / 载荷构造对 ``None``、字段缺失、类型错乱的输入一律
  降级为空结果（空元组 / 空字符串 / 空 dict），由上层据此保持沉默；
- **零依赖**：只用标准库，只相对 import 本 mod 内的 ``forecast``，不 import ``app``、不 import
  其它 mod、不起任何后台执行体。

术语口径：

- ``Anomaly``：一条已判定的气象异动（类型 + 同类冷却标签 + 中文客观事实短句）；
- ``detect``：纯规则判定，普通天气一律返回空元组；
- ``anomaly_block``：被动背景动态块（客观事实 + 护栏）；
- ``on_demand_block``：按需气象摘要块（今日 + 明日客观摘要 + 忽略口径）；
- ``summary_text``：``/weather status`` 与只读状态暴露使用的纯文本摘要；
- ``spark_payload``：标准 ``spark_signal`` 外部引信载荷（纯 JSON 值）。
"""

from __future__ import annotations

from dataclasses import dataclass
from math import isfinite

from .forecast import WEATHER_CODE_MAX, WEATHER_CODE_MIN

__all__ = [
    "COOLDOWN_LABEL_PREFIX",
    "DEFAULT_SPARK_TTL_SECONDS",
    "FACT_MAX_CHARS",
    "KINDS",
    "LABEL_MAX_CHARS",
    "ON_DEMAND_GUARD",
    "SIGNAL_NAME",
    "SOURCE_NAME",
    "Anomaly",
    "anomaly_block",
    "cooldown_label_for",
    "detect",
    "on_demand_block",
    "spark_payload",
    "summary_text",
    "weather_type",
]

#: 异动类型全集（稳定标识，同时用作冷却标签后缀）。
KIND_CLIFF_DROP = "cliff_drop"
KIND_CLIFF_RISE = "cliff_rise"
KIND_FEELS_GAP = "feels_gap"
KIND_SEVERE = "severe"
KIND_CLEARING = "clearing"

KINDS: tuple[str, ...] = (
    KIND_CLIFF_DROP,
    KIND_CLIFF_RISE,
    KIND_FEELS_GAP,
    KIND_SEVERE,
    KIND_CLEARING,
)

#: 冷却标签前缀（同类天气共用同一标签，供防刷屏去重）。
COOLDOWN_LABEL_PREFIX = "weather:"

#: 冷却标签长度上限（与运行态落盘层的标签上限保持一致）。
LABEL_MAX_CHARS = 40

#: 客观事实短句长度上限（字符）。
FACT_MAX_CHARS = 80

#: 载荷来源标识与信号名。
SOURCE_NAME = "weather_sense"
SIGNAL_NAME = "spark_signal"

#: 引信默认时效窗口（秒）：客观气象事实只在当天早段有意义。
DEFAULT_SPARK_TTL_SECONDS = 6 * 3600

#: 按需摘要块必须携带的忽略口径（逐字固定）。
ON_DEMAND_GUARD = "仅在话题确实涉及天气时自然参考，无关则直接忽略"

#: 被动背景块护栏（逐字固定，禁肉身剧情 / 禁每轮提及）。
PASSIVE_GUARD = (
    "护栏：仅在自然顺嘴时可顺带关切；不得编造自身淋雨、吹风等线下经历；"
    "不得每轮主动提及；与当前话题无关时直接忽略。"
)

#: WMO 天气代码 → 中文天气类型（只陈述客观类型，不含主观感受）。
_WEATHER_TYPES: dict[int, str] = {
    0: "晴",
    1: "少云",
    2: "多云",
    3: "阴",
    45: "雾",
    48: "冻雾",
    51: "毛毛雨",
    53: "中等毛毛雨",
    55: "密毛毛雨",
    56: "冻毛毛雨",
    57: "强冻毛毛雨",
    61: "小雨",
    63: "中雨",
    65: "大雨",
    66: "冻雨",
    67: "强冻雨",
    71: "小雪",
    73: "中雪",
    75: "大雪",
    77: "雪粒",
    80: "小阵雨",
    81: "中阵雨",
    82: "强阵雨",
    85: "小阵雪",
    86: "强阵雪",
    95: "雷暴",
    96: "雷暴伴小冰雹",
    99: "雷暴伴大冰雹",
}

#: 单日必须齐备的有限数值字段。
_DAY_NUMBER_FIELDS: tuple[str, ...] = (
    "temp_max",
    "temp_min",
    "apparent_max",
    "apparent_min",
    "precipitation_mm",
    "wind_max_kmh",
    "humidity_max",
)


# --------------------------------------------------------------------------- 原子工具


def _number(value: object) -> float | None:
    """有限数值；``bool`` / 字符串 / ``None`` / ``nan`` / ``inf`` 一律 ``None``。"""
    if type(value) in (int, float) and isfinite(value):
        return float(value)
    return None


def _text(value: object) -> str:
    if type(value) is str:
        return value
    try:
        return str(value)
    except Exception:
        return ""


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit]


def _label(value: object) -> str:
    """冷却标签：只保留可打印字符并裁到长度上限。"""
    return _clip("".join(char for char in _text(value) if char.isprintable()), LABEL_MAX_CHARS)


def _fmt(value: object) -> str:
    """客观数值文本：最多一位小数，去掉多余的 ``.0``。"""
    number = _number(value)
    if number is None:
        return ""
    rounded = round(number, 1)
    if rounded == 0:
        return "0"
    text = f"{rounded:.1f}"
    return text[:-2] if text.endswith(".0") else text


def _signed(value: object) -> str:
    number = _number(value)
    if number is None:
        return ""
    text = _fmt(number)
    return text if text.startswith("-") else f"+{text}"


def weather_type(code: object) -> str:
    """WMO 天气代码 → 中文天气类型（未知代码只回显代码本身）。"""
    if type(code) is int and code in _WEATHER_TYPES:
        return _WEATHER_TYPES[code]
    return f"天气代码 {_text(code)}" if type(code) is int else ""


def cooldown_label_for(kind: object) -> str:
    """同类天气冷却标签（稳定可复用、长度远小于上限）。"""
    return _label(f"{COOLDOWN_LABEL_PREFIX}{_text(kind)}")


# --------------------------------------------------------------------------- 数据结构


@dataclass(frozen=True, slots=True)
class Anomaly:
    """一条已判定的气象异动。

    - ``kind``：异动类型（见 :data:`KINDS`）；
    - ``cooldown_label``：同类天气冷却标签（≤ 40 字符、可打印、稳定可复用）；
    - ``fact``：中文客观事实短句（只陈述客观数值与天气类型，长度上限 :data:`FACT_MAX_CHARS`）。
    """

    kind: str
    cooldown_label: str
    fact: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "kind", _text(self.kind))
        object.__setattr__(self, "cooldown_label", _label(self.cooldown_label))
        object.__setattr__(self, "fact", _clip(_text(self.fact), FACT_MAX_CHARS))


# --------------------------------------------------------------------------- 入参归一


def _day_values(day: object) -> dict | None:
    """把单日客观气象归一为纯数值字典；任一必需字段缺失 / 非法即 ``None``。"""
    if day is None:
        return None
    values: dict[str, object] = {}
    for name in _DAY_NUMBER_FIELDS:
        number = _number(getattr(day, name, None))
        if number is None:
            return None
        values[name] = number
    code = getattr(day, "weather_code", None)
    if type(code) is not int or not WEATHER_CODE_MIN <= code <= WEATHER_CODE_MAX:
        return None
    values["weather_code"] = code
    grey = getattr(day, "is_grey", None)
    if type(grey) is not bool:
        return None
    values["is_grey"] = grey
    date = getattr(day, "date", None)
    values["date"] = date if type(date) is str else ""
    return values


def _forecast_values(forecast: object) -> dict | None:
    """把 ``Forecast`` 归一为纯数值字典；``None`` / 字段缺失 / 类型非法一律 ``None``。"""
    if forecast is None:
        return None
    today = _day_values(getattr(forecast, "today", None))
    tomorrow = _day_values(getattr(forecast, "tomorrow", None))
    if today is None or tomorrow is None:
        return None
    streak = getattr(forecast, "overcast_streak_days", None)
    if type(streak) is not int or streak < 0:
        return None
    # 温差字段必须存在（值允许为 None：无昨日数据时该规则自然不触发）。
    for name in ("delta_max", "delta_min"):
        if not hasattr(forecast, name):
            return None
    return {
        "today": today,
        "tomorrow": tomorrow,
        "overcast_streak_days": streak,
        "delta_max": _number(getattr(forecast, "delta_max", None)),
        "delta_min": _number(getattr(forecast, "delta_min", None)),
    }


def _param_number(params: object, name: str) -> float | None:
    return _number(getattr(params, name, None))


def _param_int(params: object, name: str) -> int | None:
    value = getattr(params, name, None)
    return value if type(value) is int else None


def _param_codes(params: object, name: str) -> frozenset[int]:
    raw = getattr(params, name, None)
    if isinstance(raw, (list, tuple, set, frozenset)):
        return frozenset(item for item in raw if type(item) is int)
    return frozenset()


# --------------------------------------------------------------------------- 事实短句


def _range_text(day: dict) -> str:
    return f"{_fmt(day['temp_min'])}~{_fmt(day['temp_max'])}℃"


def _delta_of(deltas: list, index: int) -> float | None:
    """按档位取回较昨日温差（0 = 最高档，1 = 最低档）；缺失即 ``None``。"""
    if index < len(deltas):
        return _number(deltas[index])
    return None


def _cliff_fact(kind: str, deltas: list, today: dict) -> str:
    parts: list[str] = []
    for name, index in (("最高", 0), ("最低", 1)):
        value = _delta_of(deltas, index)
        if value is not None:
            parts.append(f"{name} {_signed(value)}℃")
    direction = "降温" if kind == KIND_CLIFF_DROP else "升温"
    return (
        f"用户所在地今日较昨日{direction}：{'、'.join(parts)}，"
        f"今日 {_range_text(today)}，{weather_type(today['weather_code'])}"
    )


def _feels_fact(today: dict, gap: float) -> str:
    return (
        f"用户所在地今日气温 {_range_text(today)}，"
        f"体感 {_fmt(today['apparent_min'])}~{_fmt(today['apparent_max'])}℃，"
        f"最大背离 {_fmt(gap)}℃，{weather_type(today['weather_code'])}"
    )


def _severe_fact(today: dict) -> str:
    return (
        f"用户所在地今日{weather_type(today['weather_code'])}，"
        f"降水 {_fmt(today['precipitation_mm'])}mm，"
        f"最大风速 {_fmt(today['wind_max_kmh'])}km/h，{_range_text(today)}"
    )


def _clearing_fact(today: dict, streak: int) -> str:
    return (
        f"用户所在地连续 {streak} 天阴雨后今日转{weather_type(today['weather_code'])}，"
        f"{_range_text(today)}，降水 {_fmt(today['precipitation_mm'])}mm"
    )


# --------------------------------------------------------------------------- 四类异动判定


def _detect(forecast: object, params: object) -> tuple[Anomaly, ...]:
    values = _forecast_values(forecast)
    if values is None:
        return ()
    today = values["today"]
    found: list[Anomaly] = []

    # ① 断崖式升降温：较昨日同档位温差绝对值达到阈值。
    cliff = _param_number(params, "cliff_delta_celsius")
    if cliff is not None and cliff > 0:
        delta_max = values["delta_max"]
        delta_min = values["delta_min"]
        drops = [value for value in (delta_max, delta_min)
                 if value is not None and value <= -cliff]
        rises = [value for value in (delta_max, delta_min)
                 if value is not None and value >= cliff]
        if drops:
            found.append(Anomaly(KIND_CLIFF_DROP, cooldown_label_for(KIND_CLIFF_DROP),
                                 _cliff_fact(KIND_CLIFF_DROP, [delta_max, delta_min], today)))
        if rises:
            found.append(Anomaly(KIND_CLIFF_RISE, cooldown_label_for(KIND_CLIFF_RISE),
                                 _cliff_fact(KIND_CLIFF_RISE, [delta_max, delta_min], today)))

    # ② 温度与体感明显背离。
    feels = _param_number(params, "feels_like_gap_celsius")
    if feels is not None and feels > 0:
        gap = max(
            abs(float(today["apparent_max"]) - float(today["temp_max"])),
            abs(float(today["apparent_min"]) - float(today["temp_min"])),
        )
        if gap >= feels:
            found.append(Anomaly(KIND_FEELS_GAP, cooldown_label_for(KIND_FEELS_GAP),
                                 _feels_fact(today, gap)))

    # ③ 明显恶劣降水或强天气。
    severe_precipitation = _param_number(params, "severe_precipitation_mm")
    strong_wind = _param_number(params, "strong_wind_kmh")
    codes = _param_codes(params, "severe_weather_codes")
    hit_code = today["weather_code"] in codes
    hit_rain = severe_precipitation is not None and float(today["precipitation_mm"]) >= severe_precipitation
    hit_wind = strong_wind is not None and float(today["wind_max_kmh"]) >= strong_wind
    if hit_code or hit_rain or hit_wind:
        found.append(Anomaly(KIND_SEVERE, cooldown_label_for(KIND_SEVERE), _severe_fact(today)))

    # ④ 久阴骤晴：此前连续阴雨达到阈值，且今日已非阴雨。
    streak_needed = _param_int(params, "overcast_streak_days")
    streak = values["overcast_streak_days"]
    if streak_needed is not None and streak_needed >= 1 and streak >= streak_needed \
            and today["is_grey"] is False:
        found.append(Anomaly(KIND_CLEARING, cooldown_label_for(KIND_CLEARING),
                             _clearing_fact(today, streak)))

    return tuple(found)


def detect(forecast: object, params: object) -> tuple[Anomaly, ...]:
    """四类气象异动的纯规则判定（阈值全部取自 ``params``）。

    - 普通天气一律返回空元组；
    - ``forecast`` 为 ``None`` / 字段缺失 / 类型非法 → 空元组，**绝不抛异常**。
    """
    try:
        return _detect(forecast, params)
    except Exception:
        return ()


# --------------------------------------------------------------------------- 文本构造


def _day_line(label: str, day: dict) -> str:
    return (
        f"{label} {day['date']} {weather_type(day['weather_code'])}，{_range_text(day)}，"
        f"体感 {_fmt(day['apparent_min'])}~{_fmt(day['apparent_max'])}℃，"
        f"降水 {_fmt(day['precipitation_mm'])}mm，"
        f"最大风速 {_fmt(day['wind_max_kmh'])}km/h，"
        f"最高湿度 {_fmt(day['humidity_max'])}%"
    )


def _anomaly_fact(anomaly: object) -> str:
    if not isinstance(anomaly, Anomaly):
        return ""
    return anomaly.fact.strip()


def anomaly_block(anomaly: object) -> str:
    """被动背景动态块：客观事实 + 护栏；无有效异动即空字符串（保持沉默）。"""
    fact = _anomaly_fact(anomaly)
    if not fact:
        return ""
    return "\n".join((f"用户所在地客观气象：{fact}", PASSIVE_GUARD))


def on_demand_block(forecast: object) -> str:
    """按需气象摘要块（今日 + 明日客观摘要 + 忽略口径）；无有效气象即空字符串。"""
    try:
        values = _forecast_values(forecast)
    except Exception:
        return ""
    if values is None:
        return ""
    today = values["today"]
    lines = [
        "用户所在地客观气象（仅本轮临时参考，不沉淀进长期历史）：",
        _day_line("今日", today),
        _day_line("明日", values["tomorrow"]),
    ]
    deltas = [values["delta_max"], values["delta_min"]]
    parts = [f"{name} {_signed(value)}℃"
             for name, value in (("最高", deltas[0]), ("最低", deltas[1])) if value is not None]
    if parts:
        lines.append(f"较昨日同档位温差：{'、'.join(parts)}")
    lines.append(f"此前连续阴雨日数：{values['overcast_streak_days']}")
    lines.append(
        f"护栏：{ON_DEMAND_GUARD}；不得编造自身淋雨、吹风等线下经历。"
    )
    return "\n".join(lines)


def summary_text(forecast: object, anomalies: object) -> str:
    """``/weather status`` 与只读状态暴露使用的纯文本摘要（无数据即如实说明无数据）。"""
    try:
        values = _forecast_values(forecast)
    except Exception:
        values = None
    if values is None:
        return "气象状态：暂无有效客观气象数据"

    lines = [
        "气象状态：",
        _day_line("今日", values["today"]),
        _day_line("明日", values["tomorrow"]),
        f"此前连续阴雨日数：{values['overcast_streak_days']}",
    ]
    items: list[str] = []
    try:
        for anomaly in anomalies or ():
            fact = _anomaly_fact(anomaly)
            if fact:
                items.append(f"{getattr(anomaly, 'kind', '')}：{fact}")
    except Exception:
        items = []
    lines.append("当前异动：" + ("；".join(items) if items else "无"))
    return "\n".join(lines)


# --------------------------------------------------------------------------- 引信载荷


def spark_payload(anomaly: object, *, now: float | None = None) -> dict:
    """标准 ``spark_signal`` 外部引信载荷（**纯 JSON 值**）。

    无有效异动即返回空 dict（No-Anchor, No-Speak）；是否真正开口由下游总闸门裁决，
    本模块不携带任何「必须发言」的要求。
    """
    fact = _anomaly_fact(anomaly)
    if not fact or not isinstance(anomaly, Anomaly):
        return {}
    stamp = _number(now)
    ttl = DEFAULT_SPARK_TTL_SECONDS
    return {
        "signal": SIGNAL_NAME,
        "source": SOURCE_NAME,
        "kind": anomaly.kind,
        "fact": fact,
        "cooldown_label": anomaly.cooldown_label,
        "ttl_seconds": ttl,
        "generated_at": stamp,
        "expires_at": None if stamp is None else stamp + ttl,
        "timeliness": f"客观气象事实，约 {ttl // 3600} 小时内有效，过期即作废",
    }
