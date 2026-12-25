"""主对话「工具调用式联网」（K-06）：把搜索作为 function tool 交给模型，由引擎自己执行并回灌。

为什么不用各家网关的联网字段
----------------------------
``web_search_options`` / ``web_search_preview`` / ``enable_search`` 这类**服务端联网**字段在不同
中转站行为不一：有的直接 400，有的**静默丢弃**（模型于是照着训练记忆编造实时数据）。而
OpenAI 兼容协议里的 ``tools`` + ``tool_calls`` 是通用能力——**只要模型会调工具就能联网，与供应商无关**。

本模块只做三件事
----------------
1. 提供 ``web_search`` 的 function tool 定义；
2. 跑一轮「模型请求 → 工具调用 → 引擎执行 → 结果回灌 → 模型定稿」；
3. 提供默认执行器：走引擎既有的受控只读抓取（:func:`app.net_explore.fetch_url_body`，
   已含内网 / 环回拦截、受限重定向与正文抽取），抓搜索结果页的正文交给模型。

零行为变更保证
--------------
本模块**只在** ``models.main_chat_web_search`` 为真、且客户端实现了 ``build_messages`` / ``complete``
时才被 :mod:`app.core` 调用；其余情况主链路逐字节不变。执行器可注入，单测用 Fake，零真实网络。
"""

from __future__ import annotations

import json
import logging
import os
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable

from app.llm import LLMError, _chat_request
from app.web_tools import (
    EXTRA_TOOLS,
    default_encyclopedia_executor,
    default_news_executor,
    default_stock_executor,
)

logger = logging.getLogger(__name__)

__all__ = [
    "WEB_SEARCH_TOOL",
    "FETCH_URL_TOOL",
    "EXCHANGE_RATE_TOOL",
    "WEATHER_TOOL",
    "MAX_RESULT_CHARS",
    "MAX_RESULTS",
    "UNAVAILABLE_NOTE",
    "ToolSearchResult",
    "SearchExecutor",
    "search_configured",
    "parse_query",
    "run_tool_search",
    "default_search_executor",
    "default_fetch_executor",
    "default_exchange_rate_executor",
    "default_weather_executor",
    "parse_argument",
]

#: 交给模型的工具定义（普通 function tool，任何支持 tools 的端点都认）。
WEB_SEARCH_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "web_search",
        "description": (
            "搜索互联网获取实时信息（汇率、新闻、天气、版本号、赛事比分等）。"
            "只在需要最新数据、且你自己无法确定时调用。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "搜索关键词"},
            },
            "required": ["query"],
        },
    },
}

#: 读任意公开 URL 正文的工具（零凭据，复用引擎受控抓取）——模型知道 URL 时直接用它，不必经搜索引擎。
FETCH_URL_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "fetch_url",
        "description": (
            "读取一个公开网页（http/https）的正文内容。已知具体网址时优先用它。"
            "优先选**结构化或静态**的数据源（JSON API、官网数据表），"
            "JS 渲染的站点（如 xe.com 的换算页）通常抓不到正文；"
            "抓取失败时可以换一个数据源再试。不要用来读内网或本机地址。"
        ),
        "parameters": {
            "type": "object",
            "properties": {"url": {"type": "string", "description": "完整网址，含 http:// 或 https://"}},
            "required": ["url"],
        },
    },
}

#: 实时汇率查询工具（零凭据 JSON API：优先 frankfurter.app，回退 open.er-api.com）。
EXCHANGE_RATE_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "get_exchange_rate",
        "description": (
            "查询两种货币之间的最新参考汇率（零凭据官方公开 JSON 接口，无需网页搜索）。"
            "用户问汇率、换算（如英镑兑人民币、美元兑日元）时优先直接调用。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "base": {"type": "string", "description": "基准货币三位 ISO 代码，例如 GBP、USD、EUR、JPY、CNY"},
                "target": {"type": "string", "description": "目标货币三位 ISO 代码，例如 CNY、USD、EUR"},
            },
            "required": ["base", "target"],
        },
    },
}

#: 实时天气查询工具（零凭据 JSON API：Open-Meteo Geocoding + Forecast）。
WEATHER_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "get_weather",
        "description": (
            "查询指定城市的当前实时天气（温度、体感、湿度、风速、天气状况；零凭据公开 JSON 接口，无需网页搜索）。"
            "用户问某地天气、气温、下不下雨时优先直接调用。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "city": {"type": "string", "description": "城市名称，例如 北京、上海、London、Tokyo"},
            },
            "required": ["city"],
        },
    },
}

