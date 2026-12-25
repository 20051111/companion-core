"""M2 气象感知 · Stage 1 数据层：参数 / 白名单抓取 / 缓存落盘（固定时钟，纯离线）。

口径：
- 全部用例走 ``tmp_path`` 隔离目录，**零真实网络 / 零真实 LLM / 零真实 embedding**；
  联网一律注入假 opener（``tests/conftest.py`` 已全局封禁 socket，本文件再叠一层兜底）。
- 只读仓库内 ``mods/weather_sense/**`` 源码，**不触碰** ``memory/`` 与 ``data/``。
- 后续 Stage 只在本文件**追加**用例，不得删改已有断言。
"""

from __future__ import annotations

import ast
import copy
import json
import logging
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import fields, replace
from pathlib import Path

import pytest
import yaml

from mods.weather_sense import MOD_NAME
from mods.weather_sense import cache as ws_cache
from mods.weather_sense import net as ws_net
from mods.weather_sense import params as ws_params

NOW = 1_800_000_000
PACKAGE = Path(__file__).resolve().parents[1] / "mods" / "weather_sense"
BASE_URL = "https://api.open-meteo.com:443/v1/forecast"
ALLOWED_URL = BASE_URL + "?latitude=39.9&longitude=116.4&timezone=auto&forecast_days=2&past_days=1"


# --------------------------------------------------------------------------- 夹具与假实现


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    """隔离工作目录，并让模块级联网入口在任何用例里都不可能真的出网。"""
    monkeypatch.chdir(tmp_path)

    def forbidden(*args, **kwargs):
        raise AssertionError("real network access is forbidden in unit tests")

    monkeypatch.setattr(ws_net, "_open", forbidden)


@pytest.fixture
def net_logs(caplog):
    caplog.set_level(logging.WARNING)
    return caplog


@pytest.fixture
def params_logs(caplog):
    caplog.set_level(logging.WARNING)
    return caplog


@pytest.fixture
def cache_logs(caplog):
    caplog.set_level(logging.WARNING)
    return caplog


def _warnings(caplog):
    return [record for record in caplog.records if record.levelno >= logging.WARNING]


class FakeResponse:
    """最小假响应：``status`` / ``headers`` / ``read(size)`` / ``close()``。"""

    def __init__(self, body=b'{"ok": true}', *, status=200, headers=None, read_error=None,
                 as_text=False):
        self._body = body
        self._offset = 0
        self._read_error = read_error
        self._as_text = as_text
        self.status = status
        self.headers = dict(headers or {})
        self.closed = False
        self.read_calls = 0

    def read(self, size=-1):
        self.read_calls += 1
        if self._read_error is not None:
            raise self._read_error
        if size is None or size < 0:
            size = len(self._body) - self._offset
        chunk = self._body[self._offset:self._offset + size]
        self._offset += len(chunk)
        return chunk.decode("utf-8") if self._as_text else bytes(chunk)

    def close(self):
        self.closed = True


class GetCodeResponse:
    """只有 ``getcode()`` 的旧式响应对象（无 ``status`` 属性）。"""

    def __init__(self, body=b'{"ok": true}'):
        self._body = body
        self._offset = 0
        self.closed = False

    def getcode(self):
        return 200

    def read(self, size=-1):
        if size is None or size < 0:
            size = len(self._body) - self._offset
        chunk = self._body[self._offset:self._offset + size]
        self._offset += len(chunk)
        return bytes(chunk)

    def close(self):
        self.closed = True


class FakeOpener:
    """假 opener：记录 ``(request, timeout)``，可返回假响应或抛异常。"""

    def __init__(self, response=None, error=None):
        self.response = response
        self.error = error
        self.calls = []

    def __call__(self, request, timeout):
        self.calls.append((request, timeout))
        if self.error is not None:
            raise self.error
        return self.response


# --------------------------------------------------------------------------- 白名单常量


def test_mod_name_and_approved_egress_constants():
    assert MOD_NAME == "weather_sense"
    assert ws_net.ALLOWED_SCHEME == "https"
    assert ws_net.ALLOWED_HOST == "api.open-meteo.com"
    assert ws_net.ALLOWED_PORT == 443
    assert ws_net.ALLOWED_PATH == "/v1/forecast"
    assert ws_net.TIMEOUT_SECONDS == 10.0
    assert ws_net.MAX_RESPONSE_BYTES == 1024 * 1024
    for credential_key in ("apikey", "api_key", "token", "key", "appid", "access_token"):
        assert credential_key not in ws_net.ALLOWED_QUERY_KEYS


def test_default_opener_disables_proxies_and_guards_redirects(monkeypatch):
    """代理必须被**显式**禁用、重定向必须被**显式**守卫。

    注意：CPython 的 ``OpenerDirector.add_handler()`` 只把暴露协议方法（如
    ``https_open``）的处理器登记进 ``opener.handlers``；空 proxies 的
    ``ProxyHandler({})`` 不暴露任何 ``<scheme>_open``，因此不会出现在
    ``opener.handlers`` 里，但它确实顶掉了 build_opener 的默认 ProxyHandler。
    所以这里同时断言「传入 build_opener 的 handler 元组」与「最终 opener 的行为」。
    """
    captured = {}
    real_build_opener = urllib.request.build_opener

    def spy_build_opener(*handlers, **kwargs):
        captured["handlers"] = tuple(handlers)
        return real_build_opener(*handlers, **kwargs)

    monkeypatch.setattr(urllib.request, "build_opener", spy_build_opener)
    opener = ws_net._default_opener()

    # ① 传入 build_opener 的 handler：显式禁用代理 + 显式守卫重定向
    assert "handlers" in captured, "the opener must be built from explicit handlers"
    passed = captured["handlers"]
    assert any(isinstance(handler, ws_net._GuardedRedirectHandler) for handler in passed)
    proxies = [handler for handler in passed
               if isinstance(handler, urllib.request.ProxyHandler)]
    assert proxies and all(handler.proxies == {} for handler in proxies)

    # ② 最终 opener 的行为：重定向守卫在位，且没有任何非空代理配置被启用
    assert any(isinstance(handler, ws_net._GuardedRedirectHandler) for handler in opener.handlers)
    for handler in opener.handlers:
        if isinstance(handler, urllib.request.ProxyHandler):
            assert handler.proxies == {}


# --------------------------------------------------------------------------- 白名单校验


@pytest.mark.parametrize("url", [
    BASE_URL,
    "https://api.open-meteo.com/v1/forecast",
    ALLOWED_URL,
    BASE_URL + "?daily=temperature_2m_max,precipitation_sum",
])
def test_white_listed_urls_are_accepted(url):
    ws_net.validate_url(url)
    assert ws_net.is_allowed_url(url) is True


@pytest.mark.parametrize("url,category", [
    ("http://api.open-meteo.com/v1/forecast", "scheme"),
    ("ftp://api.open-meteo.com/v1/forecast", "scheme"),
    ("//api.open-meteo.com/v1/forecast", "scheme"),
    ("https://evil.example.com/v1/forecast", "host"),
    ("https://api.open-meteo.com.evil.com/v1/forecast", "host"),
    ("https://api.open-meteo.com/v1/archive", "path"),
    ("https://api.open-meteo.com/v1/forecast/extra", "path"),
    ("https://user:pass@api.open-meteo.com/v1/forecast", "credentials"),
    ("https://user@api.open-meteo.com/v1/forecast", "credentials"),
    (BASE_URL + "#fragment", "forbidden_char"),
    (BASE_URL + "?latitude=39.9\n", "forbidden_char"),
    (BASE_URL + "?latitude=\x00", "forbidden_char"),
    (BASE_URL + "?latitude=39.9\x7f", "forbidden_char"),
    (" " + BASE_URL, "forbidden_char"),
    (BASE_URL + "?apikey=secret", "query_key"),
    (BASE_URL + "?latitude=39.9;drop", "query_value"),
    (BASE_URL + "?latitude", "query"),
])
def test_urls_outside_the_white_list_are_rejected(url, category):
    with pytest.raises(ws_net.UrlRejected) as excinfo:
        ws_net.validate_url(url)
    assert excinfo.value.category == category
    assert ws_net.is_allowed_url(url) is False


def test_non_443_port_is_rejected():
    url = "https://api.open-meteo.com:8443/v1/forecast"
    with pytest.raises(ws_net.UrlRejected) as excinfo:
        ws_net.validate_url(url)
    assert excinfo.value.category in {"host", "port"}
    assert ws_net.is_allowed_url(url) is False


def test_host_match_is_exact():
    assert ws_net.is_allowed_url("https://API.Open-Meteo.com/v1/forecast") is False


@pytest.mark.parametrize("url", [None, 123, b"https://api.open-meteo.com/v1/forecast", "", object()])
def test_non_string_and_empty_urls_are_rejected(url):
    with pytest.raises(ws_net.UrlRejected) as excinfo:
        ws_net.validate_url(url)
    assert excinfo.value.category == "malformed"
    assert ws_net.is_allowed_url(url) is False


def test_rejected_url_never_reaches_the_opener_and_logs_only_a_category(net_logs):
    opener = FakeOpener(FakeResponse(b"{}"))
    assert ws_net.fetch("https://evil.example.com/v1/forecast?token=SECRET", opener=opener) is None
    assert opener.calls == []
    records = _warnings(net_logs)
    assert len(records) == 1
    message = records[0].getMessage()
    assert "category=host" in message
    assert "SECRET" not in message and "evil.example.com" not in message


def test_credentialed_url_never_reaches_the_opener(net_logs):
    opener = FakeOpener(FakeResponse(b"{}"))
    assert ws_net.fetch("https://user:pass@api.open-meteo.com/v1/forecast", opener=opener) is None
    assert opener.calls == []
    records = _warnings(net_logs)
    assert len(records) == 1
    assert "category=credentials" in records[0].getMessage()
    assert "pass" not in records[0].getMessage()


# --------------------------------------------------------------------------- URL 拼装


def test_build_forecast_url_stays_inside_the_white_list():
    url = ws_net.build_forecast_url(39.90, 116.40, daily=("temperature_2m_max", "precipitation_sum"),
                                    forecast_days=2, past_days=1)
    assert ws_net.is_allowed_url(url)
    parts = urllib.parse.urlsplit(url)
    assert (parts.scheme, parts.netloc, parts.path) == ("https", "api.open-meteo.com:443", "/v1/forecast")
    query = dict(urllib.parse.parse_qsl(parts.query))
    assert query["latitude"] == "39.9"
    assert query["longitude"] == "116.4"
    assert query["daily"] == "temperature_2m_max,precipitation_sum"
    assert query["forecast_days"] == "2"
    assert query["past_days"] == "1"
    assert query["timezone"] == "auto"


@pytest.mark.parametrize("override", [
    {"latitude": 91},
    {"longitude": -181},
    {"latitude": True},
    {"longitude": "116.40"},
    {"daily": ("bad name",)},
    {"daily": ("temperature_2m_max;drop",)},
    {"hourly": (1,)},
    {"forecast_days": 17},
    {"past_days": -1},
    {"forecast_days": True},
    {"timezone": "auto;drop"},
    {"temperature_unit": "celsius;x"},
])
def test_build_forecast_url_rejects_unapproved_arguments(override):
    arguments = {"latitude": 39.90, "longitude": 116.40}
    arguments.update(override)
    with pytest.raises(ValueError):
        ws_net.build_forecast_url(**arguments)


# --------------------------------------------------------------------------- 抓取成功路径


def test_fetch_returns_parsed_payload_and_closes_the_response(net_logs):
    response = FakeResponse(b'{"daily": {"time": ["2026-12-17"]}}')
    opener = FakeOpener(response)
    assert ws_net.fetch(ALLOWED_URL, opener=opener) == {"daily": {"time": ["2026-12-17"]}}
    assert response.closed is True
    assert _warnings(net_logs) == []
    request, timeout = opener.calls[0]
    assert request.full_url == ALLOWED_URL
    assert request.get_method() == "GET"
    assert request.data is None
    assert {key.lower() for key in request.headers} == {"accept", "user-agent"}
    assert timeout == ws_net.TIMEOUT_SECONDS == 10.0


def test_fetch_accepts_a_legacy_response_without_status_attribute(net_logs):
    response = GetCodeResponse(b'{"ok": true}')
    assert ws_net.fetch(ALLOWED_URL, opener=FakeOpener(response)) == {"ok": True}
    assert response.closed is True
    assert _warnings(net_logs) == []


def test_fetch_falls_back_to_the_injectable_module_opener(monkeypatch):
    response = FakeResponse(b'{"ok": true}')
    seen = []

    def fake_open(request, timeout):
        seen.append((request, timeout))
        return response

    monkeypatch.setattr(ws_net, "_open", fake_open)
    assert ws_net.fetch(ALLOWED_URL) == {"ok": True}
    assert len(seen) == 1
    assert seen[0][1] == 10.0
    assert response.closed is True


def test_fetch_forecast_builds_and_fetches(net_logs):
    response = FakeResponse(b'{"daily": {}}')
    opener = FakeOpener(response)
    payload = ws_net.fetch_forecast(39.90, 116.40, opener=opener, daily=("temperature_2m_max",))
    assert payload == {"daily": {}}
    request, _ = opener.calls[0]
    assert ws_net.is_allowed_url(request.full_url)
    assert _warnings(net_logs) == []


def test_fetch_forecast_degrades_when_the_url_cannot_be_built(net_logs):
    opener = FakeOpener(FakeResponse(b"{}"))
    assert ws_net.fetch_forecast(999, 116.40, opener=opener) is None
    assert opener.calls == []
    records = _warnings(net_logs)
    assert len(records) == 1
    assert "category=argument" in records[0].getMessage()


# --------------------------------------------------------------------------- 超时 / 上限 / 降级


@pytest.mark.parametrize("error,category", [
    (TimeoutError("slow"), "timeout"),
    (urllib.error.URLError(TimeoutError("slow")), "timeout"),
    (urllib.error.URLError("dns boom"), "network"),
    (OSError("connection reset"), "network"),
    (urllib.error.HTTPError(BASE_URL, 503, "Service Unavailable", {}, None), "http_status"),
])
def test_network_failures_degrade_to_none_with_one_desensitized_warning(net_logs, error, category):
    opener = FakeOpener(error=error)
    assert ws_net.fetch(ALLOWED_URL, opener=opener) is None
    records = _warnings(net_logs)
    assert len(records) == 1
    assert records[0].levelno == logging.WARNING
    assert records[0].name == ws_net.__name__
    message = records[0].getMessage()
    assert f"category={category}" in message
    for leaked in ("slow", "boom", "reset", "Service Unavailable", BASE_URL, "latitude", "open-meteo"):
        assert leaked not in message


