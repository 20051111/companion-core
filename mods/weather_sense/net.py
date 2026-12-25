"""`weather_sense` 受控只读抓取层（Stage 1 · 数据层）。

职责边界（严格）：
- 只允许访问用户已批准的唯一出口：`https://api.open-meteo.com:443/v1/forecast`；
- 只读 GET、无凭据、无 Cookie、无代理、超时 10s、响应体硬上限 1 MB；
- 任何重定向目标必须重新过同一套白名单校验，越界即拒绝；
- 任何失败（校验失败 / 超时 / 网络异常 / 非 200 / 超限 / JSON 不可解析）统一降级返回
  ``None``，并且**每次失败恰 1 条脱敏 WARNING**（只记失败类别与异常类型名，绝不记录
  URL、query、响应正文或异常消息文本）；
- 零 ``app/`` 依赖、零第三方依赖，只用标准库。

单测必须注入假 opener（``fetch(url, opener=fake)`` 或替换模块级 ``_open``），
本模块自身不做任何真实网络兜底。
"""

from __future__ import annotations

import json
import logging
import math
import re
import ssl
import urllib.error
import urllib.parse
import urllib.request

__all__ = [
    "ALLOWED_HOST",
    "ALLOWED_PATH",
    "ALLOWED_PORT",
    "ALLOWED_QUERY_KEYS",
    "ALLOWED_SCHEME",
    "MAX_RESPONSE_BYTES",
    "TIMEOUT_SECONDS",
    "UrlRejected",
    "build_forecast_url",
    "fetch",
    "fetch_forecast",
    "is_allowed_url",
    "validate_url",
]

_LOGGER = logging.getLogger(__name__)

# ---- 硬编码白名单（新增任何域名 / 路径仍须单独审批） -------------------------
ALLOWED_SCHEME = "https"
ALLOWED_HOST = "api.open-meteo.com"
ALLOWED_PORT = 443
ALLOWED_PATH = "/v1/forecast"

TIMEOUT_SECONDS = 10.0
MAX_RESPONSE_BYTES = 1024 * 1024  # 1 MB 硬上限
_READ_STEP = 65536

# 本模块自己拼出的参数名白名单；外部输入一律不得透传成 query。
ALLOWED_QUERY_KEYS = frozenset({
    "latitude",
    "longitude",
    "daily",
    "hourly",
    "current",
    "timezone",
    "forecast_days",
    "past_days",
    "temperature_unit",
    "wind_speed_unit",
    "precipitation_unit",
    "timeformat",
})

_ALLOWED_NETLOCS = frozenset({ALLOWED_HOST, f"{ALLOWED_HOST}:{ALLOWED_PORT}"})
_SAFE_VALUE = re.compile(r"^[A-Za-z0-9_,./+-]+$")
_SAFE_NAME = re.compile(r"^[A-Za-z0-9_]+$")
_SAFE_TYPE_NAME = re.compile(r"[^A-Za-z0-9_]")


class UrlRejected(ValueError):
    """URL 未通过白名单校验。``category`` 为脱敏失败类别，不含任何 URL 片段。"""

    def __init__(self, category: str):
        super().__init__(category)
        self.category = category


def validate_url(url) -> None:
    """纯函数：校验 URL 是否落在唯一批准出口内；不通过即抛 :class:`UrlRejected`。

    校验项：类型 / 控制字符与空白与 ``#`` / scheme / 凭据 / host / port / path /
    query 参数名与取值字符集。
    """
    if not isinstance(url, str) or not url:
        raise UrlRejected("malformed")
    for char in url:
        if char == "#" or char.isspace() or ord(char) < 0x20 or ord(char) == 0x7F:
            raise UrlRejected("forbidden_char")
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError as exc:  # 解析异常不外泄原文
        raise UrlRejected("malformed") from None
    if parts.scheme != ALLOWED_SCHEME:
        raise UrlRejected("scheme")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise UrlRejected("credentials")
    if parts.netloc not in _ALLOWED_NETLOCS:
        raise UrlRejected("host")
    try:
        port = parts.port
    except ValueError:
        raise UrlRejected("port") from None
    if port is not None and port != ALLOWED_PORT:
        raise UrlRejected("port")
    if parts.path != ALLOWED_PATH:
        raise UrlRejected("path")
    if parts.query:
        try:
            pairs = urllib.parse.parse_qsl(parts.query, keep_blank_values=True, strict_parsing=True)
        except ValueError:
            raise UrlRejected("query") from None
        for key, value in pairs:
            if key not in ALLOWED_QUERY_KEYS:
                raise UrlRejected("query_key")
            if not _SAFE_VALUE.match(value):
                raise UrlRejected("query_value")


