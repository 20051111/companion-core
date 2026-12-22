"""领域联网工具（股票 / 新闻 / 百科）单测：零真实网络，全部 monkeypatch ``_http_get``。"""

from __future__ import annotations

import json

import pytest

from app import web_tools


def test_tool_definitions_are_plain_function_tools():
    names = {tool["function"]["name"] for tool in web_tools.EXTRA_TOOLS}
    assert names == {"get_stock_quote", "get_news", "search_encyclopedia"}
    for tool in web_tools.EXTRA_TOOLS:
        assert tool["type"] == "function"
        assert tool["function"]["parameters"]["required"]


def test_stock_executor_formats_price_and_change(monkeypatch):
    payload = {
        "chart": {"result": [{
            "meta": {
                "symbol": "AAPL", "exchangeName": "NMS", "currency": "USD",
                "regularMarketPrice": 342.01, "chartPreviousClose": 337.76,
            },
        }]},
    }
    monkeypatch.setattr(web_tools, "_http_get", lambda url, **kw: json.dumps(payload).encode())
    out = web_tools.default_stock_executor("aapl")
    assert "AAPL" in out and "342.01" in out and "+1.26%" in out and "USD" in out


def test_stock_executor_reports_missing_symbol(monkeypatch):
    monkeypatch.setattr(web_tools, "_http_get", lambda url, **kw: json.dumps({"chart": {"result": []}}).encode())
    assert "未找到股票" in web_tools.default_stock_executor("NOPE")
    assert "股票代码为空" in web_tools.default_stock_executor("  ")


def test_news_executor_parses_rss_items(monkeypatch):
    rss = (
        '<?xml version="1.0"?><rss><channel>'
        "<item><title>标题一</title><link>https://a</link><pubDate>Tue, 22 Dec 2026 11:21:00 GMT</pubDate></item>"
        "<item><title>标题二</title><link>https://b</link></item>"
        "</channel></rss>"
    )
    monkeypatch.setattr(web_tools, "_http_get", lambda url, **kw: rss.encode())
    out = web_tools.default_news_executor("英镑")
    assert "1. 标题一" in out and "https://a" in out and "标题二" in out
    assert "关键词为空" in web_tools.default_news_executor("")


def test_news_executor_reports_broken_feed(monkeypatch):
    monkeypatch.setattr(web_tools, "_http_get", lambda url, **kw: b"not xml")
    assert "无法获取新闻列表" in web_tools.default_news_executor("x")


def test_encyclopedia_executor_returns_abstract(monkeypatch):
    payload = {"key": "光合作用", "abstract": "绿色植物利用光能的过程", "url": "http://baike/1"}
    monkeypatch.setattr(web_tools, "_http_get", lambda url, **kw: json.dumps(payload).encode())
    out = web_tools.default_encyclopedia_executor("光合作用")
    assert "光合作用" in out and "绿色植物利用光能的过程" in out and "baike.baidu.com" in out


def test_encyclopedia_executor_reports_empty(monkeypatch):
    monkeypatch.setattr(web_tools, "_http_get", lambda url, **kw: json.dumps({}).encode())
    assert "未找到词条" in web_tools.default_encyclopedia_executor("不存在")
    assert "词条名为空" in web_tools.default_encyclopedia_executor(" ")


def test_executors_never_raise_on_transport_failure(monkeypatch):
    def boom(url, **kwargs):
        raise RuntimeError("network down")

    monkeypatch.setattr(web_tools, "_http_get", boom)
    assert "无法获取" in web_tools.default_stock_executor("AAPL")
    assert "无法获取" in web_tools.default_news_executor("x")
    assert "无法获取" in web_tools.default_encyclopedia_executor("x")