def test_timeout_while_reading_the_body_is_isolated(net_logs):
    response = FakeResponse(b"{}", read_error=TimeoutError("slow"))
    assert ws_net.fetch(ALLOWED_URL, opener=FakeOpener(response)) is None
    assert response.closed is True
    records = _warnings(net_logs)
    assert len(records) == 1
    assert "category=timeout" in records[0].getMessage()
    assert "slow" not in records[0].getMessage()


def test_non_200_status_is_rejected_without_reading_the_body(net_logs):
    response = FakeResponse(b'{"ok": true}', status=503)
    assert ws_net.fetch(ALLOWED_URL, opener=FakeOpener(response)) is None
    assert response.read_calls == 0
    assert response.closed is True
    records = _warnings(net_logs)
    assert len(records) == 1
    assert "category=http_status" in records[0].getMessage()


def test_declared_content_length_above_the_limit_aborts_before_reading(net_logs):
    response = FakeResponse(b"{}", headers={"Content-Length": str(ws_net.MAX_RESPONSE_BYTES + 1)})
    assert ws_net.fetch(ALLOWED_URL, opener=FakeOpener(response)) is None
    assert response.read_calls == 0
    assert response.closed is True
    records = _warnings(net_logs)
    assert len(records) == 1
    assert "category=oversize" in records[0].getMessage()


def test_response_body_limit_is_enforced_at_one_megabyte(net_logs):
    limit = ws_net.MAX_RESPONSE_BYTES
    head = b'{"ok": true}'
    exact = FakeResponse(head + b" " * (limit - len(head)))
    assert ws_net.fetch(ALLOWED_URL, opener=FakeOpener(exact)) == {"ok": True}
    assert _warnings(net_logs) == []
    net_logs.clear()
    over = FakeResponse(head + b" " * (limit - len(head) + 1))
    assert ws_net.fetch(ALLOWED_URL, opener=FakeOpener(over)) is None
    assert over.closed is True
    records = _warnings(net_logs)
    assert len(records) == 1
    assert "category=oversize" in records[0].getMessage()


def test_max_bytes_argument_is_honoured(net_logs):
    response = FakeResponse(b'{"ok": true}')
    assert ws_net.fetch(ALLOWED_URL, opener=FakeOpener(response), max_bytes=8) is None
    records = _warnings(net_logs)
    assert len(records) == 1
    assert "category=oversize" in records[0].getMessage()


@pytest.mark.parametrize("override", [
    {"timeout": 0},
    {"timeout": -1},
    {"timeout": "soon"},
    {"max_bytes": 0},
    {"max_bytes": -1},
    {"max_bytes": "big"},
])
def test_invalid_fetch_arguments_never_touch_the_network(net_logs, override):
    opener = FakeOpener(FakeResponse(b'{"ok": true}'))
    assert ws_net.fetch(ALLOWED_URL, opener=opener, **override) is None
    assert opener.calls == []
    records = _warnings(net_logs)
    assert len(records) == 1
    assert "category=argument" in records[0].getMessage()


@pytest.mark.parametrize("body,category", [
    (b"not json at all", "bad_json"),
    (b'{"ok": true', "bad_json"),
    (b"\xff\xfe\x00", "bad_json"),
    (b"[1, 2, 3]", "bad_payload"),
])
def test_unparsable_payloads_are_rejected_without_leaking_the_body(net_logs, body, category):
    response = FakeResponse(body)
    assert ws_net.fetch(ALLOWED_URL, opener=FakeOpener(response)) is None
    assert response.closed is True
    records = _warnings(net_logs)
    assert len(records) == 1
    message = records[0].getMessage()
    assert f"category={category}" in message
    assert "not json at all" not in message


def test_non_bytes_chunks_are_rejected(net_logs):
    response = FakeResponse(b'{"ok": true}', as_text=True)
    assert ws_net.fetch(ALLOWED_URL, opener=FakeOpener(response)) is None
    records = _warnings(net_logs)
    assert len(records) == 1
    assert "category=bad_payload" in records[0].getMessage()


# --------------------------------------------------------------------------- 重定向越界


def test_redirect_to_an_out_of_bounds_location_fails_once(net_logs):
    handler = ws_net._GuardedRedirectHandler()

    def opener(request, timeout):
        handler.redirect_request(request, None, 302, "Found", {},
                                "https://evil.example.com/v1/forecast")
        raise AssertionError("out-of-bounds redirect should have been rejected")

    assert ws_net.fetch(ALLOWED_URL, opener=opener) is None
    records = _warnings(net_logs)
    assert len(records) == 1
    assert "category=host" in records[0].getMessage()


@pytest.mark.parametrize("location,category", [
    ("http://api.open-meteo.com/v1/forecast", "scheme"),
    ("https://evil.example.com/v1/forecast", "host"),
    ("https://api.open-meteo.com/v1/archive", "path"),
    ("https://user:pass@api.open-meteo.com/v1/forecast", "credentials"),
])
def test_guard_rejects_redirect_targets_outside_the_white_list(location, category):
    handler = ws_net._GuardedRedirectHandler()
    request = urllib.request.Request(ALLOWED_URL, method="GET")
    with pytest.raises(ws_net.UrlRejected) as excinfo:
        handler.redirect_request(request, None, 302, "Found", {}, location)
    assert excinfo.value.category == category


def test_guard_allows_a_redirect_that_stays_inside_the_white_list():
    handler = ws_net._GuardedRedirectHandler()
    request = urllib.request.Request(ALLOWED_URL, method="GET")
    redirected = handler.redirect_request(request, None, 302, "Found", {}, ALLOWED_URL)
    assert redirected.full_url == ALLOWED_URL
    assert redirected.get_method() == "GET"


# --------------------------------------------------------------------------- 参数层


def test_missing_params_file_writes_an_annotated_template(params_logs, tmp_path):
    path = tmp_path / "modsdata" / "weather_sense" / "params.yaml"
    loaded = ws_params.load_params(path)
    assert loaded == ws_params.DEFAULTS
    assert loaded.latitude is None and loaded.longitude is None
    assert path.is_file()
    text = path.read_text(encoding="utf-8")
    assert text.lstrip().startswith("#")
    assert "纬度" in text and "默认 未配置" in text
    names = [field.name for field in fields(ws_params.Params)]
    for name in names:
        assert name in text
    assert text.count("（默认 ") == len(names)
    assert _warnings(params_logs) == []
    assert ws_params.load_params(path) == ws_params.DEFAULTS
    assert _warnings(params_logs) == []


def test_missing_params_file_honours_custom_defaults(params_logs, tmp_path):
    custom = replace(ws_params.DEFAULTS, latitude=1.5)
    path = tmp_path / "params.yaml"
    assert ws_params.load_params(path, custom) == custom
    assert "默认 1.5" in path.read_text(encoding="utf-8")
    assert _warnings(params_logs) == []


def test_valid_overrides_are_applied(params_logs, tmp_path):
    path = tmp_path / "params.yaml"
    path.write_text(yaml.safe_dump({
        "latitude": 31.23,
        "longitude": 121.47,
        "cache_ttl_seconds": 600,
        "refresh_interval_seconds": 1800,
        "request_timeout_seconds": 5.5,
        "max_response_bytes": 2048,
        "cliff_delta_celsius": 6.5,
        "feels_like_gap_celsius": 4,
        "severe_precipitation_mm": 30,
        "strong_wind_kmh": 40,
        "severe_weather_codes": [95, 65],
        "overcast_streak_days": 5,
        "anomaly_cooldown_seconds": 3600,
        "daily_mention_lock_seconds": 0,
    }, allow_unicode=True), encoding="utf-8")
    loaded = ws_params.load_params(path)
    assert (loaded.latitude, loaded.longitude) == (31.23, 121.47)
    assert loaded.cache_ttl_seconds == 600
    assert loaded.refresh_interval_seconds == 1800
    assert loaded.request_timeout_seconds == 5.5
    assert loaded.max_response_bytes == 2048
    assert loaded.cliff_delta_celsius == 6.5
    assert loaded.feels_like_gap_celsius == 4
    assert loaded.severe_precipitation_mm == 30
    assert loaded.strong_wind_kmh == 40
    assert loaded.severe_weather_codes == (65, 95)
    assert loaded.overcast_streak_days == 5
    assert loaded.anomaly_cooldown_seconds == 3600
    assert loaded.daily_mention_lock_seconds == 0
    assert _warnings(params_logs) == []


def test_invalid_values_fall_back_to_defaults_with_one_warning_each(params_logs, tmp_path):
    path = tmp_path / "params.yaml"
    path.write_text(yaml.safe_dump({
        "latitude": 999,
        "longitude": True,
        "cache_ttl_seconds": "900",
        "request_timeout_seconds": 0,
        "severe_weather_codes": "95",
        "overcast_streak_days": 0,
    }, allow_unicode=True), encoding="utf-8")
    assert ws_params.load_params(path) == ws_params.DEFAULTS
    records = _warnings(params_logs)
    assert len(records) == 6
    assert all(record.levelno == logging.WARNING for record in records)
    assert all(record.name == ws_params.__name__ for record in records)


def test_unknown_keys_are_ignored_without_leaking_values(params_logs, tmp_path):
    path = tmp_path / "params.yaml"
    path.write_text("latitude: 30.5\nmystery_switch: SUPER-SECRET-VALUE\n", encoding="utf-8")
    loaded = ws_params.load_params(path)
    assert loaded.latitude == 30.5
    assert not hasattr(loaded, "mystery_switch")
    records = _warnings(params_logs)
    assert len(records) == 1
    assert "mystery_switch" in records[0].getMessage()
    assert "SUPER-SECRET-VALUE" not in records[0].getMessage()


def test_non_string_keys_are_ignored_with_one_warning(params_logs, tmp_path):
    path = tmp_path / "params.yaml"
    path.write_text("1: 2\n", encoding="utf-8")
    assert ws_params.load_params(path) == ws_params.DEFAULTS
    assert len(_warnings(params_logs)) == 1


def test_corrupted_params_file_is_never_overwritten(params_logs, tmp_path):
    path = tmp_path / "params.yaml"
    original = b"latitude: [39.90, 116.40\n"
    path.write_bytes(original)
    assert ws_params.load_params(path) == ws_params.DEFAULTS
    assert path.read_bytes() == original
    records = _warnings(params_logs)
    assert len(records) == 1
    assert "39.90" not in records[0].getMessage()


@pytest.mark.parametrize("original", [b"", b"- 39.90\n- 116.40\n", b"just a string\n"])
def test_non_mapping_params_file_falls_back_without_overwriting(params_logs, tmp_path, original):
    path = tmp_path / "params.yaml"
    path.write_bytes(original)
    assert ws_params.load_params(path) == ws_params.DEFAULTS
    assert path.read_bytes() == original
    assert len(_warnings(params_logs)) == 1


def test_unreadable_params_paths_never_raise(params_logs, tmp_path):
    assert ws_params.load_params(tmp_path) == ws_params.DEFAULTS
    assert len(_warnings(params_logs)) == 1
    params_logs.clear()
    assert ws_params.load_params(12345) == ws_params.DEFAULTS
    assert len(_warnings(params_logs)) == 1


# --------------------------------------------------------------------------- 缓存落盘


def _data_dir(tmp_path):
    return tmp_path / "modsdata" / "weather_sense"


def test_state_paths_live_under_the_mod_data_directory(tmp_path):
    data_dir = _data_dir(tmp_path)
    assert ws_cache.forecast_path(data_dir) == data_dir / "cache" / "forecast.json"
    assert ws_cache.cooldown_path(data_dir) == data_dir / "cooldown.json"
    assert ws_cache.forecast_path(data_dir).suffix == ".json"
    assert ws_cache.cooldown_path(data_dir).suffix == ".json"
    assert ws_cache.DEFAULT_TTL_SECONDS == 900
    assert ws_cache.MAX_FORECAST_BYTES < 20 * 1024 * 1024
    assert ws_cache.MAX_COOLDOWN_BYTES < 20 * 1024 * 1024


def test_forecast_cache_round_trip_and_ttl(tmp_path, cache_logs):
    data_dir = _data_dir(tmp_path)
    payload = {"daily": {"time": ["2026-12-17", "2026-12-18"],
                         "temperature_2m_max": [12.5, 14.0]}}
    assert ws_cache.save_forecast(data_dir, payload, now=NOW) is True
    assert ws_cache.load_forecast(data_dir, now=NOW) == (payload, True)
    assert ws_cache.load_forecast(data_dir, now=NOW + 900) == (payload, True)
    assert ws_cache.load_forecast(data_dir, now=NOW + 901) == (payload, False)
    assert ws_cache.load_forecast(data_dir, now=NOW - 1)[1] is False
    assert ws_cache.load_forecast(data_dir, now=NOW + 500, ttl=1000)[1] is True
    assert ws_cache.load_forecast(data_dir, now=NOW + 500, ttl=0)[1] is True
    assert ws_cache.load_forecast(data_dir, now=NOW + 500, ttl=-5)[1] is True
    assert ws_cache.load_forecast(data_dir, now=NOW + 500, ttl=True)[1] is True
    assert _warnings(cache_logs) == []
    saved = json.loads(ws_cache.forecast_path(data_dir).read_text(encoding="utf-8"))
    assert saved["fetched_at"] == NOW
    assert saved["data"] == payload
    assert sorted(path.name for path in ws_cache.forecast_path(data_dir).parent.iterdir()) == [
        "forecast.json",
    ]
    assert {path.suffix for path in data_dir.rglob("*") if path.is_file()} == {".json"}


def test_missing_forecast_cache_is_silent(tmp_path, cache_logs):
    assert ws_cache.load_forecast(_data_dir(tmp_path), now=NOW) == (None, False)
    assert _warnings(cache_logs) == []


