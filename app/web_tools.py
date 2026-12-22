"""主对话联网的**领域工具**（零凭据、纯 JSON / RSS）：股票行情、新闻、百科词条。

设计动机
--------
``fetch_url`` / ``web_search`` 是通用能力，但它们要求模型**自己知道该抓哪个网址**，
而且很多站点是 JS 渲染或反爬（实测 xe.com 抓不到、搜索引擎结果页基本被挡）。
这里把「高频领域 + 有官方免费接口」的三类查询固化成工具：一次请求、结构化结果、
省 token、失败可读——**通用联网能力仍然保留**，两者并存、互为兜底。

零行为变更保证
--------------
本模块只提供工具定义与执行器；是否挂给模型由 :mod:`app.tool_search` 决定。
执行器内部只用标准库，异常一律转成可读说明，绝不让模型以为查到了。
"""

from __future__ import annotations

import json
import logging
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ElementTree
from typing import Any

logger = logging.getLogger(__name__)

__all__ = [
    "STOCK_TOOL",
    "NEWS_TOOL",
    "ENCYCLOPEDIA_TOOL",
    "EXTRA_TOOLS",
    "MAX_ITEMS",
    "MAX_TEXT_CHARS",
    "default_stock_executor",
    "default_news_executor",
    "default_encyclopedia_executor",
]

MAX_ITEMS = 5
MAX_TEXT_CHARS = 3000
_UA = "CompanionCore/1.0 (+read-only)"
_TIMEOUT = 12.0

STOCK_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "get_stock_quote",
        "description": (
            "查询一只股票的最近行情（最新价、涨跌、前收盘、货币、交易所；零凭据公开 JSON 接口）。"
            "用户问股价、涨跌幅、某公司股票时优先直接调用。symbol 用 Yahoo 代码，如 AAPL、0700.HK、600519.SS。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "symbol": {"type": "string", "description": "股票代码，例如 AAPL、0700.HK、600519.SS"},
            },
            "required": ["symbol"],
        },
    },
}

NEWS_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "get_news",
        "description": (
            "按关键词检索最新新闻标题与链接（零凭据 RSS 接口）。"
            "用户问「最近有什么新闻」「某事的最新进展」时优先直接调用。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "新闻检索关键词"},
            },
            "required": ["query"],
        },
    },
}

ENCYCLOPEDIA_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "search_encyclopedia",
        "description": (
            "查询百科词条摘要（零凭据公开接口）。用户问「XX 是什么」「介绍一下 XX」"
            "这类概念性问题时优先直接调用，比抓网页更稳更省。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "keyword": {"type": "string", "description": "词条名称，例如 光合作用、量子力学"},
            },
            "required": ["keyword"],
        },
    },
}

#: 交给 :mod:`app.tool_search` 挂载的额外工具。
EXTRA_TOOLS: tuple[dict[str, Any], ...] = (STOCK_TOOL, NEWS_TOOL, ENCYCLOPEDIA_TOOL)


def _http_get(url: str, *, timeout_seconds: float = _TIMEOUT, limit: int = MAX_TEXT_CHARS * 8) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": _UA}, method="GET")
    with urllib.request.urlopen(request, timeout=timeout_seconds) as response:  # noqa: S310
        return response.read(limit)


def _get_json(url: str) -> dict[str, Any]:
    data = json.loads(_http_get(url).decode("utf-8", errors="replace"))
    return data if isinstance(data, dict) else {}


def _clip(text: str) -> str:
    return text.strip()[:MAX_TEXT_CHARS]


def default_stock_executor(symbol: str) -> str:
    """Yahoo Finance chart 接口：最新价 / 涨跌 / 前收盘 / 货币 / 交易所。"""
    code = (symbol or "").strip().upper()
    if not code:
        return "（股票代码为空，未执行查询）"
    url = (
        "https://query1.finance.yahoo.com/v8/finance/chart/"
        f"{urllib.parse.quote(code)}?interval=1d&range=1d"
    )
    try:
        data = _get_json(url)
    except Exception as exc:
        logger.warning("stock quote failed (%s)", type(exc).__name__)
        return f"无法获取 {code} 的行情数据，请如实告知用户。"
    results = (data.get("chart") or {}).get("result") or []
    if not results or not isinstance(results[0], dict):
        return f"未找到股票 {code} 的行情数据，请确认代码是否正确。"
    meta = results[0].get("meta") or {}
    price = meta.get("regularMarketPrice")
    if price is None:
        return f"未获取到 {code} 的最新价，请如实告知用户。"
    previous = meta.get("chartPreviousClose") or meta.get("previousClose")
    change = ""
    if isinstance(previous, (int, float)) and previous:
        delta = float(price) - float(previous)
        pct = delta / float(previous) * 100
        change = f"（涨跌 {delta:+.2f}，{pct:+.2f}%）"
    return _clip(
        f"股票：{meta.get('symbol') or code}（{meta.get('exchangeName') or '未知交易所'}）\n"
        f"最新价：{price} {meta.get('currency') or ''}{change}\n"
        f"前收盘：{previous if previous is not None else '未知'}\n"
        f"来源：query1.finance.yahoo.com"
    )


def default_news_executor(query: str) -> str:
    """Google News RSS：按关键词取最新若干条标题 + 链接 + 时间。"""
    keyword = (query or "").strip()
    if not keyword:
        return "（检索关键词为空，未执行查询）"
    url = (
        "https://news.google.com/rss/search?"
        + urllib.parse.urlencode({"q": keyword, "hl": "zh-CN", "gl": "CN", "ceid": "CN:zh-Hans"})
    )
    try:
        # RSS 整份可能上百 KB，截断会让 XML 解析失败；读完再由 MAX_ITEMS / MAX_TEXT_CHARS 收口。
        root = ElementTree.fromstring(_http_get(url, limit=1_048_576))
    except Exception as exc:
        logger.warning("news rss failed (%s)", type(exc).__name__)
        return "无法获取新闻列表，请如实告知用户。"
    items = root.findall("./channel/item")[:MAX_ITEMS]
    if not items:
        return f"未找到与「{keyword}」相关的新闻。"
    lines: list[str] = []
    for index, item in enumerate(items, start=1):
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        published = (item.findtext("pubDate") or "").strip()
        lines.append(f"{index}. {title}\n   {link}\n   时间：{published or '未知'}")
    return _clip("\n".join(lines) + "\n来源：news.google.com")


def default_encyclopedia_executor(keyword: str) -> str:
    """百度百科词条卡片接口：摘要 + 词条链接。"""
    word = (keyword or "").strip()
    if not word:
        return "（词条名为空，未执行查询）"
    url = (
        "https://baike.baidu.com/api/openapi/BaikeLemmaCardApi?"
        + urllib.parse.urlencode({"scope": "103", "format": "json", "appid": "379020", "bk_key": word})
    )
    try:
        data = _get_json(url)
    except Exception as exc:
        logger.warning("encyclopedia failed (%s)", type(exc).__name__)
        return "无法获取百科词条，请如实告知用户。"
    abstract = str(data.get("abstract") or "").strip()
    if not abstract:
        return f"未找到词条「{word}」的摘要，请尝试更常见的说法。"
    title = str(data.get("key") or word).strip()
    link = str(data.get("url") or "").strip()
    return _clip(f"词条：{title}\n摘要：{abstract}\n链接：{link or '（无）'}\n来源：baike.baidu.com")