#: 回灌给模型的单次搜索结果字符上限（控制 token）。
MAX_RESULT_CHARS = 3000

#: 单次搜索返回的条数上限。
MAX_RESULTS = 5

#: 未配置搜索服务时回灌给模型的固定说明（宁可说没有，也不喂垃圾结果让模型编造）。
UNAVAILABLE_NOTE = (
    "未配置通用搜索服务（环境变量 COMPANION_SEARCH_PROVIDER / COMPANION_SEARCH_API_KEY）。"
    "若要查询汇率请用 get_exchange_rate，查询天气请用 get_weather，读取已知网址请用 fetch_url；"
    "其它实时信息本轮无法检索，请如实告知用户，不要凭记忆编造。"
)

_WMO_WEATHER_CODES: dict[int, str] = {
    0: "晴",
    1: "大部晴朗",
    2: "多云",
    3: "阴",
    45: "雾",
    48: "雾凇",
    51: "毛毛雨（弱）",
    53: "毛毛雨（中）",
    55: "毛毛雨（强）",
    61: "小雨",
    63: "中雨",
    65: "大雨",
    71: "小雪",
    73: "中雪",
    75: "大雪",
    80: "阵雨（弱）",
    81: "阵雨（中）",
    82: "强阵雨",
    95: "雷暴",
}

#: 搜索执行器：入参 query，返回可直接回灌给模型的文本。
SearchExecutor = Callable[[str], str]


@dataclass(frozen=True, slots=True)
class ToolSearchResult:
    """一轮工具调用联网的结果。"""

    text: str
    used: bool = False
    supported: bool = True
    queries: tuple[str, ...] = ()
    fetched: tuple[str, ...] = ()


def _safe_arguments(arguments: Any) -> str:
    """回放给端点的 tool_call arguments 必须是合法 JSON 字符串。

    模型偶尔会吐出截断 / 非法 JSON；原样回放会被中转站以 422 拒绝，导致整轮没有回复。
    非法时退化为 ``{}``——工具执行侧本来就取不到字段，会回可读说明。
    """
    if isinstance(arguments, dict):
        try:
            return json.dumps(arguments, ensure_ascii=False)
        except (TypeError, ValueError):
            return "{}"
    text = arguments if isinstance(arguments, str) else ""
    if not text.strip():
        return "{}"
    try:
        json.loads(text)
    except (TypeError, ValueError):
        logger.warning("tool call arguments were not valid JSON; replaying {}")
        return "{}"
    return text


def parse_argument(arguments: Any, name: str) -> str:
    """从模型给的 ``arguments``（JSON 字符串或 dict）里取指定字段；取不到返回空串。"""
    payload: Any = arguments
    if isinstance(arguments, str):
        try:
            payload = json.loads(arguments or "{}")
        except (TypeError, ValueError):
            return ""
    if not isinstance(payload, dict):
        return ""
    value = payload.get(name)
    return value.strip() if isinstance(value, str) else ""


def search_configured() -> bool:
    """是否已配置通用搜索服务（serper / tavily + API Key）。"""
    provider = os.environ.get("COMPANION_SEARCH_PROVIDER", "").strip().lower()
    api_key = os.environ.get("COMPANION_SEARCH_API_KEY", "").strip()
    return provider in ("serper", "tavily") and bool(api_key)


def _check_cancelled() -> None:
    cancel = getattr(_chat_request, "cancel", None)
    if cancel is not None and cancel.is_set():
        raise LLMError("tool search cancelled", kind="cancelled")


def _is_tool_protocol_error(exc: Exception) -> bool:
    """Return True only for 400/422 tool-protocol incompatibility errors.

    Auth, quota, rate-limit, timeout, network, 5xx and cancellation errors must propagate to
    the upper fallback / cancellation handler rather than silently falling back to plain chat.
    """
    if isinstance(exc, LLMError) and exc.kind in ("cancelled", "auth", "quota", "region", "timeout", "not_found"):
        return False
    for candidate in (exc, exc.__cause__):
        status = getattr(candidate, "status_code", None)
        if isinstance(status, int):
            return status in (400, 422)
    text = str(exc).lower()
    non_protocol_markers = (
        "401", "403", "429", "500", "502", "503", "504",
        "unauthorized", "forbidden", "rate limit", "quota",
        "timeout", "timed out", "cancelled", "canceled",
        "connection error", "connection refused",
    )
    if any(marker in text for marker in non_protocol_markers):
        return False
    protocol_markers = (
        "400", "422", "bad request", "unprocessable", "invalid_request_error",
        "tool_choice", "tool_calls", "tools", "function", "unsupported", "not supported",
    )
    return any(marker in text for marker in protocol_markers)


