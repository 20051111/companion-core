"""Offline acceptance tests for the ambient context mod."""
from __future__ import annotations

import ast
import importlib
import io
import json
import logging
import re
import socket
import sqlite3
import sys
from contextlib import closing, contextmanager
from dataclasses import asdict, replace
from datetime import date, datetime
from email.message import Message
from pathlib import Path
from shutil import copytree
from typing import Any, Iterator
from urllib.error import URLError
from urllib.parse import parse_qs, urlsplit
from urllib.response import addinfourl
from zoneinfo import ZoneInfo

import pytest
import yaml
from app.config import load_config
from app.mod_host import ModHost, TurnInfo
from mods.ambient_context import inject, params as ambient_params, weather
from mods.ambient_context.activity import has_late_night_activity, read_active_cursor
from mods.ambient_context.calendar import day_kind, is_weekend

REPO = Path(__file__).resolve().parents[1]
TZ = ZoneInfo("Asia/Shanghai")
NOW = int(datetime(2026, 3, 13, 16, 30, tzinfo=ZoneInfo("UTC")).timestamp())
TURN = TurnInfo((), "ignored", NOW)
RECORD: weather.WeatherRecord = {"temperature_c": 18.3, "apparent_c": 17.9, "humidity": 62,
    "weather_code": 3, "fetched_at": NOW, "lat": 28.68, "lon": 121.44}
PAYLOAD = {"current": {"temperature_2m": 18.3, "apparent_temperature": 17.9,
                       "relative_humidity_2m": 62, "weather_code": 3}}


@pytest.fixture(autouse=True)
def reset_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(weather, "_last_warn_at", {})
    monkeypatch.setattr(inject, "_instance", None)

def context(root: Path, fetcher: weather.Fetcher = lambda *_: None, tz: str = "Asia/Shanghai") -> inject.AmbientContext:
    return inject.AmbientContext(data_dir=root / "cache", raw_log_path=root / "raw_logs.jsonl",
                                 db_path=root / "fixture.db", timezone=tz, fetcher=fetcher, clock=lambda: NOW)

def seed(root: Path, fetched_at: int) -> Path:
    path = root / "cache" / "weather.json"
    path.parent.mkdir()
    path.write_text(json.dumps({**RECORD, "fetched_at": fetched_at}), encoding="utf-8")
    return path

def test_default_url() -> None:
    url = weather.default_url(28.68, 121.44)
    weather.validate_url(url)
    weather.validate_url("https://API.OPEN-METEO.COM:443/v1/forecast")
    parts = urlsplit(url)
    assert (parts.scheme, parts.hostname, parts.port or 443, parts.path) == ("https", "api.open-meteo.com", 443, "/v1/forecast")
    assert parse_qs(parts.query) == {"latitude": ["28.68"], "longitude": ["121.44"], "timezone": ["auto"],
        "current": ["temperature_2m,weather_code,apparent_temperature,relative_humidity_2m"]}

@pytest.mark.parametrize("url", ["http://api.open-meteo.com/v1/forecast", "https://example.test/v1/forecast",
    "https://api.open-meteo.com/v2/forecast", "https://api.open-meteo.com:8443/v1/forecast",
    "https://api.open-meteo.com:0/v1/forecast", "https://user@api.open-meteo.com/v1/forecast",
    "https://api.open-meteo.com/v1/forecast#extra", ""])
def test_refused_before_opener(url: str) -> None:
    calls = []
    assert weather.fetch_forecast(0, 0, url=url, opener=lambda *a, **kw: calls.append(a)) is None
    assert calls == []