def test_corrupted_forecast_cache_degrades_without_overwriting(tmp_path, cache_logs):
    data_dir = _data_dir(tmp_path)
    path = ws_cache.forecast_path(data_dir)
    path.parent.mkdir(parents=True)
    original = b'{"fetched_at": 1, "data": {'
    path.write_bytes(original)
    assert ws_cache.load_forecast(data_dir, now=NOW) == (None, False)
    assert path.read_bytes() == original
    records = _warnings(cache_logs)
    assert len(records) == 1
    assert "fetched_at" not in records[0].getMessage()


@pytest.mark.parametrize("envelope", [
    {"data": {}},
    {"fetched_at": "soon", "data": {}},
    {"fetched_at": -5, "data": {}},
    {"fetched_at": NOW, "data": []},
    {"fetched_at": NOW},
    [],
    "text",
])
def test_invalid_forecast_envelopes_are_rejected(tmp_path, cache_logs, envelope):
    data_dir = _data_dir(tmp_path)
    path = ws_cache.forecast_path(data_dir)
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(envelope), encoding="utf-8")
    assert ws_cache.load_forecast(data_dir, now=NOW) == (None, False)
    assert len(_warnings(cache_logs)) == 1


def test_oversized_forecast_cache_is_rejected(tmp_path, cache_logs):
    data_dir = _data_dir(tmp_path)
    path = ws_cache.forecast_path(data_dir)
    path.parent.mkdir(parents=True)
    path.write_bytes(b'{"fetched_at": 1, "data": {}}' + b" " * ws_cache.MAX_FORECAST_BYTES)
    assert ws_cache.load_forecast(data_dir, now=NOW) == (None, False)
    records = _warnings(cache_logs)
    assert len(records) == 1
    assert "size limit" in records[0].getMessage()


def test_save_forecast_refuses_invalid_or_oversized_payloads(tmp_path, cache_logs):
    data_dir = _data_dir(tmp_path)
    assert ws_cache.save_forecast(data_dir, ["not", "a", "mapping"], now=NOW) is False
    assert len(_warnings(cache_logs)) == 1
    cache_logs.clear()
    assert ws_cache.save_forecast(
        data_dir, {"blob": "x" * (ws_cache.MAX_FORECAST_BYTES + 10)}, now=NOW) is False
    assert len(_warnings(cache_logs)) == 1
    assert not ws_cache.forecast_path(data_dir).exists()
    cache_logs.clear()
    assert ws_cache.save_forecast(data_dir, {"bad": float("nan")}, now=NOW) is False
    assert len(_warnings(cache_logs)) == 1
    assert not ws_cache.forecast_path(data_dir).exists()


def test_failed_atomic_write_keeps_the_directory_clean(tmp_path, cache_logs):
    data_dir = _data_dir(tmp_path)
    data_dir.mkdir(parents=True)
    (data_dir / "cache").write_text("not a directory", encoding="utf-8")
    assert ws_cache.save_forecast(data_dir, {"ok": True}, now=NOW) is False
    records = _warnings(cache_logs)
    assert len(records) == 1
    assert not ws_cache.forecast_path(data_dir).exists()
    assert [path.name for path in data_dir.iterdir()] == ["cache"]


@pytest.mark.parametrize("part", ["memory", "data", ".git"])
def test_protected_directories_are_never_touched(tmp_path, cache_logs, part):
    data_dir = tmp_path / part / "weather_sense"
    assert ws_cache.save_forecast(data_dir, {"ok": True}, now=NOW) is False
    assert ws_cache.load_forecast(data_dir, now=NOW) == (None, False)
    assert ws_cache.save_cooldown(data_dir, {}) is False
    assert ws_cache.load_cooldown(data_dir) == {}
    assert not (tmp_path / part).exists()
    assert len(_warnings(cache_logs)) == 4


def test_non_whitelisted_extensions_are_rejected(tmp_path, cache_logs, monkeypatch):
    monkeypatch.setattr(ws_cache, "FORECAST_FILE_NAME", "forecast.sqlite")
    data_dir = _data_dir(tmp_path)
    assert ws_cache.save_forecast(data_dir, {"ok": True}, now=NOW) is False
    assert ws_cache.load_forecast(data_dir, now=NOW) == (None, False)
    assert len(_warnings(cache_logs)) == 2
    assert not data_dir.exists()


def test_parent_traversal_is_rejected(tmp_path, cache_logs, monkeypatch):
    monkeypatch.setattr(ws_cache, "CACHE_DIR_NAME", "..")
    data_dir = _data_dir(tmp_path)
    assert ws_cache.save_forecast(data_dir, {"ok": True}, now=NOW) is False
    assert len(_warnings(cache_logs)) == 1
    assert not (tmp_path / "modsdata" / "forecast.json").exists()


def test_paths_outside_the_mod_data_directory_are_rejected(tmp_path, cache_logs, monkeypatch):
    outside = tmp_path / "elsewhere"
    monkeypatch.setattr(ws_cache, "forecast_path", lambda root: outside / "forecast.json")
    data_dir = _data_dir(tmp_path)
    assert ws_cache.save_forecast(data_dir, {"ok": True}, now=NOW) is False
    assert ws_cache.load_forecast(data_dir, now=NOW) == (None, False)
    assert len(_warnings(cache_logs)) == 2
    assert not outside.exists()


# --------------------------------------------------------------------------- 冷却与防复读状态


def test_cooldown_round_trip(tmp_path, cache_logs):
    data_dir = _data_dir(tmp_path)
    entries = {
        "heavy_rain": {"last_sent_at": NOW - 10, "last_spark_at": NOW - 20,
                       "mentioned_day": "2026-12-17"},
        "cold_snap": {"last_sent_at": 0, "last_spark_at": 0, "mentioned_day": ""},
    }
    assert ws_cache.save_cooldown(data_dir, entries) is True
    assert ws_cache.load_cooldown(data_dir) == entries
    assert _warnings(cache_logs) == []
    assert sorted(path.name for path in data_dir.iterdir()) == ["cooldown.json"]


def test_legacy_cooldown_defaults_spark_timestamp_without_migrating_passive_time(tmp_path):
    data_dir = _data_dir(tmp_path)
    legacy = {"rain": {"last_sent_at": NOW - 10, "mentioned_day": "2026-12-17"}}
    assert ws_cache.save_cooldown(data_dir, legacy) is True
    loaded = ws_cache.load_cooldown(data_dir)
    assert loaded == {"rain": {"last_sent_at": NOW - 10, "last_spark_at": 0.0,
                               "mentioned_day": "2026-12-17"}}
    assert loaded["rain"]["last_sent_at"] == NOW - 10


def test_missing_cooldown_state_is_silent(tmp_path, cache_logs):
    assert ws_cache.load_cooldown(_data_dir(tmp_path)) == {}
    assert _warnings(cache_logs) == []


@pytest.mark.parametrize("body", [
    {"entries": []},
    {"entries": {"rain": []}},
    {"entries": {"rain": {"last_sent_at": -1}}},
    {"entries": {"rain": {"last_sent_at": "soon"}}},
    {"entries": {"rain": {"last_spark_at": -1}}},
    {"entries": {"rain": {"last_sent_at": NOW, "last_spark_at": "soon"}}},
    {"entries": {"rain": {"last_sent_at": NOW, "mentioned_day": "2026-13-45"}}},
    {"entries": {"rain": {"last_sent_at": NOW, "mentioned_day": "yesterday"}}},
    {"entries": {"r" * 41: {"last_sent_at": NOW}}},
    {"entries": {"rain\n": {"last_sent_at": NOW}}},
    {"entries": {f"l{index}": {"last_sent_at": NOW}
                 for index in range(ws_cache.MAX_COOLDOWN_ENTRIES + 1)}},
    [],
])
def test_invalid_cooldown_files_fall_back_without_overwriting(tmp_path, cache_logs, body):
    data_dir = _data_dir(tmp_path)
    path = ws_cache.cooldown_path(data_dir)
    path.parent.mkdir(parents=True)
    original = json.dumps(body).encode("utf-8")
    path.write_bytes(original)
    assert ws_cache.load_cooldown(data_dir) == {}
    assert path.read_bytes() == original
    assert len(_warnings(cache_logs)) == 1


def test_oversized_cooldown_file_is_rejected(tmp_path, cache_logs):
    data_dir = _data_dir(tmp_path)
    path = ws_cache.cooldown_path(data_dir)
    path.parent.mkdir(parents=True)
    path.write_bytes(b'{"entries": {}}' + b" " * ws_cache.MAX_COOLDOWN_BYTES)
    assert ws_cache.load_cooldown(data_dir) == {}
    records = _warnings(cache_logs)
    assert len(records) == 1
    assert "size limit" in records[0].getMessage()


@pytest.mark.parametrize("entries", [
    ["rain"],
    {"rain": {"last_sent_at": -1}},
    {"rain": {"last_spark_at": -1}},
    {"rain": {"last_sent_at": NOW, "last_spark_at": "soon"}},
    {"rain": {"last_sent_at": NOW, "mentioned_day": "2026-13-45"}},
    {"r" * 41: {"last_sent_at": NOW}},
    {f"l{index}": {"last_sent_at": NOW}
     for index in range(ws_cache.MAX_COOLDOWN_ENTRIES + 1)},
])
def test_save_cooldown_refuses_invalid_states(tmp_path, cache_logs, entries):
    data_dir = _data_dir(tmp_path)
    assert ws_cache.save_cooldown(data_dir, entries) is False
    assert len(_warnings(cache_logs)) == 1
    assert not ws_cache.cooldown_path(data_dir).exists()


def test_prune_cooldown_is_pure_and_keeps_today_and_recent_entries():
    today = ws_cache.day_key(NOW)
    entries = {
        "recent": {"last_sent_at": NOW - 100, "mentioned_day": ""},
        "expired": {"last_sent_at": NOW - 20 * 86400, "mentioned_day": ""},
        "today_only": {"last_sent_at": NOW - 20 * 86400, "mentioned_day": today},
        "spark_recent": {"last_sent_at": NOW - 20 * 86400,
                         "last_spark_at": NOW - 50, "mentioned_day": ""},
        "broken_spark": {"last_sent_at": NOW, "last_spark_at": -1},
        "broken": {"last_sent_at": -1},
        "not_a_dict": [],
    }
    snapshot = copy.deepcopy(entries)
    pruned = ws_cache.prune_cooldown(entries, now=NOW)
    assert set(pruned) == {"recent", "today_only", "spark_recent"}
    assert entries == snapshot
    assert ws_cache.prune_cooldown("nope") == {}
    assert set(ws_cache.prune_cooldown(entries, now=NOW, retention_seconds=0)) == {
        "recent", "today_only", "spark_recent",
    }
    assert set(ws_cache.prune_cooldown(entries, now=NOW, retention_seconds=30 * 86400)) == {
        "recent", "expired", "today_only", "spark_recent",
    }


def test_prune_cooldown_caps_the_number_of_labels():
    entries = {f"label{index:03d}": {"last_sent_at": NOW - index, "mentioned_day": ""}
               for index in range(ws_cache.MAX_COOLDOWN_ENTRIES + 6)}
    pruned = ws_cache.prune_cooldown(entries, now=NOW)
    assert len(pruned) == ws_cache.MAX_COOLDOWN_ENTRIES
    assert set(pruned) == {f"label{index:03d}" for index in range(ws_cache.MAX_COOLDOWN_ENTRIES)}


def test_prune_cooldown_cap_sorts_by_the_latest_channel_timestamp():
    entries = {f"label{index:03d}": {"last_sent_at": NOW - 1000 - index,
                                     "last_spark_at": 0, "mentioned_day": ""}
               for index in range(ws_cache.MAX_COOLDOWN_ENTRIES)}
    entries["fresh_spark"] = {"last_sent_at": NOW - 5000,
                               "last_spark_at": NOW, "mentioned_day": ""}
    pruned = ws_cache.prune_cooldown(entries, now=NOW)
    assert len(pruned) == ws_cache.MAX_COOLDOWN_ENTRIES
    assert "fresh_spark" in pruned
    assert f"label{ws_cache.MAX_COOLDOWN_ENTRIES - 1:03d}" not in pruned


def test_day_key_is_a_local_calendar_day():
    key = ws_cache.day_key(NOW)
    assert key == time.strftime("%Y-%m-%d", time.localtime(NOW))
    assert len(key) == 10 and key[4] == "-" and key[7] == "-"


# --------------------------------------------------------------------------- 源码纪律（AST 守卫）


FORBIDDEN_CALLABLES = {"poll_outbound", "gate_signal", "collect_outbound", "handle_turn"}
FORBIDDEN_WORDS = ("threading", "subprocess", "multiprocessing")


def _imported_roots(node):
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names]
    return [node.module or ""]


def test_mod_source_has_no_kernel_or_sibling_mod_imports_and_no_proactive_delivery():
    sources = sorted(PACKAGE.glob("*.py"))
    assert {path.name for path in sources} >= {"__init__.py", "params.py", "net.py", "cache.py"}
    for source_path in sources:
        source = source_path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(source_path))
        lowered = source.lower()
        for word in FORBIDDEN_WORDS:
            assert word not in lowered, source_path
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                if isinstance(node, ast.ImportFrom) and node.level:
                    continue
                for name in _imported_roots(node):
                    assert name.split(".")[0] != "app", source_path
                    if name.startswith("mods."):
                        assert name == "mods.weather_sense" or name.startswith("mods.weather_sense."), \
                            source_path
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                assert node.name not in FORBIDDEN_CALLABLES, source_path
            elif isinstance(node, ast.Attribute):
                assert node.attr not in FORBIDDEN_CALLABLES, source_path


# =========================================================================== Stage 2
# 气象解析归一（forecast.py）+ 四类异动纯规则层（rules.py）。
# 全部为纯函数用例：零真实网络、零真实 LLM、零真实 embedding、零文件 IO。


from mods.weather_sense import forecast as ws_forecast  # noqa: E402
from mods.weather_sense import rules as ws_rules  # noqa: E402


# --------------------------------------------------------------------------- 解析夹具


DAILY_NUMERIC_KEYS = (
    "temperature_2m_max",
    "temperature_2m_min",
    "apparent_temperature_max",
    "apparent_temperature_min",
    "precipitation_sum",
    "wind_speed_10m_max",
    "relative_humidity_2m_max",
)

DAILY_ALL_KEYS = DAILY_NUMERIC_KEYS + ("weather_code",)


