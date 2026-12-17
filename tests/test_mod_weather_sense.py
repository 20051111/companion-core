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
ALLOWED_URL = BASE_URL + "?latitude=28.68&longitude=121.44&timezone=auto&forecast_days=2&past_days=1"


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
    (BASE_URL + "?latitude=28.68\n", "forbidden_char"),
    (BASE_URL + "?latitude=\x00", "forbidden_char"),
    (BASE_URL + "?latitude=28.68\x7f", "forbidden_char"),
    (" " + BASE_URL, "forbidden_char"),
    (BASE_URL + "?apikey=secret", "query_key"),
    (BASE_URL + "?latitude=28.68;drop", "query_value"),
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
    url = ws_net.build_forecast_url(28.68, 121.44, daily=("temperature_2m_max", "precipitation_sum"),
                                    forecast_days=2, past_days=1)
    assert ws_net.is_allowed_url(url)
    parts = urllib.parse.urlsplit(url)
    assert (parts.scheme, parts.netloc, parts.path) == ("https", "api.open-meteo.com:443", "/v1/forecast")
    query = dict(urllib.parse.parse_qsl(parts.query))
    assert query["latitude"] == "28.68"
    assert query["longitude"] == "121.44"
    assert query["daily"] == "temperature_2m_max,precipitation_sum"
    assert query["forecast_days"] == "2"
    assert query["past_days"] == "1"
    assert query["timezone"] == "auto"


@pytest.mark.parametrize("override", [
    {"latitude": 91},
    {"longitude": -181},
    {"latitude": True},
    {"longitude": "121.44"},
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
    arguments = {"latitude": 28.68, "longitude": 121.44}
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
    payload = ws_net.fetch_forecast(28.68, 121.44, opener=opener, daily=("temperature_2m_max",))
    assert payload == {"daily": {}}
    request, _ = opener.calls[0]
    assert ws_net.is_allowed_url(request.full_url)
    assert _warnings(net_logs) == []


def test_fetch_forecast_degrades_when_the_url_cannot_be_built(net_logs):
    opener = FakeOpener(FakeResponse(b"{}"))
    assert ws_net.fetch_forecast(999, 121.44, opener=opener) is None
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
    assert path.is_file()
    text = path.read_text(encoding="utf-8")
    assert text.lstrip().startswith("#")
    assert "纬度" in text and "默认 28.68" in text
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
    original = b"latitude: [28.68, 121.44\n"
    path.write_bytes(original)
    assert ws_params.load_params(path) == ws_params.DEFAULTS
    assert path.read_bytes() == original
    records = _warnings(params_logs)
    assert len(records) == 1
    assert "28.68" not in records[0].getMessage()


@pytest.mark.parametrize("original", [b"", b"- 28.68\n- 121.44\n", b"just a string\n"])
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
        "heavy_rain": {"last_sent_at": NOW - 10, "mentioned_day": "2026-12-17"},
        "cold_snap": {"last_sent_at": 0, "mentioned_day": ""},
    }
    assert ws_cache.save_cooldown(data_dir, entries) is True
    assert ws_cache.load_cooldown(data_dir) == entries
    assert _warnings(cache_logs) == []
    assert sorted(path.name for path in data_dir.iterdir()) == ["cooldown.json"]


def test_missing_cooldown_state_is_silent(tmp_path, cache_logs):
    assert ws_cache.load_cooldown(_data_dir(tmp_path)) == {}
    assert _warnings(cache_logs) == []


@pytest.mark.parametrize("body", [
    {"entries": []},
    {"entries": {"rain": []}},
    {"entries": {"rain": {"last_sent_at": -1}}},
    {"entries": {"rain": {"last_sent_at": "soon"}}},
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
        "broken": {"last_sent_at": -1},
        "not_a_dict": [],
    }
    snapshot = copy.deepcopy(entries)
    pruned = ws_cache.prune_cooldown(entries, now=NOW)
    assert set(pruned) == {"recent", "today_only"}
    assert entries == snapshot
    assert ws_cache.prune_cooldown("nope") == {}
    assert set(ws_cache.prune_cooldown(entries, now=NOW, retention_seconds=0)) == {
        "recent", "today_only",
    }
    assert set(ws_cache.prune_cooldown(entries, now=NOW, retention_seconds=30 * 86400)) == {
        "recent", "expired", "today_only",
    }


def test_prune_cooldown_caps_the_number_of_labels():
    entries = {f"label{index:03d}": {"last_sent_at": NOW - index, "mentioned_day": ""}
               for index in range(ws_cache.MAX_COOLDOWN_ENTRIES + 6)}
    pruned = ws_cache.prune_cooldown(entries, now=NOW)
    assert len(pruned) == ws_cache.MAX_COOLDOWN_ENTRIES
    assert set(pruned) == {f"label{index:03d}" for index in range(ws_cache.MAX_COOLDOWN_ENTRIES)}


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