def run_tool_search(
    client: Any,
    *,
    system_instruction: str,
    history: list[dict],
    user_text: str,
    executor: SearchExecutor,
    fetch_executor: SearchExecutor | None = None,
    exchange_rate_executor: Callable[[str, str], str] | None = None,
    weather_executor: SearchExecutor | None = None,
    include_search: bool | None = None,
    max_rounds: int = 3,
) -> ToolSearchResult:
    """按可用能力挂载工具并跑最多 ``max_rounds`` 轮；模型不调工具就原样返回它的回复。

    * ``web_search``：仅在 ``include_search`` 为真（或默认使用自定义 ``executor`` / 已配置搜索服务）时挂载；
    * ``fetch_url``：走 ``fetch_executor``（零凭据受控抓取）；
    * ``get_exchange_rate`` / ``get_weather``：传入对应执行器时挂载（零凭据官方 JSON API）。

    客户端不支持工具（没有 ``build_messages`` / ``complete``）时退回普通 ``chat()``，
    并标记 ``supported=False``——调用方据此知道「这轮没有联网能力」。
    """
    build = getattr(client, "build_messages", None)
    complete = getattr(client, "complete", None)
    if not callable(build) or not callable(complete):
        reply = client.chat(
            system_instruction=system_instruction, history=history, user_text=user_text,
        )
        return ToolSearchResult(text=reply, used=False, supported=False)

    use_search = (
        include_search
        if include_search is not None
        else (executor is not default_search_executor or search_configured())
    )
    tools: list[dict[str, Any]] = []
    if use_search:
        tools.append(WEB_SEARCH_TOOL)
    tools.append(FETCH_URL_TOOL)
    if exchange_rate_executor is not None:
        tools.append(EXCHANGE_RATE_TOOL)
    if weather_executor is not None:
        tools.append(WEATHER_TOOL)
    # 领域工具（股票 / 新闻 / 百科）：零凭据、纯 JSON / RSS，与通用联网能力并存。
    tools.extend(EXTRA_TOOLS)

    messages = list(build(
        system_instruction=system_instruction, history=history, user_text=user_text,
    ))
    queries: list[str] = []
    fetched: list[str] = []
    text = ""
    try:
        for round_index in range(max(1, int(max_rounds))):
            _check_cancelled()
            text, calls = complete(messages, tools=tools)
            if not calls:
                return ToolSearchResult(
                    text=text, used=bool(queries or fetched), supported=True,
                    queries=tuple(queries), fetched=tuple(fetched),
                )
            messages.append({
                "role": "assistant",
                "content": text or "",
                "tool_calls": [
                    {
                        "id": call.get("id") or f"call_{round_index}_{index}",
                        "type": "function",
                        "function": {
                            "name": call.get("name") or "",
                            # 回放给端点的 arguments 必须是合法 JSON：模型偶尔会吐出截断/非法 JSON，
                            # 原样回放会被中转站以 422 拒绝，整轮就没有回复了。
                            "arguments": _safe_arguments(call.get("arguments")),
                        },
                    }
                    for index, call in enumerate(calls)
                ],
            })
            for index, call in enumerate(calls):
                _check_cancelled()
                call_id = call.get("id") or f"call_{round_index}_{index}"
                name = call.get("name")
                label = ""
                if name == "web_search" and use_search:
                    argument = parse_argument(call.get("arguments"), "query")
                    queries.append(argument)
                    label = argument
                    runner: Callable[[], str] = lambda arg=argument: executor(arg)
                elif name == "fetch_url" and fetch_executor is not None:
                    argument = parse_argument(call.get("arguments"), "url")
                    fetched.append(argument)
                    label = argument
                    runner = lambda arg=argument: fetch_executor(arg)
                elif name == "get_exchange_rate" and exchange_rate_executor is not None:
                    base = parse_argument(call.get("arguments"), "base").upper()
                    target = parse_argument(call.get("arguments"), "target").upper()
                    label = f"{base}->{target}"
                    fetched.append(f"exchange_rate:{label}")
                    runner = lambda b=base, t=target: exchange_rate_executor(b, t)
                elif name == "get_weather" and weather_executor is not None:
                    city = parse_argument(call.get("arguments"), "city")
                    label = city
                    fetched.append(f"weather:{city}")
                    runner = lambda c=city: weather_executor(c)
                elif name == "get_stock_quote":
                    symbol = parse_argument(call.get("arguments"), "symbol")
                    label = symbol
                    fetched.append(f"stock:{symbol}")
                    runner = lambda s=symbol: default_stock_executor(s)
                elif name == "get_news":
                    query = parse_argument(call.get("arguments"), "query")
                    label = query
                    fetched.append(f"news:{query}")
                    runner = lambda q=query: default_news_executor(q)
                elif name == "search_encyclopedia":
                    keyword = parse_argument(call.get("arguments"), "keyword")
                    label = keyword
                    fetched.append(f"encyclopedia:{keyword}")
                    runner = lambda k=keyword: default_encyclopedia_executor(k)
                else:
                    messages.append({
                        "role": "tool", "tool_call_id": call_id, "content": "不支持的工具，本轮忽略。",
                    })
                    continue
                logger.info("tool_search: %s(%s)", name, label)
                try:
                    payload = runner()
                except Exception as exc:  # 执行器失败必须可读，绝不能让模型以为搜到了
                    logger.warning("%s executor failed (%s)", name, type(exc).__name__)
                    payload = "工具执行失败，本轮无法获取该数据，请如实告知用户。"
                messages.append({
                    "role": "tool",
                    "tool_call_id": call_id,
                    "content": (payload or "（无结果）")[:MAX_RESULT_CHARS],
                })

        # 轮数用尽：再问一次且不再给工具，强制模型定稿（端点偶发拒绝时重试一次）。
        _check_cancelled()
        try:
            text, _ = complete(messages)
        except Exception as exc:
            if not _is_tool_protocol_error(exc):
                raise
            _check_cancelled()
            logger.warning("tool-search final call failed (%s); retrying once", type(exc).__name__)
            text, _ = complete(messages)
        return ToolSearchResult(
            text=text or "", used=bool(queries or fetched), supported=True,
            queries=tuple(queries), fetched=tuple(fetched),
        )
    except Exception as exc:
        if not _is_tool_protocol_error(exc):
            raise
        # 工具链路仅在 400/422 协议不兼容时退回普通 chat，避免整轮静默丢失。
        logger.warning("tool-calling path failed (%s); falling back to plain chat", type(exc).__name__)
        reply = client.chat(
            system_instruction=system_instruction, history=history, user_text=user_text,
        )
        return ToolSearchResult(
            text=reply, used=False, supported=False,
            queries=tuple(queries), fetched=tuple(fetched),
        )