def _row(date, *, tmax, tmin, amax, amin, precip, wind, humidity, code):
    return {
        "date": date,
        "temperature_2m_max": tmax,
        "temperature_2m_min": tmin,
        "apparent_temperature_max": amax,
        "apparent_temperature_min": amin,
        "precipitation_sum": precip,
        "wind_speed_10m_max": wind,
        "relative_humidity_2m_max": humidity,
        "weather_code": code,
    }


def _payload(rows):
    daily = {"time": [row["date"] for row in rows]}
    for key in DAILY_ALL_KEYS:
        daily[key] = [row[key] for row in rows]
    return {"daily": daily}


_ROW_YESTERDAY = _row("2026-12-16", tmax=18.0, tmin=9.0, amax=18.5, amin=9.5,
                      precip=0.0, wind=12.0, humidity=55.0, code=0)
_ROW_TODAY = _row("2026-12-17", tmax=20.0, tmin=11.0, amax=21.0, amin=11.5,
                  precip=0.0, wind=15.0, humidity=60.0, code=1)
_ROW_TOMORROW = _row("2026-12-18", tmax=22.0, tmin=13.0, amax=23.0, amin=13.5,
                     precip=2.5, wind=18.0, humidity=70.0, code=61)


def _three_day_payload():
    return _payload([_ROW_YESTERDAY, _ROW_TODAY, _ROW_TOMORROW])


# --------------------------------------------------------------------------- 解析归一


def test_parse_forecast_normalizes_today_tomorrow_and_yesterday():
    forecast = ws_forecast.parse_forecast(_three_day_payload(), past_days=1)
    assert forecast is not None
    assert isinstance(forecast, ws_forecast.Forecast)
    assert forecast.today.date == "2026-12-17"
    assert forecast.tomorrow.date == "2026-12-18"
    assert forecast.yesterday is not None and forecast.yesterday.date == "2026-12-16"
    assert forecast.today.temp_max == pytest.approx(20.0)
    assert forecast.today.temp_min == pytest.approx(11.0)
    assert forecast.today.apparent_max == pytest.approx(21.0)
    assert forecast.today.apparent_min == pytest.approx(11.5)
    assert forecast.today.precipitation_mm == pytest.approx(0.0)
    assert forecast.today.wind_max_kmh == pytest.approx(15.0)
    assert forecast.today.humidity_max == pytest.approx(60.0)
    assert forecast.today.weather_code == 1
    assert forecast.today.is_grey is False
    assert forecast.tomorrow.weather_code == 61
    assert forecast.tomorrow.is_grey is True
    assert forecast.delta_max == pytest.approx(2.0)
    assert forecast.delta_min == pytest.approx(2.0)
    assert forecast.overcast_streak_days == 0
    assert type(forecast.today.temp_max) is float


def test_parse_forecast_without_past_days_has_no_yesterday_and_no_deltas():
    forecast = ws_forecast.parse_forecast(_three_day_payload(), past_days=0)
    assert forecast is not None
    assert forecast.today.date == "2026-12-16"
    assert forecast.tomorrow.date == "2026-12-17"
    assert forecast.yesterday is None
    assert forecast.delta_max is None
    assert forecast.delta_min is None
    assert forecast.overcast_streak_days == 0


def test_parse_forecast_counts_the_overcast_streak_backwards_only():
    rows = [
        _row("2026-12-14", tmax=20.0, tmin=12.0, amax=21.0, amin=12.5,
             precip=0.0, wind=10.0, humidity=50.0, code=0),
        _row("2026-12-15", tmax=18.0, tmin=11.0, amax=19.0, amin=11.5,
             precip=5.0, wind=12.0, humidity=80.0, code=2),
        _row("2026-12-16", tmax=17.0, tmin=10.0, amax=18.0, amin=10.5,
             precip=0.0, wind=12.0, humidity=85.0, code=3),
        _row("2026-12-17", tmax=16.0, tmin=9.0, amax=17.0, amin=9.5,
             precip=0.0, wind=14.0, humidity=60.0, code=1),
        _row("2026-12-18", tmax=18.0, tmin=10.0, amax=19.0, amin=10.5,
             precip=0.0, wind=11.0, humidity=55.0, code=0),
    ]
    forecast = ws_forecast.parse_forecast(_payload(rows), past_days=3)
    assert forecast is not None
    assert forecast.today.date == "2026-12-17"
    assert forecast.tomorrow.date == "2026-12-18"
    assert forecast.yesterday.date == "2026-12-16"
    assert forecast.overcast_streak_days == 2
    assert forecast.delta_max == pytest.approx(-1.0)
    assert forecast.delta_min == pytest.approx(-1.0)


def test_overcast_code_set_and_constants():
    for code in (0, 1, 2):
        assert code not in ws_forecast.OVERCAST_CODES
    for code in (3, 45, 48, 61, 65, 71, 75, 80, 82, 95, 96, 99):
        assert code in ws_forecast.OVERCAST_CODES
    assert ws_forecast.GREY_PRECIPITATION_MM == 1.0
    assert ws_forecast.MAX_PAST_DAYS == 16
    assert (ws_forecast.WEATHER_CODE_MIN, ws_forecast.WEATHER_CODE_MAX) == (0, 99)


def test_is_grey_boundaries_are_deterministic():
    assert ws_forecast.is_grey(0, 1.0) is True
    assert ws_forecast.is_grey(0, 0.99) is False
    assert ws_forecast.is_grey(0, 0.0) is False
    assert ws_forecast.is_grey(3, 0.0) is True
    assert ws_forecast.is_grey(2, 0.0) is False
    assert ws_forecast.is_grey(1, 0.0) is False
    assert ws_forecast.is_grey(95, 0.0) is True
    assert ws_forecast.is_grey(True, 0.0) is False
    assert ws_forecast.is_grey("3", 0.0) is False
    assert ws_forecast.is_grey(0, "1.0") is False
    assert ws_forecast.is_grey(0, float("nan")) is False
    assert ws_forecast.is_grey(0, float("inf")) is False
    assert ws_forecast.is_grey(0, None) is False
    assert ws_forecast.is_grey(None, 0.0) is False


def test_parse_forecast_grey_boundary_comes_from_precipitation_threshold():
    payload = _payload([
        _row("2026-12-16", tmax=18.0, tmin=9.0, amax=18.5, amin=9.5,
             precip=1.0, wind=12.0, humidity=55.0, code=0),
        _row("2026-12-17", tmax=20.0, tmin=11.0, amax=21.0, amin=11.5,
             precip=0.99, wind=15.0, humidity=60.0, code=0),
        _row("2026-12-18", tmax=22.0, tmin=13.0, amax=23.0, amin=13.5,
             precip=0.0, wind=18.0, humidity=70.0, code=2),
    ])
    forecast = ws_forecast.parse_forecast(payload, past_days=1)
    assert forecast is not None
    assert forecast.yesterday.is_grey is True
    assert forecast.today.is_grey is False
    assert forecast.tomorrow.is_grey is False
    assert forecast.overcast_streak_days == 1


@pytest.mark.parametrize("key", DAILY_ALL_KEYS + ("time",))
def test_parse_forecast_rejects_missing_daily_fields(key):
    payload = _three_day_payload()
    payload["daily"].pop(key)
    assert ws_forecast.parse_forecast(payload, past_days=1) is None


@pytest.mark.parametrize("key", DAILY_ALL_KEYS)
def test_parse_forecast_rejects_arrays_of_the_wrong_length(key):
    payload = _three_day_payload()
    daily = payload["daily"]
    values = list(daily[key])
    daily[key] = values[:2]
    assert ws_forecast.parse_forecast(payload, past_days=1) is None
    daily[key] = values + [values[0]]
    assert ws_forecast.parse_forecast(payload, past_days=1) is None


@pytest.mark.parametrize("key,value", [
    ("temperature_2m_max", "20"),
    ("temperature_2m_max", True),
    ("precipitation_sum", None),
    ("wind_speed_10m_max", [1]),
    ("relative_humidity_2m_max", {"x": 1}),
    ("weather_code", 61.0),
    ("weather_code", True),
    ("weather_code", "61"),
    ("weather_code", 100),
    ("weather_code", -1),
])
def test_parse_forecast_rejects_illegal_types(key, value):
    payload = _three_day_payload()
    payload["daily"][key][1] = value
    assert ws_forecast.parse_forecast(payload, past_days=1) is None


@pytest.mark.parametrize("key", DAILY_NUMERIC_KEYS)
@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_parse_forecast_rejects_non_finite_numbers(key, value):
    payload = _three_day_payload()
    payload["daily"][key][1] = value
    assert ws_forecast.parse_forecast(payload, past_days=1) is None


@pytest.mark.parametrize("bad_date", [
    "2026-13-17",
    "2026-00-17",
    "2026-12-32",
    "2026/12/17",
    "20261217",
    "2026-12-17 ",
    "26-12-17",
    "２０２６-１２-１７",
    "",
    20261217,
    None,
    True,
    ["2026-12-17"],
])
def test_parse_forecast_rejects_invalid_dates(bad_date):
    payload = _three_day_payload()
    payload["daily"]["time"][1] = bad_date
    assert ws_forecast.parse_forecast(payload, past_days=1) is None


@pytest.mark.parametrize("past_days", [-1, 2, 3, 16, 17, 100, True, 1.0, "1", None, [1]])
def test_parse_forecast_rejects_out_of_range_past_days(past_days):
    assert ws_forecast.parse_forecast(_three_day_payload(), past_days=past_days) is None


@pytest.mark.parametrize("payload", [
    None,
    [],
    "daily",
    5,
    3.5,
    True,
    object(),
    {},
    {"daily": None},
    {"daily": []},
    {"daily": "text"},
    {"daily": {"time": []}},
])
def test_parse_forecast_rejects_non_dict_or_empty_payloads(payload):
    assert ws_forecast.parse_forecast(payload, past_days=1) is None


def test_parse_forecast_never_raises_on_hostile_input():
    class _ExplodingMapping(dict):
        def get(self, *args, **kwargs):
            raise RuntimeError("boom")

    class _ExplodingList(list):
        def __len__(self):
            raise RuntimeError("boom")

    assert ws_forecast.parse_forecast(_ExplodingMapping(daily={}), past_days=1) is None
    payload = _three_day_payload()
    payload["daily"]["time"] = _ExplodingList(payload["daily"]["time"])
    assert ws_forecast.parse_forecast(payload, past_days=1) is None


def test_parse_forecast_accepts_alternative_field_names():
    payload = _three_day_payload()
    daily = payload["daily"]
    daily["windspeed_10m_max"] = daily.pop("wind_speed_10m_max")
    daily["weathercode"] = daily.pop("weather_code")
    forecast = ws_forecast.parse_forecast(payload, past_days=1)
    assert forecast is not None
    assert forecast.today.wind_max_kmh == pytest.approx(15.0)
    assert forecast.today.weather_code == 1


# --------------------------------------------------------------------------- 四类异动判定


def _facts(**overrides):
    values = {
        "date": "2026-12-17",
        "temp_max": 20.0,
        "temp_min": 11.0,
        "apparent_max": 21.0,
        "apparent_min": 11.5,
        "precipitation_mm": 0.0,
        "wind_max_kmh": 15.0,
        "humidity_max": 60.0,
        "weather_code": 0,
        "is_grey": False,
    }
    values.update(overrides)
    return ws_forecast.DayFacts(**values)


def _forecast(**overrides):
    values = {
        "today": _facts(),
        "tomorrow": _facts(date="2026-12-18"),
        "yesterday": _facts(date="2026-12-16"),
        "overcast_streak_days": 0,
        "delta_max": 0.0,
        "delta_min": 0.0,
    }
    values.update(overrides)
    return ws_forecast.Forecast(**values)


def _stub(**attributes):
    return type("Stub", (), attributes)()


def test_detect_is_silent_for_ordinary_weather():
    assert ws_rules.detect(_forecast(), ws_params.DEFAULTS) == ()


def test_cliff_drop_is_detected_at_the_threshold():
    found = ws_rules.detect(_forecast(delta_max=-8.0, delta_min=-2.0), ws_params.DEFAULTS)
    assert [anomaly.kind for anomaly in found] == ["cliff_drop"]
    anomaly = found[0]
    assert anomaly.cooldown_label == "weather:cliff_drop"
    assert "用户所在地" in anomaly.fact
    assert len(anomaly.fact) <= ws_rules.FACT_MAX_CHARS


def test_cliff_drop_just_below_the_threshold_is_silent():
    assert ws_rules.detect(_forecast(delta_max=-7.9, delta_min=-2.0), ws_params.DEFAULTS) == ()


def test_cliff_rise_is_detected_at_the_threshold():
    found = ws_rules.detect(_forecast(delta_max=2.0, delta_min=8.0), ws_params.DEFAULTS)
    assert [anomaly.kind for anomaly in found] == ["cliff_rise"]
    assert ws_rules.detect(_forecast(delta_max=2.0, delta_min=7.9), ws_params.DEFAULTS) == ()


def test_cliff_drop_and_rise_can_coexist():
    found = ws_rules.detect(_forecast(delta_max=-8.0, delta_min=8.0), ws_params.DEFAULTS)
    assert [anomaly.kind for anomaly in found] == ["cliff_drop", "cliff_rise"]


def test_feels_like_gap_is_detected_in_both_directions():
    hot = _forecast(today=_facts(apparent_max=25.0))
    assert [anomaly.kind for anomaly in ws_rules.detect(hot, ws_params.DEFAULTS)] == ["feels_gap"]
    cold = _forecast(today=_facts(apparent_min=6.0))
    assert [anomaly.kind for anomaly in ws_rules.detect(cold, ws_params.DEFAULTS)] == ["feels_gap"]
    assert ws_rules.detect(_forecast(today=_facts(apparent_max=24.9)), ws_params.DEFAULTS) == ()


def test_severe_weather_is_detected_by_code_rain_and_wind():
    by_code = _forecast(today=_facts(weather_code=95, is_grey=True))
    by_rain = _forecast(today=_facts(precipitation_mm=25.0, is_grey=True))
    by_wind = _forecast(today=_facts(wind_max_kmh=38.0))
    for forecast in (by_code, by_rain, by_wind):
        assert [anomaly.kind for anomaly in ws_rules.detect(forecast, ws_params.DEFAULTS)] == ["severe"]


def test_severe_thresholds_are_exclusive_below_the_limit():
    forecast = _forecast(today=_facts(weather_code=61, precipitation_mm=24.9,
                                      wind_max_kmh=37.9, is_grey=True))
    assert ws_rules.detect(forecast, ws_params.DEFAULTS) == ()


