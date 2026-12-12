"""Render one ambient block and adapt the mod's process lifecycle."""
from __future__ import annotations

import logging
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml

from app.mod_host import TurnInfo

from .activity import has_late_night_activity, read_active_cursor
from .calendar import day_kind
from .weather import (
    DEFAULT_LOCATION, TTL, Clock, Fetcher, WeatherCache, WeatherRecord,
    fetch_forecast, warn_unavailable,
)

logger = logging.getLogger(__name__)
DEFAULT_TIMEZONE = "Asia/Shanghai"
MAX_BLOCK_CHARS = 300
Jobs = tuple[tuple[float, Callable[[], None]], ...]


def render_block(local: datetime | None, weather: WeatherRecord | None, active: bool) -> str | None:
    if local is None:
        return None
    start = f'<ambient_context date="{local.date().isoformat()}" day="{day_kind(local.date())}" hour="{local.hour}">'
    end = "</ambient_context>"
    activity = "PC 深夜活跃" if active else ""
    if weather is not None:
        conditions = (f'天气：气温 {weather["temperature_c"]:.1f}℃ 体感 {weather["apparent_c"]:.1f}℃ '
                      f'湿度 {weather["humidity"]}% 天气代码 {weather["weather_code"]}')
        body = f"{conditions}；{activity}" if activity else conditions
        if len(start) + len(body) + len(end) <= MAX_BLOCK_CHARS:
            return start + body + end
    return start + activity + end


class AmbientContext:
    def __init__(
        self, *, data_dir: Path, raw_log_path: Path, db_path: Path, timezone: str | ZoneInfo = DEFAULT_TIMEZONE,
        fetcher: Fetcher | None = None, clock: Clock | None = None,
        lat: float = DEFAULT_LOCATION.lat, lon: float = DEFAULT_LOCATION.lon,
    ) -> None:
        self.raw_log_path = raw_log_path
        self.db_path = db_path
        self.timezone = ZoneInfo(timezone) if isinstance(timezone, str) else timezone
        self.clock = time.time if clock is None else clock
        self.weather = WeatherCache(data_dir, fetcher=fetch_forecast if fetcher is None else fetcher,
                                    clock=self.clock, lat=lat, lon=lon)

    def dynamic_blocks(self, turn: TurnInfo) -> tuple[str, ...]:
        local = datetime.fromtimestamp(turn.now, tz=self.timezone)
        cursor = read_active_cursor(self.db_path, self.clock)
        active = has_late_night_activity(self.raw_log_path, local, cursor, self.clock)
        block = render_block(local, self.weather.get(), active)
        return (block,) if block is not None else ()

    def _refresh_weather(self) -> None:
        try:
            self.weather.get()
        except Exception:
            logger.exception("ambient-context: scheduled weather refresh failed")

    def scheduled_jobs(self) -> Jobs:
        return ((float(TTL), self._refresh_weather),)


def find_repo_root(source: Path) -> Path | None:
    return next((parent for parent in source.resolve().parents
                 if (parent / "ARCHITECTURE.md").is_file() and (parent / "config.example.yaml").is_file()), None)


def _input_config(root: Path) -> tuple[Path, Path, str]:
    try:
        config = yaml.safe_load((root / "config.yaml").read_text(encoding="utf-8"))
    except FileNotFoundError:
        config = None
    if config is None:
        config = {}
    if not isinstance(config, dict) or not isinstance(paths := config.get("paths", {}), dict):
        raise ValueError("invalid ambient-context config")
    memory_dir = paths.get("memory_dir", "memory")
    db_path = paths.get("db_path", "data/episodic.db")
    timezone = config.get("timezone", DEFAULT_TIMEZONE)
    if not all(isinstance(item, str) and item.strip() for item in (memory_dir, db_path, timezone)):
        raise ValueError("invalid ambient-context paths or timezone")
    return root / memory_dir / "raw_logs.jsonl", root / db_path, timezone


_instance: AmbientContext | None = None


def on_process_start() -> None:
    global _instance
    if _instance is not None:
        return
    try:
        root = find_repo_root(Path(__file__))
        if root is None:
            warn_unavailable("repository root unavailable", time.time())
            return
        raw_log, db, timezone = _input_config(root)
        _instance = AmbientContext(data_dir=root / "modsdata" / "ambient_context", raw_log_path=raw_log,
                                   db_path=db, timezone=timezone)
    except (OSError, ValueError, yaml.YAMLError, ZoneInfoNotFoundError):
        # Never log config snippets, which can include credentials.
        warn_unavailable("input configuration unreadable", time.time())
    except Exception:
        logger.exception("ambient-context: initialization failed")


def on_process_stop() -> None:
    global _instance
    _instance = None


def dynamic_blocks(turn: TurnInfo) -> tuple[str, ...]:
    if _instance is None:
        return ()
    try:
        return _instance.dynamic_blocks(turn)
    except Exception:
        logger.exception("ambient-context: dynamic block failed")
        return ()


def scheduled_jobs() -> Jobs:
    return _instance.scheduled_jobs() if _instance is not None else ()