def is_allowed_url(url) -> bool:
    """纯函数布尔包装：``validate_url`` 不抛异常即为 True。"""
    try:
        validate_url(url)
    except UrlRejected:
        return False
    return True


def _number(value, low, high, label):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be a number")
    number = float(value)
    if not math.isfinite(number) or not low <= number <= high:
        raise ValueError(f"{label} out of range")
    return f"{number:.4f}".rstrip("0").rstrip(".") or "0"


def _names(values, label):
    if isinstance(values, str):
        values = (values,)
    items = tuple(values)
    for item in items:
        if not isinstance(item, str) or not _SAFE_NAME.match(item):
            raise ValueError(f"{label} contains an unsupported variable name")
    return ",".join(items)


def _days(value, label):
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 16:
        raise ValueError(f"{label} must be an integer within 0..16")
    return str(value)


def build_forecast_url(
    latitude,
    longitude,
    *,
    daily=(),
    hourly=(),
    current=(),
    timezone="auto",
    forecast_days=2,
    past_days=1,
    temperature_unit=None,
    wind_speed_unit=None,
    precipitation_unit=None,
    timeformat=None,
) -> str:
    """纯函数：仅用白名单参数名拼出受控 URL，并自校验后返回。

    参数非法时抛 ``ValueError``（程序员错误，由上层转成一次脱敏降级）。
    """
    pairs = [
        ("latitude", _number(latitude, -90.0, 90.0, "latitude")),
        ("longitude", _number(longitude, -180.0, 180.0, "longitude")),
    ]
    if daily:
        pairs.append(("daily", _names(daily, "daily")))
    if hourly:
        pairs.append(("hourly", _names(hourly, "hourly")))
    if current:
        pairs.append(("current", _names(current, "current")))
    if not isinstance(timezone, str) or not _SAFE_VALUE.match(timezone):
        raise ValueError("timezone is unsupported")
    pairs.append(("timezone", timezone))
    pairs.append(("forecast_days", _days(forecast_days, "forecast_days")))
    pairs.append(("past_days", _days(past_days, "past_days")))
    for key, value in (
        ("temperature_unit", temperature_unit),
        ("wind_speed_unit", wind_speed_unit),
        ("precipitation_unit", precipitation_unit),
        ("timeformat", timeformat),
    ):
        if value is None:
            continue
        if not isinstance(value, str) or not _SAFE_NAME.match(value):
            raise ValueError(f"{key} is unsupported")
        pairs.append((key, value))
    query = urllib.parse.urlencode(pairs)
    url = f"{ALLOWED_SCHEME}://{ALLOWED_HOST}:{ALLOWED_PORT}{ALLOWED_PATH}?{query}"
    validate_url(url)
    return url


