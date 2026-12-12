"""Startup-only parameters for the ambient-context mod."""
from __future__ import annotations

import logging
import math
import os
import tempfile
from dataclasses import asdict, dataclass, replace
from pathlib import Path

import yaml

from .weather import DEFAULT_LOCATION, TTL

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Params:
    lat: float = DEFAULT_LOCATION.lat
    lon: float = DEFAULT_LOCATION.lon
    weather_ttl_sec: int = TTL
    weather_timeout_sec: int = 10
    late_night_start_hour: int = 0
    late_night_end_hour: int = 5
    max_block_chars: int = 300


DEFAULTS = Params()
_DESCRIPTIONS = {
    "lat": "天气查询纬度",
    "lon": "天气查询经度",
    "weather_ttl_sec": "天气缓存与定时刷新间隔（秒）",
    "weather_timeout_sec": "天气请求超时（秒）",
    "late_night_start_hour": "深夜活动时段开始小时（含）",
    "late_night_end_hour": "深夜活动时段结束小时（不含）",
    "max_block_chars": "环境信息块最大字符数",
}


def _write_template(path: Path, values: dict[str, int | float]) -> None:
    body = yaml.safe_dump(values, sort_keys=False, allow_unicode=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, prefix=".params-", suffix=".yaml",
                                         encoding="utf-8", delete=False) as stream:
            temporary = Path(stream.name)
            for line, (key, value) in zip(body.splitlines(), values.items(), strict=True):
                stream.write(f"# {_DESCRIPTIONS[key]}（默认 {value}）\n{line}\n")
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def load_params(data_dir: Path, defaults: Params = DEFAULTS) -> Params:
    path = data_dir / "params.yaml"
    values = asdict(defaults)
    try:
        for entry in (path, path.parent, path.parent.parent):
            if entry.is_symlink() or entry.is_junction():
                raise OSError("linked params path")
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        try:
            _write_template(path, values)
        except OSError:
            logger.warning("Could not write params.yaml template; using defaults")
        return defaults
    except Exception:
        # Malformed explicit YAML tags can also raise non-YAMLErrors. Do not log input details.
        raw = None
    if not isinstance(raw, dict):
        logger.warning("Unreadable or invalid params.yaml; using defaults")
        return defaults

    unknown = raw.keys() - values.keys()
    if unknown:
        logger.warning("Ignoring unknown params.yaml keys: %s", ", ".join(sorted(map(repr, unknown))))
    overrides = {}
    for key in raw.keys() & values.keys():
        value = raw[key]
        if key in {"lat", "lon"}:
            limit = 90 if key == "lat" else 180
            if type(value) in (int, float) and -limit <= value <= limit and math.isfinite(value):
                overrides[key] = float(value)
                continue
            expected = f"finite float in [-{limit}, {limit}]"
        else:
            hour = key.endswith("_hour")
            if type(value) is int and (0 <= value <= 24 if hour else value > 0):
                overrides[key] = value
                continue
            expected = "int in [0, 24]" if hour else "positive int"
        logger.warning("Invalid params.yaml key %s; expected %s; using default", key, expected)
    return replace(defaults, **overrides)