def test_default_transport_does_not_follow_redirect(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    class FakeHTTPS(weather.request.HTTPSHandler):
        def https_open(self, req: weather.request.Request) -> addinfourl:
            calls.append(req.full_url)
            headers = Message()
            headers["Location"] = "https://outside.test/v1/forecast"
            response = addinfourl(io.BytesIO(), headers, req.full_url, 302)
            response.msg = "Found"
            return response
    monkeypatch.setattr(weather.request, "HTTPSHandler", FakeHTTPS)
    assert weather.fetch_forecast(0, 0) is None
    assert calls == [weather.default_url(0, 0)]

def test_success_and_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(weather.time, "time", lambda: NOW)
    def open_fake(url: str, *, timeout: float) -> io.BytesIO:
        assert timeout == 10.0 and url == weather.default_url(28.68, 121.44)
        return io.BytesIO(json.dumps(PAYLOAD).encode())
    result = weather.fetch_forecast(28.68, 121.44, opener=open_fake)
    assert result == RECORD
    assert {key: type(value) for key, value in result.items()} == {key: type(value) for key, value in RECORD.items()}

@pytest.mark.parametrize("result", [URLError("offline"), socket.timeout(), b"not json", b'{"current":{}}',
                                    b'{"current":{"temperature_2m":"18.3"}}'])
def test_fetch_failure(result: Exception | bytes) -> None:
    def open_fake(url: str, *, timeout: float) -> io.BytesIO:
        if isinstance(result, Exception):
            raise result
        return io.BytesIO(result)
    assert weather.fetch_forecast(30.27, 120.15, opener=open_fake) is None

def test_fresh_cache_avoids_fetch(tmp_path: Path) -> None:
    seed(tmp_path, NOW - 899)
    block, = context(tmp_path, lambda *_: pytest.fail("fresh cache requested network")).dynamic_blocks(TURN)
    assert "气温 18.3℃ 体感 17.9℃ 湿度 62% 天气代码 3" in block

def test_expired_cache_refreshes_once_and_replaces_atomically(tmp_path: Path) -> None:
    path = seed(tmp_path, NOW - 900)
    calls = []
    def fetch(lat: float, lon: float) -> weather.WeatherRecord:
        calls.append((lat, lon))
        return RECORD
    ctx = context(tmp_path, fetch)
    _, callback = ctx.scheduled_jobs()[0]
    callback()
    assert "天气代码 3" in ctx.dynamic_blocks(TURN)[0] and calls == [(28.68, 121.44)]
    assert json.loads(path.read_bytes()) == RECORD and list(path.parent.iterdir()) == [path]

def test_failed_refresh_never_shows_stale_weather(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    seed(tmp_path, NOW - 901)
    ctx = context(tmp_path)
    for _ in range(3):
        assert "天气" not in ctx.dynamic_blocks(TURN)[0]
    assert sum(r.levelno == logging.WARNING and r.getMessage().endswith("weather unavailable") for r in caplog.records) == 1

def test_corrupt_cache_is_rebuildable(tmp_path: Path) -> None:
    path = seed(tmp_path, NOW)
    path.write_text("{{{ not json", encoding="utf-8")
    assert "天气" in context(tmp_path, lambda *_: RECORD).dynamic_blocks(TURN)[0]
    assert json.loads(path.read_bytes()) == RECORD

@pytest.mark.parametrize("day,kind", [(date(2026, 3, 14), "weekend"), (date(2026, 3, 15), "weekend"),
    (date(2026, 10, 1), "holiday"), (date(2026, 10, 10), "workday"), (date(2026, 2, 14), "workday"),
    (date(2026, 9, 20), "workday"), (date(2027, 1, 2), "weekend"), (date(2027, 10, 1), "workday")])
def test_calendar(day: date, kind: str) -> None:
    assert day_kind(day) == kind and is_weekend(day) == (day.weekday() >= 5)

def test_configured_timezone(tmp_path: Path) -> None:
    assert 'date="2026-03-14" day="weekend" hour="0"' in context(tmp_path).dynamic_blocks(TURN)[0]
    assert 'date="2026-03-13" day="workday" hour="16"' in context(tmp_path, tz="UTC").dynamic_blocks(TURN)[0]

def row(hour: int, *, day: int = 14, msg_id: int = 1, role: str = "user") -> bytes:
    ts = int(datetime(2026, 3, day, hour, tzinfo=TZ).timestamp())
    return json.dumps({"msg_id": msg_id, "ts": ts, "role": role, "text": "never injected"}).encode() + b"\n"

@pytest.mark.parametrize("data,expected", [(row(0), True), (row(4), True), (row(5), False),
    (row(0, day=13), False), (row(0, role="assistant"), False), (b"\xff\nnot json\n" + row(0), True)])
def test_activity_window_and_bad_rows(tmp_path: Path, data: bytes, expected: bool) -> None:
    path = tmp_path / "raw_logs.jsonl"
    path.write_bytes(data)
    assert has_late_night_activity(path, datetime.fromtimestamp(NOW, TZ), 0, lambda: NOW) is expected

def test_cursor_filters_inclusively_without_modifying_inputs(tmp_path: Path) -> None:
    log, db = tmp_path / "raw_logs.jsonl", tmp_path / "fixture.db"
    raw = row(0, msg_id=2) + row(5, msg_id=3)
    log.write_bytes(raw)
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("CREATE TABLE system_state (key TEXT, value TEXT)")
        conn.execute("INSERT INTO system_state VALUES ('active_cursor_id', '2')")
    original_db = db.read_bytes()
    assert read_active_cursor(db, lambda: NOW) == 2
    assert "PC 深夜活跃" not in context(tmp_path).dynamic_blocks(TURN)[0]
    assert log.read_bytes() == raw and db.read_bytes() == original_db

def test_objective_single_block(tmp_path: Path) -> None:
    (tmp_path / "raw_logs.jsonl").write_bytes(row(0))
    block, = context(tmp_path, lambda *_: RECORD).dynamic_blocks(TURN)
    assert 0 < len(block) <= 300 and "天气代码 3；PC 深夜活跃" in block
    assert not re.search("你|我|适合|记得|注意|多云|晴|雨|never injected", block)

def test_no_information_without_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(inject, "__file__", str(tmp_path / "mods/ambient_context/inject.py"))
    monkeypatch.setattr(Path, "is_file", lambda _: False)
    inject.on_process_start()
    assert inject.dynamic_blocks(TURN) == inject.scheduled_jobs() == ()
    assert inject.render_block(None, None, False) is None

def test_scheduled_callback_catches_internal_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                   caplog: pytest.LogCaptureFixture) -> None:
    ctx = context(tmp_path)
    ((interval, callback),) = ctx.scheduled_jobs()
    assert isinstance(interval, float) and interval == 900.0 and callable(callback)
    def fail() -> None:
        raise RuntimeError("test refresh")
    monkeypatch.setattr(ctx.weather, "get", fail)
    callback()
    assert any(r.levelno == logging.ERROR and "scheduled weather refresh failed" in r.message for r in caplog.records)

@contextmanager
def fresh_mod(patch: pytest.MonkeyPatch) -> Iterator[None]:
    def names() -> list[str]:
        return [n for n in sys.modules if n in {"mods", "mods.ambient_context"} or n.startswith("mods.ambient_context.")]
    with patch.context() as scoped:
        for name in names():
            scoped.delitem(sys.modules, name)
        try:
            yield
        finally:
            for name in names():
                sys.modules.pop(name)

@pytest.mark.parametrize("enabled", [True, False])
def test_real_host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, enabled: bool) -> None:
    decl = tmp_path / "config/mods/ambient_context.yaml"
    decl.parent.mkdir(parents=True)
    decl.write_text(yaml.safe_dump({"enabled": enabled, "module": "mods.ambient_context"}), encoding="utf-8")
    copytree(REPO / "mods/ambient_context", tmp_path / "mods/ambient_context", ignore=lambda _, names: {"__pycache__"} & set(names))
    (tmp_path / "ARCHITECTURE.md").touch()
    raw = yaml.safe_load((REPO / "config.example.yaml").read_text(encoding="utf-8"))
    (tmp_path / "config.example.yaml").touch()
    raw["mod_host"].update(enabled=True, inject_enabled=True, gate_enabled=True)
    raw["async_worker"]["enabled"] = False
    raw["paths"].update(memory_dir="feed", db_path="fixture.db")
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(yaml.safe_dump({**raw, "timezone": "UTC"}), encoding="utf-8")
    cfg = load_config(cfg_path, repo_root=tmp_path)
    with fresh_mod(monkeypatch):
        with monkeypatch.context() as guard:
            original_open = Path.open
            def check_open(file: Path, *args: Any, **kwargs: Any) -> Any:
                assert file != cfg_path and file.name not in {"weather.json", "raw_logs.jsonl", "fixture.db"}
                return original_open(file, *args, **kwargs)
            guard.setattr(Path, "open", check_open)
            guard.setattr(weather.request, "build_opener", lambda *_: pytest.fail("network at import"))
            host = ModHost(tmp_path, cfg)
        assert not (tmp_path / "modsdata").exists()
        assert host.collect_dynamic_blocks(TURN) == host.scheduled_jobs() == ()
        host.call_hook("on_process_start")
        if enabled:
            impl = sys.modules["mods.ambient_context.inject"]
            impl._instance.weather.fetcher = lambda *_: RECORD
            block, = host.collect_dynamic_blocks(TURN)
            assert 'date="2026-03-13" day="workday" hour="16"' in block and "天气代码 3" in block
            assert len(host.scheduled_jobs()) == 1
            host.call_hook("on_process_stop")
        assert host.collect_dynamic_blocks(TURN) == host.collect_outbound() == host.scheduled_jobs() == ()
        assert host.gate_decision(TURN) is True
        if not enabled:
            assert "mods.ambient_context" not in sys.modules and not (tmp_path / "modsdata").exists()

