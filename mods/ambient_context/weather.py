"""Allowlisted Open-Meteo current conditions and a rebuildable local cache."""
from __future__ import annotations

import json
import logging
import math
import os
import tempfile
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypedDict
from urllib import request
from urllib.parse import urlencode, urlsplit, urlunsplit

logger = logging.getLogger(__name__)
ALLOWED_ORIGIN = ("https", "api.open-meteo.com", 443)
ALLOWED_PATH = "/v1/forecast"
TTL = 900
MAX_BYTES = 1024 * 1024
_last_warn_at: dict[str, float] = {}


@dataclass(frozen=True)
class WeatherLocation:
    lat: float = 28.68
    lon: float = 121.44


DEFAULT_LOCATION = WeatherLocation()


class WeatherRecord(TypedDict):
    temperature_c: float
    apparent_c: float
    humidity: int
    weather_code: int
    fetched_at: int
    lat: float
    lon: float


Fetcher = Callable[..., WeatherRecord | None]
Clock = Callable[[], float]


def warn_unavailable(reason: str, now: float, *, ttl: int = TTL) -> None:
    previous = _last_warn_at.get(reason)
    if previous is None or not 0 <= now - previous < ttl:
        _last_warn_at[reason] = now
        logger.warning("ambient-context: %s", reason)


def default_url(lat: float, lon: float) -> str:
    query = urlencode({
        "latitude": lat,
        "longitude": lon,
        "current": "temperature_2m,weather_code,apparent_temperature,relative_humidity_2m",
        "timezone": "auto",
    })
    return urlunsplit((ALLOWED_ORIGIN[0], ALLOWED_ORIGIN[1], ALLOWED_PATH, query, ""))


def validate_url(url: str) -> None:
    if any(ord(char) <= 32 or ord(char) == 127 for char in url):
        raise ValueError("URL contains whitespace or control characters")
    parts = urlsplit(url)
    scheme, host, default_port = ALLOWED_ORIGIN
    port = parts.port
    if (
        (parts.scheme, parts.hostname, default_port if port is None else port) != ALLOWED_ORIGIN
        or parts.netloc.lower() not in (host, f"{host}:{default_port}")
        or parts.path != ALLOWED_PATH
        or parts.username is not None or parts.password is not None
        or "#" in url
    ):
        raise ValueError(f"URL is outside the {scheme} Open-Meteo allowlist")


def _finite(value: object) -> float:
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError("expected a finite weather number")
    return float(value)


def _integer(value: object) -> int:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    raise ValueError("expected an integral weather number")


def normalize_record(raw: Mapping[str, Any]) -> WeatherRecord:
    return {
        "temperature_c": _finite(raw["temperature_c"]),
        "apparent_c": _finite(raw["apparent_c"]),
        "humidity": _integer(raw["humidity"]),
        "weather_code": _integer(raw["weather_code"]),
        "fetched_at": _integer(raw["fetched_at"]),
        "lat": _finite(raw["lat"]),
        "lon": _finite(raw["lon"]),
    }


def normalize_forecast(
    payload: Mapping[str, Any], lat: float, lon: float, fetched_at: int,
) -> WeatherRecord:
    current = payload["current"]
    return normalize_record({
        "temperature_c": current["temperature_2m"],
        "apparent_c": current["apparent_temperature"],
        "humidity": current["relative_humidity_2m"],
        "weather_code": current["weather_code"],
        "fetched_at": fetched_at,
        "lat": lat,
        "lon": lon,
    })


class _NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(
        self, req: request.Request, fp: Any, code: int, msg: str, headers: Any, newurl: str,
    ) -> None:
        return None


def fetch_forecast(
    lat: float, lon: float, *, timeout: float = 10.0, url: str | None = None,
    opener: Callable[..., Any] | None = None,
) -> WeatherRecord | None:
    try:
        target = default_url(lat, lon) if url is None else url
        validate_url(target)
        if opener is None:
            # urlopen's default opener follows redirects. Use a private opener so
            # neither redirects nor environment proxies add an unapproved outlet.
            opener = request.build_opener(request.ProxyHandler({}), _NoRedirect()).open
        with opener(target, timeout=timeout) as response:
            payload = response.read(MAX_BYTES + 1)
        if len(payload) > MAX_BYTES:
            return None
        return normalize_forecast(json.loads(payload), lat, lon, int(time.time()))
    except (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError):
        return None
    except Exception:
        logger.exception("ambient-context: unexpected weather request error")
        return None


def _check_cache_path(path: Path) -> None:
    for entry in (path, path.parent, path.parent.parent):
        if entry.is_symlink() or entry.is_junction():
            raise OSError("linked weather cache path")


def load_cache(path: Path, clock: Clock) -> WeatherRecord | None:
    try:
        _check_cache_path(path)
        with path.open("rb") as stream:
            payload = stream.read(MAX_BYTES + 1)
        if len(payload) > MAX_BYTES:
            raise ValueError("oversized weather cache")
        return normalize_record(json.loads(payload))
    except FileNotFoundError:
        return None
    except (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError):
        warn_unavailable("weather cache unreadable", clock())
        return None


def save_cache(path: Path, record: WeatherRecord) -> None:
    _check_cache_path(path)
    payload = json.dumps(record, allow_nan=False, separators=(",", ":")).encode("utf-8")
    if len(payload) > MAX_BYTES:
        raise ValueError("oversized weather cache")
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".weather-", suffix=".json",
                                         delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


class WeatherCache:
    def __init__(
        self, data_dir: Path, *, fetcher: Fetcher, clock: Clock, lat: float, lon: float, ttl: int = TTL,
    ) -> None:
        self.path = data_dir / "weather.json"
        self.fetcher, self.clock, self.lat, self.lon = fetcher, clock, lat, lon
        self.ttl = ttl
        self._record = load_cache(self.path, clock)
        self._last_attempt: float | None = None

    def get(self) -> WeatherRecord | None:
        now = self.clock()
        record = self._record
        if (record is not None and (record["lat"], record["lon"]) == (self.lat, self.lon)
                and 0 <= now - record["fetched_at"] < self.ttl):
            return record
        if self._last_attempt is not None and 0 <= now - self._last_attempt < self.ttl:
            return None
        self._last_attempt = now
        try:
            fetched = self.fetcher(self.lat, self.lon)
            if fetched is not None:
                record = normalize_record(fetched)
                record.update(fetched_at=int(now), lat=float(self.lat), lon=float(self.lon))
            else:
                record = None
        except Exception:
            logger.exception("ambient-context: weather fetcher failed")
            record = None
        if record is None:
            warn_unavailable("weather unavailable", now, ttl=self.ttl)
            return None
        self._record = record
        try:
            save_cache(self.path, record)
        except (OSError, ValueError):
            logger.exception("ambient-context: could not persist weather cache")
        return record