def test_clearing_after_a_long_grey_streak_is_detected():
    found = ws_rules.detect(_forecast(overcast_streak_days=3), ws_params.DEFAULTS)
    assert [anomaly.kind for anomaly in found] == ["clearing"]


def test_clearing_needs_enough_grey_days_and_a_clear_today():
    assert ws_rules.detect(_forecast(overcast_streak_days=2), ws_params.DEFAULTS) == ()
    grey_today = _forecast(overcast_streak_days=3, today=_facts(is_grey=True))
    assert ws_rules.detect(grey_today, ws_params.DEFAULTS) == ()


def test_thresholds_come_from_params():
    cliff = _forecast(delta_max=-6.0, delta_min=-6.0)
    assert ws_rules.detect(cliff, ws_params.DEFAULTS) == ()
    assert [anomaly.kind for anomaly in
            ws_rules.detect(cliff, replace(ws_params.DEFAULTS, cliff_delta_celsius=5))] == ["cliff_drop"]

    gap = _forecast(today=_facts(apparent_max=23.0))
    assert ws_rules.detect(gap, ws_params.DEFAULTS) == ()
    assert [anomaly.kind for anomaly in
            ws_rules.detect(gap, replace(ws_params.DEFAULTS, feels_like_gap_celsius=3))] == ["feels_gap"]

    rain = _forecast(today=_facts(precipitation_mm=10.0, is_grey=True))
    assert ws_rules.detect(rain, ws_params.DEFAULTS) == ()
    assert [anomaly.kind for anomaly in
            ws_rules.detect(rain, replace(ws_params.DEFAULTS, severe_precipitation_mm=10))] == ["severe"]

    wind = _forecast(today=_facts(wind_max_kmh=20.0))
    assert ws_rules.detect(wind, ws_params.DEFAULTS) == ()
    assert [anomaly.kind for anomaly in
            ws_rules.detect(wind, replace(ws_params.DEFAULTS, strong_wind_kmh=20))] == ["severe"]

    codes = _forecast(today=_facts(weather_code=3, is_grey=True))
    assert ws_rules.detect(codes, ws_params.DEFAULTS) == ()
    assert [anomaly.kind for anomaly in
            ws_rules.detect(codes, replace(ws_params.DEFAULTS, severe_weather_codes=(3,)))] == ["severe"]

    streak = _forecast(overcast_streak_days=1)
    assert ws_rules.detect(streak, ws_params.DEFAULTS) == ()
    assert [anomaly.kind for anomaly in
            ws_rules.detect(streak, replace(ws_params.DEFAULTS, overcast_streak_days=1))] == ["clearing"]


def test_detect_degrades_to_silence_for_missing_or_broken_input():
    assert ws_rules.detect(None, ws_params.DEFAULTS) == ()
    assert ws_rules.detect(object(), ws_params.DEFAULTS) == ()
    assert ws_rules.detect("forecast", ws_params.DEFAULTS) == ()
    assert ws_rules.detect(_forecast(), None) == ()
    assert ws_rules.detect(_forecast(), object()) == ()
    assert ws_rules.detect(_stub(today=None, tomorrow=None, overcast_streak_days=0,
                                 delta_max=0.0, delta_min=0.0), ws_params.DEFAULTS) == ()
    assert ws_rules.detect(_stub(today=_facts(), tomorrow=None, overcast_streak_days=0,
                                 delta_max=0.0, delta_min=0.0), ws_params.DEFAULTS) == ()
    assert ws_rules.detect(_stub(today=_facts(), tomorrow=_facts(date="2026-12-18"),
                                 overcast_streak_days=0, delta_max="cold", delta_min=0.0),
                           ws_params.DEFAULTS) == ()
    assert ws_rules.detect(_stub(today=_facts(), tomorrow=_facts(date="2026-12-18"),
                                 overcast_streak_days=-1, delta_max=0.0, delta_min=0.0),
                           ws_params.DEFAULTS) == ()
    assert ws_rules.detect(_stub(today=_facts(), tomorrow=_facts(date="2026-12-18"),
                                 overcast_streak_days=0), ws_params.DEFAULTS) == ()


def test_anomaly_kinds_are_stable_identifiers():
    assert ws_rules.KINDS == ("cliff_drop", "cliff_rise", "feels_gap", "severe", "clearing")
    for kind in ws_rules.KINDS:
        anomaly = ws_rules.Anomaly(kind=kind, cooldown_label=ws_rules.cooldown_label_for(kind),
                                   fact="客观事实")
        assert anomaly.kind == kind
        assert anomaly.cooldown_label == f"weather:{kind}"


# --------------------------------------------------------------------------- 文本与载荷


BANNED_FICTION_PHRASES = (
    "我",
    "你",
    "我这边",
    "我推开窗",
    "窗外",
    "刚忙完",
    "做噩梦",
    "今天好累",
    "刚洗漱",
    "好冷",
    "好热",
    "我觉得",
    "抱抱",
)


def _cliff_anomaly():
    return ws_rules.detect(_forecast(delta_max=-8.0, delta_min=-2.0), ws_params.DEFAULTS)[0]


def test_anomaly_block_carries_objective_facts_and_the_guard_only():
    anomaly = _cliff_anomaly()
    block = ws_rules.anomaly_block(anomaly)
    assert block
    assert anomaly.fact in block
    assert "用户所在地" in block
    assert "护栏" in block
    for phrase in BANNED_FICTION_PHRASES:
        assert phrase not in block, phrase
    assert len(block) <= 400


def test_anomaly_block_stays_silent_without_a_valid_anomaly():
    assert ws_rules.anomaly_block(None) == ""
    assert ws_rules.anomaly_block("cliff_drop") == ""
    assert ws_rules.anomaly_block(_stub(kind="cliff_drop", fact="客观事实")) == ""
    assert ws_rules.anomaly_block(
        ws_rules.Anomaly(kind="cliff_drop", cooldown_label="weather:cliff_drop", fact="   ")) == ""


def test_on_demand_block_summarises_today_and_tomorrow_only():
    forecast = _forecast()
    block = ws_rules.on_demand_block(forecast)
    assert ws_rules.ON_DEMAND_GUARD in block
    assert "无关则直接忽略" in block
    assert "不沉淀进长期历史" in block
    assert "今日" in block and "明日" in block
    assert forecast.today.date in block
    assert forecast.tomorrow.date in block
    assert forecast.yesterday.date not in block
    for phrase in BANNED_FICTION_PHRASES:
        assert phrase not in block, phrase
    assert len(block) <= 1000


def test_on_demand_block_stays_silent_without_valid_weather():
    assert ws_rules.on_demand_block(None) == ""
    assert ws_rules.on_demand_block(object()) == ""
    assert ws_rules.on_demand_block("forecast") == ""
    assert ws_rules.on_demand_block(_stub(today=None, tomorrow=None, overcast_streak_days=0,
                                          delta_max=None, delta_min=None)) == ""


def test_summary_text_reports_objective_state():
    forecast = _forecast()
    text = ws_rules.summary_text(forecast, ())
    assert "今日" in text and "明日" in text
    assert "当前异动：无" in text
    assert ws_rules.summary_text(None, ()) == "气象状态：暂无有效客观气象数据"
    assert ws_rules.summary_text(object(), None) == "气象状态：暂无有效客观气象数据"
    anomaly = _cliff_anomaly()
    assert anomaly.fact in ws_rules.summary_text(forecast, (anomaly,))


def test_spark_payload_is_a_pure_json_signal_with_a_bounded_cooldown_label():
    anomaly = _cliff_anomaly()
    payload = ws_rules.spark_payload(anomaly, now=NOW)
    assert isinstance(payload, dict)
    assert json.loads(json.dumps(payload)) == payload
    for key in ("signal", "source", "kind", "fact", "cooldown_label",
                "ttl_seconds", "generated_at", "expires_at", "timeliness"):
        assert key in payload
    assert payload["signal"] == ws_rules.SIGNAL_NAME == "spark_signal"
    assert payload["source"] == ws_rules.SOURCE_NAME == MOD_NAME
    assert payload["kind"] == "cliff_drop"
    assert payload["fact"] == anomaly.fact
    assert payload["cooldown_label"] == anomaly.cooldown_label
    assert 0 < len(payload["cooldown_label"]) <= ws_rules.LABEL_MAX_CHARS == 40
    assert payload["cooldown_label"].isprintable()
    assert payload["ttl_seconds"] == ws_rules.DEFAULT_SPARK_TTL_SECONDS
    assert payload["generated_at"] == NOW
    assert payload["expires_at"] == NOW + ws_rules.DEFAULT_SPARK_TTL_SECONDS
    assert "有效" in payload["timeliness"]
    for value in payload.values():
        assert value is None or isinstance(value, (str, int, float, bool, list, dict))

    without_clock = ws_rules.spark_payload(anomaly)
    assert without_clock["generated_at"] is None
    assert without_clock["expires_at"] is None


def test_spark_payload_stays_empty_without_a_valid_anomaly():
    assert ws_rules.spark_payload(None) == {}
    assert ws_rules.spark_payload("cliff_drop") == {}
    assert ws_rules.spark_payload(ws_rules.Anomaly(kind="x", cooldown_label="y", fact="")) == {}


def test_cooldown_labels_are_stable_printable_and_bounded():
    assert ws_rules.COOLDOWN_LABEL_PREFIX == "weather:"
    for kind in ws_rules.KINDS:
        label = ws_rules.cooldown_label_for(kind)
        assert label == f"weather:{kind}"
        assert 0 < len(label) <= ws_rules.LABEL_MAX_CHARS
        assert label.isprintable()
    dirty = ws_rules.cooldown_label_for("x" * 100 + "\n\x00bad")
    assert len(dirty) == ws_rules.LABEL_MAX_CHARS
    assert dirty.isprintable()
    assert "\n" not in dirty and "\x00" not in dirty


def test_facts_are_clipped_to_the_documented_limit():
    anomaly = ws_rules.Anomaly(kind="cliff_drop", cooldown_label="weather:cliff_drop",
                               fact="气" * 500)
    assert len(anomaly.fact) == ws_rules.FACT_MAX_CHARS
    assert len(ws_rules.anomaly_block(anomaly)) <= 400


def test_weather_type_only_reports_objective_types():
    assert ws_rules.weather_type(0) == "晴"
    assert ws_rules.weather_type(95) == "雷暴"
    assert ws_rules.weather_type(7).startswith("天气代码")
    assert ws_rules.weather_type("3") == ""
    assert ws_rules.weather_type(True) == ""
    assert ws_rules.weather_type(None) == ""


# --------------------------------------------------------------------------- Stage 2 源码纪律