def test_example_and_reexport_only() -> None:
    example = yaml.safe_load((REPO / "config/mods/ambient_context.example.yaml").read_text(encoding="utf-8"))
    assert example == {"enabled": False, "module": "mods.ambient_context",
                       "snapshot_exclude": ["modsdata/ambient_context/weather.json"]}
    shim = (REPO / "mods/ambient_context/__init__.py").read_text(encoding="utf-8")
    assert len(shim.splitlines()) <= 30 and all(isinstance(n, (ast.Expr, ast.ImportFrom, ast.Assign)) for n in ast.parse(shim).body)


def test_params_template(tmp_path: Path) -> None:
    data_dir = tmp_path / "modsdata/ambient_context"
    defaults = ambient_params.DEFAULTS
    assert ambient_params.load_params(data_dir) == defaults
    text = (data_dir / "params.yaml").read_text(encoding="utf-8")
    values = asdict(defaults)
    assert yaml.safe_load(text) == values
    assert len(text.encode("utf-8")) < 2048
    for comment, setting, (key, value) in zip(text.splitlines()[::2], text.splitlines()[1::2],
                                                values.items(), strict=True):
        assert comment.startswith("# ") and comment.endswith(f"（默认 {value}）")
        assert setting.startswith(f"{key}: ")


def test_params_unknown_key(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    (tmp_path / "params.yaml").write_text("weather_ttl_sec: 50\nunused_option: secret-value\n", encoding="utf-8")
    assert ambient_params.load_params(tmp_path) == replace(ambient_params.DEFAULTS, weather_ttl_sec=50)
    warnings = [r.message for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1 and "unused_option" in warnings[0] and "secret-value" not in warnings[0]


@pytest.mark.parametrize("coords", ["lat: 'bad-value'\nlon: true\n", "lat: -.inf\nlon: .nan\n", "lat: 91\nlon: -181\n"])
def test_params_invalid_values(tmp_path: Path, caplog: pytest.LogCaptureFixture, coords: str) -> None:
    (tmp_path / "params.yaml").write_text(coords + "weather_timeout_sec: 0\nmax_block_chars: 70\n", encoding="utf-8")
    assert ambient_params.load_params(tmp_path) == replace(ambient_params.DEFAULTS, max_block_chars=70)
    warnings = [r.message for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 3 and "bad-value" not in caplog.text
    for key in ("lat", "lon", "weather_timeout_sec"):
        assert any(key in warning and "expected" in warning for warning in warnings)


@pytest.mark.parametrize("raw", [b"\xff", b"[malformed-secret", b"[foo]", b"", b"bad: !!bool malformed-secret"])
def test_params_invalid_document_is_preserved(tmp_path: Path, caplog: pytest.LogCaptureFixture, raw: bytes) -> None:
    path = tmp_path / "params.yaml"
    path.write_bytes(raw)
    assert ambient_params.load_params(tmp_path) == ambient_params.DEFAULTS
    assert path.read_bytes() == raw
    assert len(caplog.records) == 1 and caplog.records[0].levelno == logging.WARNING
    assert "malformed-secret" not in caplog.text and caplog.records[0].exc_info is None


def test_params_import_does_not_create_data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    with fresh_mod(monkeypatch), monkeypatch.context() as guard:
        guard.setattr(Path, "open", lambda *_a, **_kw: pytest.fail("import accessed runtime files"))
        importlib.import_module("mods.ambient_context")
        assert not Path("modsdata").exists()


def test_params_used_on_start_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data_dir = tmp_path / "modsdata/ambient_context"
    data_dir.mkdir(parents=True)
    path = data_dir / "params.yaml"
    overrides = dict(lat=30, lon=130.5, weather_ttl_sec=20, weather_timeout_sec=2,
                     late_night_start_hour=23, late_night_end_hour=2, max_block_chars=100)
    path.write_text(yaml.safe_dump(overrides), encoding="utf-8")
    calls = []

    def fetch(lat: float, lon: float, *, timeout: int) -> weather.WeatherRecord:
        calls.append((lat, lon, timeout))
        return RECORD

    monkeypatch.setattr(inject, "find_repo_root", lambda _: tmp_path)
    monkeypatch.setattr(inject, "_input_config", lambda _: (tmp_path / "raw.jsonl", tmp_path / "cursor.db", TZ.key))
    monkeypatch.setattr(inject, "fetch_forecast", fetch)
    (tmp_path / "raw.jsonl").write_bytes(row(0))
    inject.on_process_start()
    runtime = inject._instance
    assert runtime.params == replace(ambient_params.DEFAULTS, **overrides)
    assert runtime.weather.ttl == inject.scheduled_jobs()[0][0] == 20
    path.write_text("weather_timeout_sec: 99\n", encoding="utf-8")
    block, = inject.dynamic_blocks(TURN)
    assert "PC 深夜活跃" in block and len(block) <= 100
    assert calls == [(30.0, 130.5, 2)]
    assert inject.dynamic_blocks(TURN) == (block,) and len(calls) == 1


def test_default_location_is_jiaojiang(tmp_path: Path) -> None:
    location = weather.DEFAULT_LOCATION
    assert location == weather.WeatherLocation(28.68, 121.44)
    url = weather.default_url(location.lat, location.lon)
    assert "latitude=28.68" in url and "longitude=121.44" in url
    ctx = context(tmp_path)
    assert (ctx.weather.lat, ctx.weather.lon) == (location.lat, location.lon)


@pytest.mark.parametrize(("hour", "expected"), [(22, False), (23, True), (0, True), (2, False)])
def test_custom_activity_window_wraps_midnight(tmp_path: Path, hour: int, expected: bool) -> None:
    path = tmp_path / "raw.jsonl"
    path.write_bytes(row(hour))
    assert has_late_night_activity(path, datetime.fromtimestamp(NOW, TZ), 0, lambda: NOW, 23, 2) is expected


def test_custom_cache_ttl_and_render_limit(tmp_path: Path) -> None:
    now = NOW
    seed(tmp_path, NOW - 4)
    calls = []

    def legacy_fetch(lat: float, lon: float) -> None:
        calls.append((lat, lon))

    ctx = inject.AmbientContext(data_dir=tmp_path / "cache", raw_log_path=tmp_path / "raw.jsonl",
                                db_path=tmp_path / "cursor.db", clock=lambda: now, fetcher=legacy_fetch,
                                params=replace(ambient_params.DEFAULTS, weather_ttl_sec=5, max_block_chars=1))
    assert ctx.dynamic_blocks(TURN) == () and not calls
    now += 1
    assert ctx.dynamic_blocks(TURN) == () and len(calls) == 1
    now += 4
    assert ctx.weather.get() is None and len(calls) == 1
    now += 1
    assert ctx.weather.get() is None and len(calls) == 2