def _http_post_json(
    url: str, payload: dict[str, Any], headers: dict[str, str], *, timeout_seconds: float,
) -> dict[str, Any]:
    """POST JSON 并解析 JSON 响应；任何失败都抛异常，由调用方转成可读说明。"""
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", **headers},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=timeout_seconds) as response:  # noqa: S310
        raw = response.read(MAX_RESULT_CHARS * 8)
    data = json.loads(raw.decode("utf-8", errors="replace"))
    return data if isinstance(data, dict) else {}


def _format_results(items: list[tuple[str, str, str]]) -> str:
    lines: list[str] = []
    for index, (title, url, snippet) in enumerate(items[:MAX_RESULTS], start=1):
        lines.append(f"{index}. {title}\n   {url}\n   {snippet}".rstrip())
    return "\n".join(lines)[:MAX_RESULT_CHARS]


def _serper(query: str, api_key: str, *, timeout_seconds: float) -> str:
    data = _http_post_json(
        "https://google.serper.dev/search",
        {"q": query, "num": MAX_RESULTS},
        {"X-API-KEY": api_key},
        timeout_seconds=timeout_seconds,
    )
    items: list[tuple[str, str, str]] = []
    for entry in data.get("organic") or []:
        if not isinstance(entry, dict):
            continue
        items.append((
            str(entry.get("title") or "").strip(),
            str(entry.get("link") or "").strip(),
            str(entry.get("snippet") or "").strip(),
        ))
    box = data.get("answerBox")
    if isinstance(box, dict) and (box.get("answer") or box.get("snippet")):
        items.insert(0, (
            str(box.get("title") or "直接答案").strip(),
            str(box.get("link") or "").strip(),
            str(box.get("answer") or box.get("snippet") or "").strip(),
        ))
    return _format_results(items)