def test_stage2_modules_are_pure_and_free_of_proactive_delivery_paths():
    forbidden_roots = {"app", "logging", "socket", "urllib", "http", "requests",
                       "yaml", "os", "pathlib", "time", "random"}
    forbidden_calls = {"open", "print", "eval", "exec", "__import__"}
    for name in ("forecast.py", "rules.py"):
        path = PACKAGE / name
        assert path.is_file(), name
        source = path.read_text(encoding="utf-8")
        lowered = source.lower()
        for word in FORBIDDEN_WORDS:
            assert word not in lowered, name
        for forbidden in FORBIDDEN_CALLABLES:
            assert forbidden not in lowered, name
        tree = ast.parse(source, filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                if isinstance(node, ast.ImportFrom) and node.level:
                    continue
                for imported in _imported_roots(node):
                    root = imported.split(".")[0]
                    assert root != "app", name
                    assert root not in forbidden_roots, name
                    if imported.startswith("mods."):
                        assert imported == "mods.weather_sense" \
                            or imported.startswith("mods.weather_sense."), name
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                assert node.name not in FORBIDDEN_CALLABLES, name
            elif isinstance(node, ast.Attribute):
                assert node.attr not in FORBIDDEN_CALLABLES, name
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                assert node.func.id not in forbidden_calls, name


# =========================================================================== Stage 3
# 宿主挂钩与按需 / 引信闭环（__init__.py + runtime.py + vocab.py + 声明模板）。
# 全部用例：tmp_path 隔离、假 opener、零真实网络 / 零真实 LLM / 零真实 embedding。


import mods.weather_sense as ws  # noqa: E402
from mods.weather_sense import runtime as ws_runtime  # noqa: E402
from mods.weather_sense import vocab as ws_vocab  # noqa: E402


REPO_ROOT = PACKAGE.parents[1]
DECLARATION = REPO_ROOT / "config" / "mods" / "weather_sense.example.yaml"


# --------------------------------------------------------------------------- Stage 3 夹具与假实现


class Clock:
    """可注入时钟：零系统时间依赖。"""

    def __init__(self, now=NOW):
        self.now = float(now)

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += float(seconds)
        return self.now


class Turn:
    """最小回合对象：只提供 ``msg_ids`` 与 ``now``（供按需命中指纹使用）。"""

    def __init__(self, *, msg_ids=(1,), now=NOW):
        self.msg_ids = tuple(msg_ids)
        self.now = now


class FakeView:
    """只读数据口假实现：``active_window()`` 返回双边对话窗口。"""

    def __init__(self, messages=(), error=None):
        self.messages = messages
        self.error = error
        self.calls = 0

    def active_window(self):
        self.calls += 1
        if self.error is not None:
            raise self.error
        return self.messages


class FakePeer:
    """mod 间协作口假实现：记录 ``publish(event, payload)``。"""

    def __init__(self, error=None):
        self.error = error
        self.events = []

    def publish(self, event, payload):
        if self.error is not None:
            raise self.error
        self.events.append((event, payload))


class FakeRuleHandle:
    """CC-11 规则总线假实现。"""

    def __init__(self, accepted=True, error=None):
        self.accepted = accepted
        self.error = error
        self.calls = []

    def register(self, rule_id, **kwargs):
        if self.error is not None:
            raise self.error
        self.calls.append((rule_id, kwargs))
        return self.accepted


class FakeCommandRegistrar:
    """CC-03 管理员命令注册假实现。"""

    def __init__(self, accepted=True, error=None):
        self.accepted = accepted
        self.error = error
        self.calls = []

    def __call__(self, name, handler, **kwargs):
        if self.error is not None:
            raise self.error
        self.calls.append((name, handler, kwargs))
        return self.accepted


@pytest.fixture
def mod(monkeypatch, tmp_path):
    """把模块级运行态复位为「未激活」，并把仓库根指向 ``tmp_path``（零真实写入）。"""
    monkeypatch.setattr(ws, "_view", None)
    monkeypatch.setattr(ws, "_peer", None)
    monkeypatch.setattr(ws, "_runtime", None)
    monkeypatch.setattr(ws, "_hit_key", None)
    monkeypatch.setattr(ws, "_refresh_interval",
                        float(ws_params.DEFAULTS.refresh_interval_seconds))
    monkeypatch.setattr(ws, "find_repo_root", lambda source: tmp_path)
    return ws


@pytest.fixture
def mod_logs(caplog):
    caplog.set_level(logging.WARNING)
    return caplog


def _quiet_row(date, **overrides):
    values = dict(tmax=20.0, tmin=11.0, amax=21.0, amin=11.5,
                  precip=0.0, wind=12.0, humidity=55.0, code=0)
    values.update(overrides)
    return _row(date, **values)


def _rows(kind):
    """构造能稳定触发指定异动的五天客观气象（过去 3 日 / 今日 / 明日，匹配默认 past_days=3）。"""
    head = [_quiet_row("2026-12-14"), _quiet_row("2026-12-15")]
    if kind == "ordinary":
        return head + [_quiet_row("2026-12-16"), _quiet_row("2026-12-17"), _quiet_row("2026-12-18")]
    if kind == "cliff_drop":
        return head + [
            _quiet_row("2026-12-16", tmax=30.0, tmin=18.0, amax=30.5, amin=18.5),
            _quiet_row("2026-12-17", tmax=18.0, tmin=9.0, amax=18.5, amin=9.5),
            _quiet_row("2026-12-18"),
        ]
    if kind == "cliff_rise":
        return head + [
            _quiet_row("2026-12-16", tmax=8.0, tmin=0.0, amax=8.5, amin=0.5),
            _quiet_row("2026-12-17", tmax=20.0, tmin=11.0, amax=21.0, amin=11.5),
            _quiet_row("2026-12-18"),
        ]
    if kind == "feels_gap":
        return head + [
            _quiet_row("2026-12-16"),
            _quiet_row("2026-12-17", amax=28.0, amin=16.0),
            _quiet_row("2026-12-18"),
        ]
    if kind == "severe":
        return head + [
            _quiet_row("2026-12-16"),
            _quiet_row("2026-12-17", code=95, precip=40.0, wind=45.0),
            _quiet_row("2026-12-18"),
        ]
    if kind == "cliff_drop_and_severe":
        return head + [
            _quiet_row("2026-12-16", tmax=30.0, tmin=18.0, amax=30.5, amin=18.5),
            _quiet_row("2026-12-17", tmax=18.0, tmin=9.0, amax=18.5, amin=9.5,
                       code=95, precip=40.0, wind=45.0),
            _quiet_row("2026-12-18"),
        ]
    raise AssertionError(f"unknown scenario: {kind}")


def _clearing_rows():
    """连续 3 天阴雨后今日转晴（需 ``past_days = 3``）。"""
    grey = dict(code=3, precip=5.0, humidity=85.0)
    return [
        _quiet_row("2026-12-14", tmax=17.0, tmin=10.0, amax=18.0, amin=10.5, **grey),
        _quiet_row("2026-12-15", tmax=17.0, tmin=10.0, amax=18.0, amin=10.5, **grey),
        _quiet_row("2026-12-16", tmax=17.0, tmin=10.0, amax=18.0, amin=10.5, **grey),
        _quiet_row("2026-12-17", tmax=18.0, tmin=10.0, amax=19.0, amin=10.5),
        _quiet_row("2026-12-18", tmax=19.0, tmin=11.0, amax=20.0, amin=11.5),
    ]


class PayloadOpener:
    """每次调用都返回一份**全新**假响应（同一响应体不会被二次读空）。"""

    def __init__(self, rows):
        self.rows = rows
        self.calls = []

    def __call__(self, request, timeout):
        self.calls.append((request, timeout))
        return FakeResponse(json.dumps(_payload(self.rows)).encode("utf-8"))


def _opener_for(rows):
    return PayloadOpener(rows)


_TEST_PARAMS = replace(ws_params.DEFAULTS, latitude=39.90, longitude=116.40)


def _install(monkeypatch, tmp_path, *, opener=None, clock=None, params=None, data_dir=None):
    """直接装一个可注入的运行态引擎（等价于 on_process_start 成功后的状态）。"""
    runtime = ws_runtime.Runtime(
        data_dir if data_dir is not None else _data_dir(tmp_path),
        params if params is not None else _TEST_PARAMS,
        clock=clock if clock is not None else Clock(),
        opener=opener,
    )
    monkeypatch.setattr(ws, "_runtime", runtime)
    return runtime


def _tick(tmp_path):
    jobs = ws.scheduled_jobs()
    assert len(jobs) == 1
    interval, callback = jobs[0]
    assert interval > 0
    callback()
    return jobs


# --------------------------------------------------------------------------- ① 声明模板


def test_declaration_template_is_disabled_by_default_and_declares_the_cache_exclusion():
    assert DECLARATION.is_file()
    declared = yaml.safe_load(DECLARATION.read_text(encoding="utf-8"))
    assert isinstance(declared, dict)
    assert declared["enabled"] is False
    assert declared["module"] == "mods.weather_sense"
    assert declared["snapshot_exclude"] == ["modsdata/weather_sense/cache"]
    text = DECLARATION.read_text(encoding="utf-8")
    for banned in ("api_key", "apikey", "token", "secret", "password"):
        assert banned not in text.lower()


# --------------------------------------------------------------------------- ② 未激活态


def test_inactive_module_returns_safe_defaults_with_zero_logs_and_zero_io(mod, mod_logs, tmp_path):
    turn = Turn()
    assert ws.scheduled_jobs() == ()
    assert ws.dynamic_blocks(turn) == ()
    assert ws.exposed_state() == {}
    ws.on_rule_hits(turn, [{"rule_id": ws_vocab.RULE_ID}])
    assert ws.dynamic_blocks(turn) == ()
    assert ws.bind_view(FakeView()) is None
    assert ws.bind_peer(FakePeer()) is None
    assert ws.on_process_stop() is None
    assert _warnings(mod_logs) == []
    assert list(tmp_path.iterdir()) == []


def test_inactive_command_handler_reports_inactive_without_logging(mod, mod_logs):
    registrar = FakeCommandRegistrar()
    ws.bind_commands(registrar)
    assert len(registrar.calls) == 1
    name, handler, kwargs = registrar.calls[0]
    assert name == ws.COMMAND_NAME == "/weather"
    assert kwargs.get("usage") == ws.USAGE
    assert handler("status") == "weather_sense 未激活"
    assert handler("refresh") == "weather_sense 未激活"
    assert _warnings(mod_logs) == []


def test_process_start_without_repository_root_keeps_the_module_inactive(mod, mod_logs,
                                                                       monkeypatch, tmp_path):
    monkeypatch.setattr(ws, "find_repo_root", lambda source: None)
    assert ws.on_process_start() is None
    assert ws.scheduled_jobs() == ()
    assert ws.dynamic_blocks(Turn()) == ()
    records = _warnings(mod_logs)
    assert len(records) == 1
    assert "inactive" in records[0].getMessage()
    assert list(tmp_path.iterdir()) == []


def test_process_start_loads_params_and_process_stop_releases_the_runtime(mod, mod_logs, tmp_path):
    assert ws.on_process_start() is None
    assert (_data_dir(tmp_path) / ws_params.PARAMS_FILE_NAME).is_file()
    jobs = ws.scheduled_jobs()
    assert len(jobs) == 1
    assert jobs[0][0] == float(ws_params.DEFAULTS.refresh_interval_seconds)
    assert _warnings(mod_logs) == []
    assert ws.on_process_stop() is None
    assert ws.scheduled_jobs() == ()
    assert ws.exposed_state() == {}


# --------------------------------------------------------------------------- ③ 后台静默刷新


def test_scheduled_tick_refreshes_and_persists_the_cache(mod, mod_logs, tmp_path, monkeypatch):
    opener = _opener_for(_rows("ordinary"))
    clock = Clock()
    _install(monkeypatch, tmp_path, opener=opener, clock=clock)
    _tick(tmp_path)

    assert len(opener.calls) == 1
    request, timeout = opener.calls[0]
    assert ws_net.is_allowed_url(request.full_url)
    assert request.get_method() == "GET"
    assert timeout == float(ws_params.DEFAULTS.request_timeout_seconds)
    path = ws_cache.forecast_path(_data_dir(tmp_path))
    assert path.is_file()
    payload, fresh = ws_cache.load_forecast(_data_dir(tmp_path), now=clock.now)
    assert fresh is True
    assert isinstance(payload, dict) and "daily" in payload
    assert _warnings(mod_logs) == []


def test_scheduled_tick_never_touches_the_network_from_the_dialogue_hooks(mod, mod_logs,
                                                                         tmp_path, monkeypatch):
    opener = _opener_for(_rows("ordinary"))
    clock = Clock()
    # 零网络预置本地缓存（只写 modsdata/weather_sense/cache/forecast.json，信封 fetched_at 与运行态
    # 时钟一致 → TTL 内新鲜）：让按需块有客观气象可读，同时对话钩子仍然一次网络都不碰。
    assert ws_cache.save_forecast(_data_dir(tmp_path), _payload(_rows("ordinary")),
                                  now=clock.now) is True
    _install(monkeypatch, tmp_path, opener=opener, clock=clock)
    assert ws.dynamic_blocks(Turn()) == ()
    ws.on_rule_hits(Turn(), [{"rule_id": ws_vocab.RULE_ID}])
    blocks = ws.dynamic_blocks(Turn())
    assert blocks and all(ws_rules.ON_DEMAND_GUARD in block for block in blocks)
    assert ws.exposed_state() != {}
    assert opener.calls == []
    assert _warnings(mod_logs) == []


def test_network_failure_logs_once_and_keeps_the_previous_cache(mod, mod_logs, tmp_path,
                                                                monkeypatch):
    clock = Clock()
    opener = _opener_for(_rows("ordinary"))
    _install(monkeypatch, tmp_path, opener=opener, clock=clock)
    _tick(tmp_path)
    mod_logs.clear()

    broken = FakeOpener(error=TimeoutError("slow"))
    ws._runtime._opener = broken
    _tick(tmp_path)

    records = _warnings(mod_logs)
    assert len(records) == 1
    assert records[0].levelno == logging.WARNING
    assert records[0].name == ws_net.__name__
    assert "category=timeout" in records[0].getMessage()
    assert "slow" not in records[0].getMessage()
    state = ws.exposed_state()
    assert state["has_data"] is True
    assert ws_cache.forecast_path(_data_dir(tmp_path)).is_file()


def test_network_failure_without_any_cache_degrades_to_no_data(mod, mod_logs, tmp_path,
                                                               monkeypatch):
    opener = FakeOpener(error=urllib.error.URLError("dns boom"))
    _install(monkeypatch, tmp_path, opener=opener, clock=Clock())
    _tick(tmp_path)
    records = _warnings(mod_logs)
    assert len(records) == 1
    assert "category=network" in records[0].getMessage()
    assert "boom" not in records[0].getMessage()
    assert ws.dynamic_blocks(Turn()) == ()
    state = ws.exposed_state()
    assert state["has_data"] is False
    assert state["anomaly_kinds"] == []


def test_corrupted_cache_logs_once_and_degrades_to_silence(mod, mod_logs, tmp_path, monkeypatch):
    data_dir = _data_dir(tmp_path)
    path = ws_cache.forecast_path(data_dir)
    path.parent.mkdir(parents=True)
    original = b'{"fetched_at": 1, "data": {'
    path.write_bytes(original)

    opener = FakeOpener(error=TimeoutError("slow"))
    _install(monkeypatch, tmp_path, opener=opener, clock=Clock())
    assert ws.dynamic_blocks(Turn()) == ()

    records = _warnings(mod_logs)
    assert len(records) == 1
    assert records[0].name == ws_cache.__name__
    assert "fetched_at" not in records[0].getMessage()
    assert opener.calls == []
    assert path.read_bytes() == original


def test_unparsable_payload_logs_once_and_keeps_the_module_alive(mod, mod_logs, tmp_path,
                                                                 monkeypatch):
    opener = FakeOpener(FakeResponse(b'{"daily": {"time": []}}'))
    _install(monkeypatch, tmp_path, opener=opener, clock=Clock())
    _tick(tmp_path)
    records = _warnings(mod_logs)
    assert len(records) == 1
    assert "unparsable_payload" in records[0].getMessage()
    assert ws.dynamic_blocks(Turn()) == ()


# --------------------------------------------------------------------------- ④ 普通天气零注入


def test_ordinary_weather_never_injects_anything(mod, mod_logs, tmp_path, monkeypatch):
    _install(monkeypatch, tmp_path, opener=_opener_for(_rows("ordinary")), clock=Clock())
    _tick(tmp_path)
    assert ws.dynamic_blocks(Turn()) == ()
    assert ws.dynamic_blocks(Turn()) == ()
    state = ws.exposed_state()
    assert state["has_data"] is True
    assert state["anomaly_kinds"] == []
    assert _warnings(mod_logs) == []


# --------------------------------------------------------------------------- ⑤ 被动注入与防复读


@pytest.mark.parametrize("kind", ["cliff_drop", "cliff_rise", "feels_gap", "severe"])
def test_each_anomaly_kind_injects_an_objective_block_once_per_day(mod, mod_logs, tmp_path,
                                                                  monkeypatch, kind):
    clock = Clock()
    _install(monkeypatch, tmp_path, opener=_opener_for(_rows(kind)), clock=clock)
    _tick(tmp_path)

    turn = Turn(now=int(clock.now))
    blocks = ws.dynamic_blocks(turn)
    assert len(blocks) == 1
    block = blocks[0]
    assert "用户所在地" in block
    assert "护栏" in block
    for phrase in BANNED_FICTION_PHRASES:
        assert phrase not in block, phrase
    assert ws.exposed_state()["anomaly_kinds"]

    # 当天再次调用：整日不再重复注入（防复读）
    assert ws.dynamic_blocks(turn) == ()
    assert ws.dynamic_blocks(turn) == ()
    assert _warnings(mod_logs) == []


def test_clearing_after_a_long_grey_streak_injects_once_per_day(mod, mod_logs, tmp_path,
                                                                monkeypatch):
    monkeypatch.setattr(ws_runtime, "PAST_DAYS", 3)
    clock = Clock()
    _install(monkeypatch, tmp_path, opener=_opener_for(_clearing_rows()), clock=clock)
    _tick(tmp_path)

    turn = Turn(now=int(clock.now))
    blocks = ws.dynamic_blocks(turn)
    assert len(blocks) == 1
    assert "护栏" in blocks[0]
    assert ws.dynamic_blocks(turn) == ()
    assert _warnings(mod_logs) == []


def test_peer_first_spark_does_not_suppress_the_passive_block(mod, mod_logs, tmp_path,
                                                              monkeypatch):
    clock = Clock()
    peer = FakePeer()
    _install(monkeypatch, tmp_path, opener=_opener_for(_rows("cliff_drop")), clock=clock)
    ws.bind_peer(peer)
    _tick(tmp_path)
    assert len(peer.events) == 1

    turn = Turn(now=int(clock.now))
    assert len(ws.dynamic_blocks(turn)) == 1
    assert ws.dynamic_blocks(turn) == ()
    _tick(tmp_path)
    assert len(peer.events) == 1
    entry = ws_cache.load_cooldown(_data_dir(tmp_path))["weather:cliff_drop"]
    assert entry == {"last_sent_at": clock.now, "last_spark_at": clock.now,
                     "mentioned_day": ws_cache.day_key(clock.now)}
    assert _warnings(mod_logs) == []


def test_passive_first_does_not_suppress_the_first_spark(mod, mod_logs, tmp_path, monkeypatch):
    clock = Clock()
    _install(monkeypatch, tmp_path, opener=_opener_for(_rows("cliff_drop")), clock=clock)
    _tick(tmp_path)  # 未绑定 peer：只刷新，不消费引信冷却
    turn = Turn(now=int(clock.now))
    assert len(ws.dynamic_blocks(turn)) == 1
    assert ws.dynamic_blocks(turn) == ()

    peer = FakePeer()
    ws.bind_peer(peer)
    _tick(tmp_path)
    assert len(peer.events) == 1
    assert ws.dynamic_blocks(turn) == ()
    _tick(tmp_path)
    assert len(peer.events) == 1
    entry = ws_cache.load_cooldown(_data_dir(tmp_path))["weather:cliff_drop"]
    assert entry["last_sent_at"] == clock.now
    assert entry["last_spark_at"] == clock.now
    assert entry["mentioned_day"] == ws_cache.day_key(clock.now)
    assert _warnings(mod_logs) == []


def test_legacy_passive_timestamp_does_not_become_a_spark_cooldown(mod, mod_logs, tmp_path,
                                                                   monkeypatch):
    clock = Clock()
    data_dir = _data_dir(tmp_path)
    assert ws_cache.save_cooldown(data_dir, {"weather:cliff_drop": {
        "last_sent_at": clock.now, "mentioned_day": "",
    }}) is True
    peer = FakePeer()
    _install(monkeypatch, tmp_path, opener=_opener_for(_rows("cliff_drop")), clock=clock)
    ws.bind_peer(peer)
    _tick(tmp_path)
    assert len(peer.events) == 1
    entry = ws_cache.load_cooldown(data_dir)["weather:cliff_drop"]
    assert entry["last_sent_at"] == clock.now
    assert entry["last_spark_at"] == clock.now
    assert _warnings(mod_logs) == []


def test_passive_block_can_be_injected_again_on_the_next_day(mod, mod_logs, tmp_path,
                                                            monkeypatch):
    clock = Clock()
    _install(monkeypatch, tmp_path, opener=_opener_for(_rows("cliff_drop")), clock=clock)
    _tick(tmp_path)

    first = ws.dynamic_blocks(Turn(now=int(clock.now)))
    assert len(first) == 1
    assert ws.dynamic_blocks(Turn(now=int(clock.now))) == ()

    clock.advance(2 * 86400)
    # 跨日未刷新前旧内存缓存应失效（P1-2）；次日刷新后同标签可再次注入
    assert ws.dynamic_blocks(Turn(now=int(clock.now))) == ()
    _tick(tmp_path)
    again = ws.dynamic_blocks(Turn(now=int(clock.now)))
    assert len(again) == 1
    assert again[0] == first[0]
    assert _warnings(mod_logs) == []


def test_passive_block_switches_to_another_label_on_the_same_day(mod, mod_logs, tmp_path,
                                                                 monkeypatch):
    clock = Clock()
    _install(monkeypatch, tmp_path, opener=_opener_for(_rows("cliff_drop_and_severe")),
             clock=clock)
    _tick(tmp_path)

    turn = Turn(now=int(clock.now))
    first = ws.dynamic_blocks(turn)
    assert len(first) == 1
    second = ws.dynamic_blocks(turn)
    assert len(second) == 1
    assert second[0] != first[0]
    assert ws.dynamic_blocks(turn) == ()
    assert _warnings(mod_logs) == []


def test_bilateral_view_stops_repeating_when_weather_was_already_discussed(mod, mod_logs,
                                                                         tmp_path, monkeypatch):
    clock = Clock()
    monkeypatch.setattr(ws, "_now", clock)
    _install(monkeypatch, tmp_path, opener=_opener_for(_rows("cliff_drop")), clock=clock)
    _tick(tmp_path)

    view = FakeView(({"role": "user", "text": "今天天气怎么样", "ts": clock.now},))
    ws.bind_view(view)
    assert ws.dynamic_blocks(Turn(now=int(clock.now))) == ()
    assert view.calls == 1
    assert ws.dynamic_blocks(Turn(now=int(clock.now))) == ()
    assert _warnings(mod_logs) == []


def test_bilateral_discussion_preserves_both_channel_timestamps(mod, mod_logs, tmp_path,
                                                               monkeypatch):
    clock = Clock()
    monkeypatch.setattr(ws, "_now", clock)
    _install(monkeypatch, tmp_path, opener=_opener_for(_rows("cliff_drop")), clock=clock)
    ws.bind_peer(FakePeer())
    _tick(tmp_path)
    ws.bind_view(FakeView(({"role": "user", "text": "今天天气怎么样", "ts": clock.now},)))
    assert ws.dynamic_blocks(Turn(now=int(clock.now))) == ()
    entry = ws_cache.load_cooldown(_data_dir(tmp_path))["weather:cliff_drop"]
    assert entry == {"last_sent_at": 0.0, "last_spark_at": clock.now,
                     "mentioned_day": ws_cache.day_key(clock.now)}
    assert _warnings(mod_logs) == []


def test_bilateral_view_only_counts_messages_from_today(mod, mod_logs, tmp_path, monkeypatch):
    clock = Clock()
    monkeypatch.setattr(ws, "_now", clock)
    _install(monkeypatch, tmp_path, opener=_opener_for(_rows("cliff_drop")), clock=clock)
    _tick(tmp_path)

    ws.bind_view(FakeView(({"role": "user", "text": "前天天气如何", "ts": clock.now - 2 * 86400},)))
    assert len(ws.dynamic_blocks(Turn(now=int(clock.now)))) == 1
    assert _warnings(mod_logs) == []


def test_bilateral_view_failures_are_isolated(mod, mod_logs, tmp_path, monkeypatch):
    clock = Clock()
    monkeypatch.setattr(ws, "_now", clock)
    _install(monkeypatch, tmp_path, opener=_opener_for(_rows("cliff_drop")), clock=clock)
    _tick(tmp_path)

    ws.bind_view(FakeView(error=RuntimeError("boom")))
    blocks = ws.dynamic_blocks(Turn(now=int(clock.now)))
    assert len(blocks) == 1
    records = _warnings(mod_logs)
    assert len(records) == 1
    assert "boom" not in records[0].getMessage()


# --------------------------------------------------------------------------- ⑥ 规则总线命中与 carry_turns


def test_bind_rules_registers_literal_keywords_with_carry_turns_two(mod, mod_logs):
    handle = FakeRuleHandle()
    assert ws.bind_rules(handle) is None
    assert len(handle.calls) == 1
    rule_id, kwargs = handle.calls[0]
    assert rule_id == ws_vocab.RULE_ID
    assert kwargs["carry_turns"] == ws_vocab.CARRY_TURNS == 2
    keywords = kwargs["keywords"]
    assert tuple(keywords) == ws_vocab.RULE_KEYWORDS
    assert all(isinstance(word, str) and word and not any(char.isspace() for char in word)
               for word in keywords)
    for group in (ws_vocab.WEATHER_KEYWORDS, ws_vocab.FEELS_KEYWORDS,
                  ws_vocab.CLOTHING_KEYWORDS, ws_vocab.OUTDOOR_KEYWORDS):
        assert set(group) <= set(keywords)
    assert _warnings(mod_logs) == []


def test_vocab_is_a_pure_literal_word_list():
    assert ws_vocab.CARRY_TURNS == 2
    assert ws_vocab.RULE_ID.isidentifier()
    assert len(ws_vocab.RULE_KEYWORDS) == len(set(ws_vocab.RULE_KEYWORDS))
    assert ws_vocab.mentions_weather("今天天气怎么样") is True
    assert ws_vocab.mentions_weather("带把伞出门") is True
    assert ws_vocab.mentions_weather("写代码") is False
    # 非 ASCII 字节串只能在运行期构造（源码里不允许出现非 ASCII 字节字面量）
    for value in (None, 1, "天气".encode("utf-8"), [], {}):
        assert ws_vocab.mentions_weather(value) is False
    tree = ast.parse((PACKAGE / "vocab.py").read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            assert all(alias.name.split(".")[0] != "re" for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.module != "re"
        elif isinstance(node, ast.Call):
            func = node.func
            name = getattr(func, "attr", None) or getattr(func, "id", None)
            assert name != "compile"


def test_bind_rules_failures_are_isolated_with_one_warning(mod, mod_logs):
    ws.bind_rules(None)
    assert len(_warnings(mod_logs)) == 1
    mod_logs.clear()
    ws.bind_rules(FakeRuleHandle(error=RuntimeError("boom")))
    assert len(_warnings(mod_logs)) == 1
    assert "boom" not in _warnings(mod_logs)[0].getMessage()
    mod_logs.clear()
    ws.bind_rules(FakeRuleHandle(accepted=False))
    assert len(_warnings(mod_logs)) == 1


def test_rule_hit_injects_the_on_demand_summary_only_for_that_turn(mod, mod_logs, tmp_path,
                                                                  monkeypatch):
    clock = Clock()
    _install(monkeypatch, tmp_path, opener=_opener_for(_rows("ordinary")), clock=clock)
    _tick(tmp_path)

    turn = Turn(now=int(clock.now))
    assert ws.dynamic_blocks(turn) == ()          # 未命中轮：零注入

    ws.on_rule_hits(turn, [{"rule_id": ws_vocab.RULE_ID}])
    blocks = ws.dynamic_blocks(turn)
    assert len(blocks) == 1
    block = blocks[0]
    assert ws_rules.ON_DEMAND_GUARD in block
    assert "无关则直接忽略" in block
    assert "不沉淀进长期历史" in block
    assert "今日" in block and "明日" in block
    for phrase in BANNED_FICTION_PHRASES:
        assert phrase not in block, phrase

    # 标记绝不跨轮残留
    assert ws.dynamic_blocks(turn) == ()
    assert _warnings(mod_logs) == []


def test_rule_hit_marker_is_dropped_when_the_turn_fingerprint_differs(mod, mod_logs, tmp_path,
                                                                      monkeypatch):
    clock = Clock()
    _install(monkeypatch, tmp_path, opener=_opener_for(_rows("ordinary")), clock=clock)
    _tick(tmp_path)

    ws.on_rule_hits(Turn(msg_ids=(1,), now=int(clock.now)),
                    [{"rule_id": ws_vocab.RULE_ID}])
    assert ws.dynamic_blocks(Turn(msg_ids=(2,), now=int(clock.now))) == ()
    assert _warnings(mod_logs) == []


def test_rule_hits_from_other_rules_are_ignored(mod, mod_logs, tmp_path, monkeypatch):
    _install(monkeypatch, tmp_path, opener=_opener_for(_rows("ordinary")), clock=Clock())
    _tick(tmp_path)
    turn = Turn()
    ws.on_rule_hits(turn, [{"rule_id": "other_mod_rule"}])
    assert ws.dynamic_blocks(turn) == ()
    ws.on_rule_hits(turn, [{}])
    assert ws.dynamic_blocks(turn) == ()
    ws.on_rule_hits(turn, "not a sequence")
    assert ws.dynamic_blocks(turn) == ()
    assert _warnings(mod_logs) == []


def test_on_demand_block_stays_silent_without_weather_data(mod, mod_logs, tmp_path, monkeypatch):
    _install(monkeypatch, tmp_path, opener=FakeOpener(error=TimeoutError("slow")), clock=Clock())
    turn = Turn()
    ws.on_rule_hits(turn, [{"rule_id": ws_vocab.RULE_ID}])
    assert ws.dynamic_blocks(turn) == ()


# --------------------------------------------------------------------------- ⑦ spark_signal 投递


def test_spark_signal_is_published_as_pure_json(mod, mod_logs, tmp_path, monkeypatch):
    clock = Clock()
    peer = FakePeer()
    _install(monkeypatch, tmp_path, opener=_opener_for(_rows("cliff_drop")), clock=clock)
    ws.bind_peer(peer)
    _tick(tmp_path)

    assert len(peer.events) == 1
    event, payload = peer.events[0]
    assert event == ws.SPARK_EVENT == ws_rules.SIGNAL_NAME == "spark_signal"
    assert json.loads(json.dumps(payload)) == payload
    assert payload["source"] == MOD_NAME
    assert payload["cooldown_label"] == ws_rules.cooldown_label_for(payload["kind"])
    assert payload["ttl_seconds"] == ws_rules.DEFAULT_SPARK_TTL_SECONDS
    assert payload["generated_at"] == clock.now
    assert payload["expires_at"] == clock.now + ws_rules.DEFAULT_SPARK_TTL_SECONDS
    assert _warnings(mod_logs) == []


def test_spark_signal_is_not_republished_inside_the_cooldown(mod, mod_logs, tmp_path,
                                                            monkeypatch):
    clock = Clock()
    peer = FakePeer()
    _install(monkeypatch, tmp_path, opener=_opener_for(_rows("cliff_drop")), clock=clock)
    ws.bind_peer(peer)
    _tick(tmp_path)
    assert len(peer.events) == 1

    _tick(tmp_path)
    assert len(peer.events) == 1

    clock.advance(ws_params.DEFAULTS.anomaly_cooldown_seconds + 1)
    _tick(tmp_path)
    assert len(peer.events) == 2
    assert _warnings(mod_logs) == []


def test_spark_delivery_degrades_silently_without_a_peer(mod, mod_logs, tmp_path, monkeypatch):
    _install(monkeypatch, tmp_path, opener=_opener_for(_rows("cliff_drop")), clock=Clock())
    assert ws.bind_peer(None) is None
    _tick(tmp_path)
    assert _warnings(mod_logs) == []


def test_spark_publish_failure_is_isolated_with_one_warning(mod, mod_logs, tmp_path, monkeypatch):
    _install(monkeypatch, tmp_path, opener=_opener_for(_rows("cliff_drop")), clock=Clock())
    ws.bind_peer(FakePeer(error=RuntimeError("boom")))
    _tick(tmp_path)
    records = _warnings(mod_logs)
    assert len(records) == 1
    assert "boom" not in records[0].getMessage()


def test_ordinary_weather_publishes_no_spark_signal(mod, mod_logs, tmp_path, monkeypatch):
    peer = FakePeer()
    _install(monkeypatch, tmp_path, opener=_opener_for(_rows("ordinary")), clock=Clock())
    ws.bind_peer(peer)
    _tick(tmp_path)
    assert peer.events == []
    assert _warnings(mod_logs) == []


# --------------------------------------------------------------------------- ⑧ 管理员指令三态


def test_admin_command_status_refresh_and_sim(mod, mod_logs, tmp_path, monkeypatch):
    clock = Clock()
    opener = _opener_for(_rows("ordinary"))
    _install(monkeypatch, tmp_path, opener=opener, clock=clock)
    _tick(tmp_path)

    registrar = FakeCommandRegistrar()
    ws.bind_commands(registrar)
    assert len(registrar.calls) == 1
    handler = registrar.calls[0][1]

    status = handler("status")
    assert isinstance(status, str) and status
    assert "气象状态" in status and "缓存" in status

    calls_before = len(opener.calls)
    refreshed = handler("refresh")
    assert isinstance(refreshed, str) and "已立即刷新一次气象缓存" in refreshed
    assert len(opener.calls) == calls_before + 1

    calls_before = len(opener.calls)
    simulated = handler("sim cliff_drop")
    assert isinstance(simulated, str) and "模拟 cliff_drop" in simulated
    assert len(opener.calls) == calls_before      # sim 绝不触网
    assert _warnings(mod_logs) == []


def test_admin_command_usage_and_unknown_arguments(mod, mod_logs, tmp_path, monkeypatch):
    _install(monkeypatch, tmp_path, opener=_opener_for(_rows("ordinary")), clock=Clock())
    registrar = FakeCommandRegistrar()
    ws.bind_commands(registrar)
    handler = registrar.calls[0][1]
    for argument in ("", "   ", "sim", "sim unknown_kind", "bogus", None, 42):
        assert handler(argument) == ws.USAGE
    assert _warnings(mod_logs) == []


def test_admin_command_sim_restores_the_runtime_state(mod, mod_logs, tmp_path, monkeypatch):
    clock = Clock()
    _install(monkeypatch, tmp_path, opener=_opener_for(_rows("ordinary")), clock=clock)
    _tick(tmp_path)
    before = ws.exposed_state()

    registrar = FakeCommandRegistrar()
    ws.bind_commands(registrar)
    handler = registrar.calls[0][1]
    assert "命中异动 cliff_drop" in handler("sim 断崖降温")

    after = ws.exposed_state()
    assert after["anomaly_kinds"] == before["anomaly_kinds"] == []
    assert _warnings(mod_logs) == []


def test_admin_command_registration_failures_are_isolated(mod, mod_logs):
    ws.bind_commands(None)
    assert len(_warnings(mod_logs)) == 1
    mod_logs.clear()
    ws.bind_commands(FakeCommandRegistrar(error=RuntimeError("boom")))
    records = _warnings(mod_logs)
    assert len(records) == 1
    assert "boom" not in records[0].getMessage()
    mod_logs.clear()
    ws.bind_commands(FakeCommandRegistrar(accepted=False))
    assert len(_warnings(mod_logs)) == 1


# --------------------------------------------------------------------------- ⑨ 异常隔离


def test_dynamic_blocks_failure_is_isolated_with_one_warning(mod, mod_logs, tmp_path,
                                                            monkeypatch):
    _install(monkeypatch, tmp_path, opener=_opener_for(_rows("cliff_drop")), clock=Clock())

    def boom(self):
        raise RuntimeError("boom")

    monkeypatch.setattr(ws_runtime.Runtime, "passive_block", boom)
    assert ws.dynamic_blocks(Turn()) == ()
    records = _warnings(mod_logs)
    assert len(records) == 1
    assert records[0].levelno == logging.WARNING
    assert "boom" not in records[0].getMessage()


def test_scheduled_tick_failure_is_isolated_with_one_warning(mod, mod_logs, tmp_path,
                                                            monkeypatch):
    _install(monkeypatch, tmp_path, opener=_opener_for(_rows("ordinary")), clock=Clock())

    def boom(self):
        raise RuntimeError("boom")

    monkeypatch.setattr(ws_runtime.Runtime, "refresh", boom)
    _tick(tmp_path)
    records = _warnings(mod_logs)
    assert len(records) == 1
    assert records[0].levelno == logging.WARNING
    assert "boom" not in records[0].getMessage()


def test_exposed_state_failure_is_isolated_with_one_warning(mod, mod_logs, tmp_path,
                                                            monkeypatch):
    _install(monkeypatch, tmp_path, opener=_opener_for(_rows("ordinary")), clock=Clock())

    def boom(self):
        raise RuntimeError("boom")

    monkeypatch.setattr(ws_runtime.Runtime, "exposed", boom)
    assert ws.exposed_state() == {}
    records = _warnings(mod_logs)
    assert len(records) == 1
    assert "boom" not in records[0].getMessage()


def test_rule_hit_failure_is_isolated_with_one_warning(mod, mod_logs, tmp_path, monkeypatch):
    _install(monkeypatch, tmp_path, opener=_opener_for(_rows("ordinary")), clock=Clock())

    def boom(self):
        raise RuntimeError("boom")

    monkeypatch.setattr(ws_runtime.Runtime, "mark_rule_hit", boom)
    assert ws.on_rule_hits(Turn(), [{"rule_id": ws_vocab.RULE_ID}]) is None
    records = _warnings(mod_logs)
    assert len(records) == 1
    assert "boom" not in records[0].getMessage()


def test_command_failure_returns_a_string_and_logs_once(mod, mod_logs, tmp_path, monkeypatch):
    _install(monkeypatch, tmp_path, opener=_opener_for(_rows("ordinary")), clock=Clock())
    registrar = FakeCommandRegistrar()
    ws.bind_commands(registrar)
    handler = registrar.calls[0][1]

    def boom(self):
        raise RuntimeError("boom")

    monkeypatch.setattr(ws_runtime.Runtime, "exposed", boom)
    result = handler("status")
    assert isinstance(result, str)
    records = _warnings(mod_logs)
    assert len(records) == 1
    assert "boom" not in records[0].getMessage()


def test_runtime_never_raises_on_hostile_params_and_clock(mod, mod_logs, tmp_path, monkeypatch):
    runtime = ws_runtime.Runtime(_data_dir(tmp_path), "not params", clock="not callable",
                                 opener=None)
    monkeypatch.setattr(ws, "_runtime", runtime)
    assert ws.dynamic_blocks(Turn()) == ()
    assert isinstance(ws.exposed_state(), dict)
    assert ws.scheduled_jobs() == () or len(ws.scheduled_jobs()) == 1


# --------------------------------------------------------------------------- ⑩ Stage 3 源码纪律


def test_stage3_modules_stay_inside_the_mod_and_free_of_proactive_delivery():
    names = {path.name for path in PACKAGE.glob("*.py")}
    assert {"__init__.py", "runtime.py", "vocab.py"} <= names
    for source_path in sorted(PACKAGE.glob("*.py")):
        source = source_path.read_text(encoding="utf-8")
        lowered = source.lower()
        for word in FORBIDDEN_WORDS:
            assert word not in lowered, source_path
        for forbidden in FORBIDDEN_CALLABLES:
            assert forbidden not in source, source_path
        tree = ast.parse(source, filename=str(source_path))
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                if isinstance(node, ast.ImportFrom) and node.level:
                    continue
                for imported in _imported_roots(node):
                    assert imported.split(".")[0] != "app", source_path
                    if imported.startswith("mods."):
                        assert imported == "mods.weather_sense" \
                            or imported.startswith("mods.weather_sense."), source_path
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                assert node.name not in FORBIDDEN_CALLABLES, source_path
            elif isinstance(node, ast.Attribute):
                assert node.attr not in FORBIDDEN_CALLABLES, source_path


def test_vocab_module_has_no_runtime_imports_and_no_side_effects():
    tree = ast.parse((PACKAGE / "vocab.py").read_text(encoding="utf-8"))
    imports = [node for node in ast.walk(tree)
               if isinstance(node, (ast.Import, ast.ImportFrom))
               and not (isinstance(node, ast.ImportFrom) and node.module == "__future__")]
    assert imports == []


# --------------------------------------------------------------------------- ⑪ v0.3.1 回归补强


def test_cache_allows_workspace_under_data_parent_dir(tmp_path, cache_logs):
    """P0-3：工作区位于 tmp_path/data/ws 下时，forecast 与 cooldown 均可正常落盘。"""
    data_dir = tmp_path / "data" / "ws" / "modsdata" / "weather_sense"
    assert ws_cache.save_forecast(data_dir, {"daily": {}}, now=NOW) is True
    assert ws_cache.load_forecast(data_dir, now=NOW) == ({"daily": {}}, True)
    entries = {"heavy_rain": {"last_sent_at": NOW, "last_spark_at": 0.0, "mentioned_day": "2026-12-17"}}
    assert ws_cache.save_cooldown(data_dir, entries) is True
    assert ws_cache.load_cooldown(data_dir) == entries
    assert _warnings(cache_logs) == []


def test_default_none_coordinates_stay_silent_without_network(mod, mod_logs, tmp_path, monkeypatch):
    """决策 3=A：默认经纬度为 None 时静默不发网络请求、不注入天气块、不抛异常，且 /weather status 清晰提示。"""
    opener = _opener_for(_rows("severe"))
    _install(monkeypatch, tmp_path, opener=opener, clock=Clock(), params=ws_params.DEFAULTS)

    assert ws_params.DEFAULTS.latitude is None and ws_params.DEFAULTS.longitude is None
    _tick(tmp_path)
    assert opener.calls == []
    assert ws.dynamic_blocks(Turn()) == ()
    assert _warnings(mod_logs) == []

    registrar = FakeCommandRegistrar()
    ws.bind_commands(registrar)
    handler = registrar.calls[0][1]
    status = handler("status")
    assert "modsdata/weather_sense/params.yaml" in status
    assert "未配置经纬度" in status
    refresh_reply = handler("refresh")
    assert "未配置经纬度" in refresh_reply
    assert opener.calls == []


def test_clearing_rule_works_with_default_past_days_and_dynamic_streak(mod, mod_logs, tmp_path, monkeypatch):
    """P1-2：规则 ④ 久阴骤晴在默认配置（不 monkeypatch PAST_DAYS）下即可直接命中，并随 overcast_streak_days 动态调整 past_days。"""
    opener = _opener_for(_clearing_rows())
    _install(monkeypatch, tmp_path, opener=opener, clock=Clock())
    _tick(tmp_path)
    assert len(opener.calls) == 1
    query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(opener.calls[0][0].full_url).query))
    assert query["past_days"] == "3"
    assert "clearing" in ws.exposed_state()["anomaly_kinds"]

    # 自定义 overcast_streak_days=5 → 请求 past_days=5
    opener5 = _opener_for(_clearing_rows())
    params5 = replace(_TEST_PARAMS, overcast_streak_days=5)
    _install(monkeypatch, tmp_path, opener=opener5, clock=Clock(), params=params5,
             data_dir=tmp_path / "modsdata5" / "weather_sense")
    _tick(tmp_path)
    query5 = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(opener5.calls[0][0].full_url).query))
    assert query5["past_days"] == "5"


