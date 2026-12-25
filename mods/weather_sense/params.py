"""``weather_sense`` 的启动期参数（``modsdata/weather_sense/params.yaml``）。

口径与 ``mods/mood_climate/params.py`` 一致：

- **模块级零文件 IO**：只有 ``load_params`` 会碰磁盘，且只应在 ``on_process_start`` 调用（不热重载）。
- **缺失即写模板**：文件不存在 → 用默认值原子写出一份带中文注释的模板（每键上方一行
  ``# 说明（默认 X）``），并使用默认值。
- **只接受已知键**：未知键 → 忽略 + 1 条 WARNING（**只记键名，不记值**）。
- **类型 / 范围不符** → 该键回退默认 + 1 条 WARNING；**拒绝 bool 冒充 int / float**。
- **文件损坏 / 顶层非映射** → 全部回退默认 + 1 条 WARNING，**绝不覆盖已损坏的原文件**。
- **任何情况都不抛异常**。

业务参数（坐标、缓存与网络上限、四类异动阈值、冷却与防复读窗口）一律放这里，
**声明文件 ``config/mods/weather_sense.yaml`` 只放 enabled / network 等宿主字段，不得放业务参数**。

本模块不 import ``app`` 或其它 mod，不起任何后台执行体。
"""
from __future__ import annotations

import logging
import os
import tempfile
from dataclasses import asdict, dataclass, replace
from math import isfinite
from pathlib import Path

import yaml

logger = logging.getLogger(__name__)

PARAMS_FILE_NAME = "params.yaml"

#: 恶劣 / 强天气 WMO 代码（Open-Meteo ``weathercode``）：大雾、冻雾、暴雨、冻雨、大雪、暴雪、
#: 强阵雨、强阵雪、雷暴（可伴冰雹）。普通阴晴与常规小雨不在其中。
DEFAULT_SEVERE_WEATHER_CODES: tuple[int, ...] = (45, 48, 65, 66, 67, 75, 77, 82, 86, 95, 96, 99)

#: ``severe_weather_codes`` 最多接受多少项（防止被写成巨型列表）。
SEVERE_WEATHER_CODE_MAX_ITEMS = 32
#: WMO 天气代码合法取值范围。
WEATHER_CODE_MIN = 0
WEATHER_CODE_MAX = 99


@dataclass(frozen=True, slots=True)
class Params:
    """外置参数全集（坐标 / 网络与缓存 / 四类异动阈值 / 冷却与防复读）。"""

    # —— 坐标（默认未配置；按所在城市填写，例如北京 39.90 / 116.40）——
    latitude: float | None = None
    longitude: float | None = None
    # —— 缓存与网络 ——
    cache_ttl_seconds: int = 900
    refresh_interval_seconds: int = 900
    request_timeout_seconds: float = 10
    max_response_bytes: int = 1048576
    # —— 四类异动阈值 ——
    cliff_delta_celsius: float = 8
    feels_like_gap_celsius: float = 5
    severe_precipitation_mm: float = 25
    strong_wind_kmh: float = 38
    severe_weather_codes: tuple[int, ...] = DEFAULT_SEVERE_WEATHER_CODES
    overcast_streak_days: int = 3
    # —— 冷却与防复读 ——
    anomaly_cooldown_seconds: int = 86400
    daily_mention_lock_seconds: int = 86400


DEFAULTS = Params()

_DESCRIPTIONS: dict[str, str] = {
    "latitude": "用户所在地纬度（-90–90，例如北京 39.90；未配置时静默关闭联网，请按所在城市填写）",
    "longitude": "用户所在地经度（-180–180，例如北京 116.40；未配置时静默关闭联网，请按所在城市填写）",
    "cache_ttl_seconds": "本地气象缓存有效期（秒，过期即视为无数据）",
    "refresh_interval_seconds": "后台静默刷新间隔（秒，必须 > 0）",
    "request_timeout_seconds": "单次气象请求超时（秒，必须 > 0 且 ≤ 60）",
    "max_response_bytes": "单次气象响应体上限（字节，1024–20971520）",
    "cliff_delta_celsius": "断崖式升降温阈值：较昨日同档位温差达到该摄氏度即判定异动",
    "feels_like_gap_celsius": "体感背离阈值：体感与气温相差达到该摄氏度即判定异动",
    "severe_precipitation_mm": "恶劣降水阈值：当日降水量达到该毫米数即判定异动",
    "strong_wind_kmh": "强风阈值：最大风速达到该 km/h 即判定异动",
    "severe_weather_codes": "恶劣 / 强天气 WMO 代码集合（整数列表，0–99）",
    "overcast_streak_days": "久阴骤晴判定所需的连续阴雨日数（至少 1 天）",
    "anomaly_cooldown_seconds": "同类天气异动的独立长冷却（秒，0 表示不冷却）",
    "daily_mention_lock_seconds": "当日提及防复读窗口（秒，窗口内不再重复注入同一场异常天气）",
}


def _is_number(value: object) -> bool:
    """有限数值；``bool`` 是 ``int`` 子类，必须显式排除。"""
    return type(value) in (int, float) and isfinite(value)


def _is_int(value: object) -> bool:
    return type(value) is int


_INVALID = object()


def _bounded_number(low: float, high: float, *, low_open: bool = False, high_open: bool = False,
                    allow_none: bool = False):
    def parse(value: object) -> object:
        if value is None:
            return None if allow_none else _INVALID
        if not _is_number(value):
            return _INVALID
        if (value <= low) if low_open else (value < low):
            return _INVALID
        if (value >= high) if high_open else (value > high):
            return _INVALID
        return value

    return parse