def _tavily(query: str, api_key: str, *, timeout_seconds: float) -> str:
    data = _http_post_json(
        "https://api.tavily.com/search",
        {"api_key": api_key, "query": query, "max_results": MAX_RESULTS},
        {},
        timeout_seconds=timeout_seconds,
    )
    items: list[tuple[str, str, str]] = []
    for entry in data.get("results") or []:
        if not isinstance(entry, dict):
            continue
        items.append((
            str(entry.get("title") or "").strip(),
            str(entry.get("url") or "").strip(),
            str(entry.get("content") or "").strip(),
        ))
    return _format_results(items)


def default_search_executor(query: str, *, timeout_seconds: float = 20.0) -> str:
    """默认执行器：按环境变量选搜索服务；没配就回一句可读说明（**绝不喂垃圾结果**）。

    * ``COMPANION_SEARCH_PROVIDER=serper|tavily`` + ``COMPANION_SEARCH_API_KEY=<key>``

    实测（2026-12-22）：无凭据抓搜索结果页不可靠——DuckDuckGo（html/lite/api）、Brave、
    Mojeek、SearXNG、Startpage 全部返回空或人机验证；Bing 能返回正文但结果被降级成无关内容。
    与其把这种内容回灌给模型导致它照着编造，不如明确告知「本轮无实时数据」。
    """
    if not query.strip():
        return "（搜索关键词为空，未执行搜索）"
    provider = os.environ.get("COMPANION_SEARCH_PROVIDER", "").strip().lower()
    api_key = os.environ.get("COMPANION_SEARCH_API_KEY", "").strip()
    runner = {"serper": _serper, "tavily": _tavily}.get(provider)
    if runner is None or not api_key:
        return UNAVAILABLE_NOTE
    try:
        body = runner(query, api_key, timeout_seconds=timeout_seconds)
    except Exception as exc:  # 搜索服务失败必须可读，绝不能让模型以为搜到了
        logger.warning("web_search provider %s failed (%s)", provider, type(exc).__name__)
        return "搜索服务调用失败，本轮无法获取实时数据，请如实告知用户。"
    if not body.strip():
        return "搜索未返回可用结果，本轮无法获取实时数据，请如实告知用户。"
    return body.strip()[:MAX_RESULT_CHARS]


def parse_query(arguments: Any) -> str:
    """兼容旧名：取 ``query``。"""
    return parse_argument(arguments, "query")


def _http_get_json(url: str, *, timeout_seconds: float) -> dict[str, Any]:
    request = urllib.request.Request(
        url, headers={"User-Agent": "CompanionCore/1.0 (+read-only)"}, method="GET",
    )
    with urllib.request.urlopen(request, timeout=timeout_seconds) as response:  # noqa: S310
        raw = response.read(MAX_RESULT_CHARS * 8)
    data = json.loads(raw.decode("utf-8", errors="replace"))
    return data if isinstance(data, dict) else {}


def default_exchange_rate_executor(base: str, target: str, *, timeout_seconds: float = 10.0) -> str:
    """零凭据实时汇率查询：主源 ``api.frankfurter.app``，失败回退 ``open.er-api.com``。"""
    src = (base or "").strip().upper()
    dst = (target or "").strip().upper()
    if len(src) != 3 or len(dst) != 3 or not src.isalpha() or not dst.isalpha():
        return "货币代码格式无效（需三位 ISO 代码，如 GBP、CNY、USD）。"
    if src == dst:
        return f"1 {src} = 1.0 {dst}"
    try:
        url = (
            "https://api.frankfurter.app/latest"
            f"?from={urllib.parse.quote(src)}&to={urllib.parse.quote(dst)}"
        )
        data = _http_get_json(url, timeout_seconds=timeout_seconds)
        rate = (data.get("rates") or {}).get(dst)
        if rate is not None:
            date = str(data.get("date") or "").strip()
            return f"1 {src} = {rate} {dst}（日期：{date or '最新'}，来源：api.frankfurter.app）"
    except Exception as exc:
        logger.warning("frankfurter exchange rate failed (%s)", type(exc).__name__)
    try:
        url = f"https://open.er-api.com/v6/latest/{urllib.parse.quote(src)}"
        data = _http_get_json(url, timeout_seconds=timeout_seconds)
        rate = (data.get("rates") or {}).get(dst)
        if rate is not None:
            updated = str(data.get("time_last_update_utc") or "").strip()
            return f"1 {src} = {rate} {dst}（更新：{updated or '最新'}，来源：open.er-api.com）"
    except Exception as exc:
        logger.warning("er-api exchange rate failed (%s)", type(exc).__name__)
    return f"无法获取 {src}->{dst} 的实时汇率，请如实告知用户。"