def test_memory_cache_expires_on_ttl_and_invalidates_across_day(mod, mod_logs, tmp_path, monkeypatch):
    """P1-2：_forecast_now() 校验 TTL（同日过期标 _fresh=False）与跨自然日（直接失效返 None）。"""
    clock = Clock(time.mktime((2026, 12, 17, 10, 0, 0, 0, 0, -1)))
    opener = _opener_for(_rows("severe"))
    runtime = _install(monkeypatch, tmp_path, opener=opener, clock=clock)
    assert runtime.refresh() is True
    assert runtime.exposed()["cache_fresh"] is True

    # 同日超过 TTL（900s）：保留当日事实但标 cache_fresh=False
    clock.advance(1200)
    state_stale = runtime.exposed()
    assert state_stale["has_data"] is True
    assert state_stale["cache_fresh"] is False

    # 跨到次日：内存缓存直接失效，返回 None / 无数据
    clock.advance(86400)
    assert runtime.forecast() is None
    assert runtime.exposed()["has_data"] is False
    assert ws.dynamic_blocks(Turn()) == ()


def test_build_ssl_context_falls_back_to_certifi(monkeypatch):
    """P1-2：系统默认 verify paths 均为空时自动回退到 certifi CA 证书。"""
    import ssl as _ssl

    captured = {}

    class _Paths:
        cafile = None
        capath = None

    monkeypatch.setattr(_ssl, "get_default_verify_paths", lambda: _Paths())
    real_ctx = _ssl.create_default_context()

    def fake_ctx(*, cafile=None):
        captured["cafile"] = cafile
        return real_ctx

    monkeypatch.setattr(_ssl, "create_default_context", fake_ctx)
    ctx = ws_net._build_ssl_context()
    assert ctx is real_ctx
    assert captured.get("cafile") is not None