def _bounded_int(low: int, high: int):
    def parse(value: object) -> object:
        return value if _is_int(value) and low <= value <= high else _INVALID

    return parse


def _parse_weather_codes(value: object) -> object:
    if type(value) is not list or len(value) > SEVERE_WEATHER_CODE_MAX_ITEMS:
        return _INVALID
    codes: set[int] = set()
    for entry in value:
        if not _is_int(entry) or not (WEATHER_CODE_MIN <= entry <= WEATHER_CODE_MAX):
            return _INVALID
        codes.add(entry)
    return tuple(sorted(codes))


_PARSERS = {
    "latitude": _bounded_number(-90, 90, allow_none=True),
    "longitude": _bounded_number(-180, 180, allow_none=True),
    "cache_ttl_seconds": _bounded_int(1, 604800),
    "refresh_interval_seconds": _bounded_int(1, 604800),
    "request_timeout_seconds": _bounded_number(0, 60, low_open=True),
    "max_response_bytes": _bounded_int(1024, 20971520),
    "cliff_delta_celsius": _bounded_number(0, 40, low_open=True),
    "feels_like_gap_celsius": _bounded_number(0, 40, low_open=True),
    "severe_precipitation_mm": _bounded_number(0, 1000, low_open=True),
    "strong_wind_kmh": _bounded_number(0, 400, low_open=True),
    "severe_weather_codes": _parse_weather_codes,
    "overcast_streak_days": _bounded_int(1, 60),
    "anomaly_cooldown_seconds": _bounded_int(0, 2592000),
    "daily_mention_lock_seconds": _bounded_int(0, 2592000),
}

_EXPECTED: dict[str, str] = {
    "latitude": "finite number in [-90, 90] or null",
    "longitude": "finite number in [-180, 180] or null",
    "cache_ttl_seconds": "int in [1, 604800]",
    "refresh_interval_seconds": "int in [1, 604800]",
    "request_timeout_seconds": "finite number in (0, 60]",
    "max_response_bytes": "int in [1024, 20971520]",
    "cliff_delta_celsius": "finite number in (0, 40]",
    "feels_like_gap_celsius": "finite number in (0, 40]",
    "severe_precipitation_mm": "finite number in (0, 1000]",
    "strong_wind_kmh": "finite number in (0, 400]",
    "severe_weather_codes": (
        f"list of at most {SEVERE_WEATHER_CODE_MAX_ITEMS} ints in "
        f"[{WEATHER_CODE_MIN}, {WEATHER_CODE_MAX}]"
    ),
    "overcast_streak_days": "int in [1, 60]",
    "anomaly_cooldown_seconds": "int in [0, 2592000]",
    "daily_mention_lock_seconds": "int in [0, 2592000]",
}


def _describe_default(value: object) -> str:
    if value is None:
        return "未配置"
    if isinstance(value, tuple):
        return " ".join(str(item) for item in value) if value else "空"
    return str(value)


def _render_template(values: dict[str, object]) -> str:
    """每键一行 ``# 说明（默认 X）`` 注释，紧跟该键的设置行。"""
    blocks: list[str] = []
    for key, value in values.items():
        body = yaml.safe_dump({key: list(value) if isinstance(value, tuple) else value},
                              sort_keys=False, allow_unicode=True, default_flow_style=False)
        blocks.append(f"# {_DESCRIPTIONS[key]}（默认 {_describe_default(value)}）\n{body}")
    return "\n".join(blocks)


def _write_template(path: Path, values: dict[str, object]) -> None:
    body = _render_template(values)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, prefix=".params-", suffix=".yaml",
                                         encoding="utf-8", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(body)
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _is_linked(path: Path) -> bool:
    return path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction())


def load_params(path: Path | str, defaults: Params = DEFAULTS) -> Params:
    """读取 ``params.yaml``；**永不抛异常、永不记录文件内容**。

    - 缺失 → 原子写出带中文注释的模板，返回 ``defaults``。
    - 未知键 → 忽略，每键 1 条 WARNING（只记键名）。
    - 类型 / 范围不符 → 该键回退默认，每键 1 条 WARNING。
    - 不可读 / 损坏 / 顶层非映射 → 全部默认 + 1 条 WARNING，**不覆盖已损坏文件**。
    """
    try:
        path = Path(path)
    except Exception:
        logger.warning("weather_sense: invalid params.yaml path; using defaults")
        return defaults

    try:
        for entry in (path, path.parent, path.parent.parent):
            if _is_linked(entry):
                raise OSError("linked params path")
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        try:
            _write_template(path, asdict(defaults))
        except Exception:
            logger.warning("weather_sense: could not write params.yaml template; using defaults")
        return defaults
    except Exception:
        # 绝不记录解析细节：YAML 报错可能夹带源文件正文。
        raw = None

    if not isinstance(raw, dict):
        logger.warning("weather_sense: unreadable or invalid params.yaml; using defaults")
        return defaults

    overrides: dict[str, object] = {}
    for key in sorted(raw.keys(), key=repr):
        if key not in _PARSERS:
            logger.warning("weather_sense: ignoring unknown params.yaml key %r; not a recognized setting",
                           key)
            continue
        parsed = _PARSERS[key](raw[key])
        if parsed is _INVALID:
            logger.warning("weather_sense: invalid params.yaml key %s; expected %s; using default",
                           key, _EXPECTED[key])
            continue
        overrides[key] = parsed

    try:
        return replace(defaults, **overrides)
    except Exception:
        logger.warning("weather_sense: inconsistent params.yaml settings; using defaults")
        return defaults