def default_weather_executor(city: str, *, timeout_seconds: float = 10.0) -> str:
    """零凭据实时天气查询：Open-Meteo Geocoding + Forecast（纯 JSON）。"""
    name = (city or "").strip()
    if not name:
        return "（城市名为空，未执行查询）"
    try:
        geo_url = (
            "https://geocoding-api.open-meteo.com/v1/search"
            f"?name={urllib.parse.quote(name)}&count=1&language=zh&format=json"
        )
        geo = _http_get_json(geo_url, timeout_seconds=timeout_seconds)
        results = geo.get("results") or []
        if not results or not isinstance(results[0], dict):
            return f"未找到城市「{name}」的地理坐标，请尝试更常见的城市名或英文名。"
        loc = results[0]
        lat = loc.get("latitude")
        lon = loc.get("longitude")
        if lat is None or lon is None:
            return f"城市「{name}」坐标缺失，无法查询天气。"
        wx_url = (
            "https://api.open-meteo.com/v1/forecast"
            f"?latitude={lat}&longitude={lon}"
            "&current=temperature_2m,apparent_temperature,relative_humidity_2m,weather_code,wind_speed_10m"
            "&timezone=auto"
        )
        wx = _http_get_json(wx_url, timeout_seconds=timeout_seconds)
        cur = wx.get("current") or {}
        if not isinstance(cur, dict) or not cur:
            return f"未获取到「{name}」的当前天气数据。"
        code = cur.get("weather_code")
        desc = _WMO_WEATHER_CODES.get(int(code), f"代码 {code}") if isinstance(code, (int, float)) else "未知"
        display_name = " · ".join(
            str(part).strip() for part in (loc.get("name"), loc.get("country")) if part
        ) or name
        return (
            f"城市：{display_name}\n"
            f"天气：{desc}\n"
            f"温度：{cur.get('temperature_2m')}°C（体感 {cur.get('apparent_temperature')}°C）\n"
            f"湿度：{cur.get('relative_humidity_2m')}%\n"
            f"风速：{cur.get('wind_speed_10m')} km/h\n"
            f"时间：{cur.get('time') or '最新'}（来源：open-meteo.com）"
        )
    except Exception as exc:
        logger.warning("open-meteo weather failed (%s)", type(exc).__name__)
        return f"查询「{name}」实时天气失败，请如实告知用户。"


def default_fetch_executor(url: str, *, timeout_seconds: float = 20.0) -> str:
    """默认 ``fetch_url`` 执行器：走引擎受控只读抓取（零凭据、零新依赖）。

    复用 :func:`app.net_explore.fetch_url_body`——内网 / 环回 / 链路本地主机一律拦截、
    重定向受限、正文由引擎自己抽取；抓不到就回一句可读说明，让模型如实告知用户。
    """
    if not url.strip():
        return "（网址为空，未执行抓取）"
    from app.net_explore import fetch_url_body

    try:
        body = fetch_url_body(url, timeout_seconds=timeout_seconds)
    except Exception as exc:  # fetch_url_body 本身不抛，这里只兜底
        logger.warning("fetch_url failed (%s)", type(exc).__name__)
        return "抓取失败，本轮无法获取该页面内容，请如实告知用户。"
    if not body or not body.strip():
        return "抓取失败或目标不可读（可能是内网 / 本机地址、非 HTTP(S) 或被拦截），本轮无法获取该页面内容，请如实告知用户。"
    return body.strip()[:MAX_RESULT_CHARS]