class _GuardedRedirectHandler(urllib.request.HTTPRedirectHandler):
    """重定向目标必须重新过同一套白名单校验，越界即拒绝。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        validate_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _build_ssl_context() -> ssl.SSLContext:
    """构建 HTTPS 校验上下文：系统/环境变量缺失 CA 路径时自动回退到 certifi。"""
    paths = ssl.get_default_verify_paths()
    if paths.cafile is None and paths.capath is None:
        try:
            import certifi

            cafile = certifi.where()
            if cafile:
                return ssl.create_default_context(cafile=cafile)
        except Exception:
            pass
    return ssl.create_default_context()


def _default_opener():
    # 显式禁用代理：代理会把请求带到未经审批的出口。
    # 注：空 proxies 的 ProxyHandler 不暴露任何 <scheme>_open 方法，因此不会被
    # OpenerDirector 登记进 opener.handlers；但它仍会顶掉 build_opener 的默认
    # ProxyHandler（代理确实被禁用）。单测请断言传入 build_opener 的 handler 元组，
    # 不要依赖 opener.handlers 的登记实现细节。
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        _GuardedRedirectHandler(),
        urllib.request.HTTPSHandler(context=_build_ssl_context()),
    )


def _open(request, timeout):
    """模块级可替换入口（单测可 monkeypatch 为假实现）。"""
    return _default_opener().open(request, timeout=timeout)


def _type_name(exc) -> str:
    name = _SAFE_TYPE_NAME.sub("", type(exc).__name__)[:64]
    return name or "unknown"


def _fail(category: str, exc=None):
    """唯一日志出口：每次失败恰 1 条脱敏 WARNING（无 URL / 正文 / 异常消息）。"""
    _LOGGER.warning(
        "weather_sense.net: fetch failed (category=%s, error=%s)",
        category,
        _type_name(exc) if exc is not None else "-",
    )
    return None


def _classify(exc) -> str:
    if isinstance(exc, UrlRejected):
        return exc.category
    if isinstance(exc, urllib.error.HTTPError):
        return "http_status"
    if isinstance(exc, TimeoutError):
        return "timeout"
    if isinstance(exc, urllib.error.URLError):
        reason = getattr(exc, "reason", None)
        if isinstance(reason, TimeoutError):
            return "timeout"
        return "network"
    return "network"


def _status_of(response):
    status = getattr(response, "status", None)
    if status is None:
        getter = getattr(response, "getcode", None)
        if callable(getter):
            try:
                status = getter()
            except Exception:
                status = None
    return status if isinstance(status, int) and not isinstance(status, bool) else None


def _declared_length(response):
    headers = getattr(response, "headers", None)
    getter = getattr(headers, "get", None)
    if not callable(getter):
        return None
    try:
        raw = getter("Content-Length")
    except Exception:
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    return value if value >= 0 else None


def fetch(url, *, opener=None, timeout=TIMEOUT_SECONDS, max_bytes=MAX_RESPONSE_BYTES):
    """受控只读抓取：成功返回解析后的 ``dict``，任何失败返回 ``None`` 并记 1 条脱敏 WARNING。

    ``opener`` 需提供 ``open(request, timeout=...)``（单测注入假实现，零真实网络）。
    """
    try:
        validate_url(url)
    except Exception as exc:
        return _fail(_classify(exc) if isinstance(exc, UrlRejected) else "validation", exc)
    try:
        timeout = float(timeout)
        max_bytes = int(max_bytes)
    except (TypeError, ValueError) as exc:
        return _fail("argument", exc)
    if not timeout > 0 or max_bytes <= 0:
        return _fail("argument")
    request = urllib.request.Request(
        url,
        method="GET",
        headers={"Accept": "application/json", "User-Agent": "companion-core-weather-sense"},
    )
    open_fn = opener if opener is not None else _open
    response = None
    try:
        response = open_fn(request, timeout)
        status = _status_of(response)
        if status is not None and status != 200:
            return _fail("http_status")
        declared = _declared_length(response)
        if declared is not None and declared > max_bytes:
            return _fail("oversize")
        chunks = []
        total = 0
        while True:
            chunk = response.read(min(_READ_STEP, max_bytes - total + 1))
            if not chunk:
                break
            if not isinstance(chunk, (bytes, bytearray)):
                return _fail("bad_payload")
            total += len(chunk)
            if total > max_bytes:
                return _fail("oversize")
            chunks.append(bytes(chunk))
        try:
            text = b"".join(chunks).decode("utf-8")
        except UnicodeDecodeError as exc:
            return _fail("bad_json", exc)
        try:
            payload = json.loads(text)
        except ValueError as exc:
            return _fail("bad_json", exc)
        if not isinstance(payload, dict):
            return _fail("bad_payload")
        return payload
    except Exception as exc:  # 失败隔离：绝不向上抛，绝不吞掉日志
        return _fail(_classify(exc), exc)
    finally:
        closer = getattr(response, "close", None)
        if callable(closer):
            try:
                closer()
            except Exception:
                pass


def fetch_forecast(latitude, longitude, *, opener=None, timeout=TIMEOUT_SECONDS,
                   max_bytes=MAX_RESPONSE_BYTES, **params):
    """拼 URL + 抓取的一体入口；拼装失败同样只记 1 条脱敏 WARNING 并返回 ``None``。"""
    try:
        url = build_forecast_url(latitude, longitude, **params)
    except Exception as exc:
        return _fail("argument", exc)
    return fetch(url, opener=opener, timeout=timeout, max_bytes=max_bytes)
