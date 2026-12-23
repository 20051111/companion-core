"""K-06 工具调用式联网（``app.tool_search``）单测：零真实网络 / 零真实模型。"""

from __future__ import annotations

import json

import pytest

from app import net_explore, tool_search
from app.tool_search import (
    FETCH_URL_TOOL,
    WEB_SEARCH_TOOL,
    default_search_executor,
    parse_query,
    run_tool_search,
)


class _FakeClient:
    """最小工具调用客户端：记录每次 ``complete`` 的入参，按脚本返回结果。"""

    def __init__(self, script):
        self._script = list(script)
        self.calls: list[dict] = []

    def build_messages(self, *, system_instruction, history, user_text):
        return [
            {"role": "system", "content": system_instruction},
            *[{"role": m["role"], "content": m["text"]} for m in history],
            {"role": "user", "content": user_text},
        ]

    def complete(self, messages, *, tools=None):
        self.calls.append({"messages": [dict(m) for m in messages], "tools": tools})
        return self._script.pop(0)


class _NoToolClient:
    def __init__(self):
        self.chat_calls: list[dict] = []

    def chat(self, *, system_instruction, history, user_text):
        self.chat_calls.append(
            {"system_instruction": system_instruction, "history": history, "user_text": user_text}
        )
        return "plain reply"


def _tool_call(query: str, call_id: str = "call_1"):
    return {
        "id": call_id,
        "name": "web_search",
        "arguments": json.dumps({"query": query}, ensure_ascii=False),
    }


def test_tool_definition_is_a_plain_function_tool():
    assert WEB_SEARCH_TOOL["type"] == "function"
    function = WEB_SEARCH_TOOL["function"]
    assert function["name"] == "web_search"
    assert function["parameters"]["required"] == ["query"]


def test_parse_query_accepts_json_string_dict_and_garbage():
    assert parse_query('{"query": " 英镑 汇率 "}') == "英镑 汇率"
    assert parse_query({"query": "天气"}) == "天气"
    assert parse_query("not json") == ""
    assert parse_query("[]") == ""
    assert parse_query('{"query": 5}') == ""


def test_model_without_tool_call_returns_its_reply_untouched():
    client = _FakeClient([("直接回答", [])])
    result = run_tool_search(
        client,
        system_instruction="S", history=[], user_text="你好",
        executor=lambda query: pytest.fail("executor must not run"),
    )
    assert result.text == "直接回答"
    assert result.used is False and result.supported is True and result.queries == ()
    assert client.calls[0]["tools"] == [WEB_SEARCH_TOOL, FETCH_URL_TOOL, *tool_search.EXTRA_TOOLS]


def test_tool_call_executes_search_and_feeds_result_back():
    client = _FakeClient([
        ("", [_tool_call("英镑兑人民币汇率")]),
        ("今天约 9.31", []),
    ])
    seen: list[str] = []

    def executor(query: str) -> str:
        seen.append(query)
        return "1. 英镑兑人民币 9.31"

    result = run_tool_search(
        client,
        system_instruction="S", history=[{"role": "user", "text": "历史"}], user_text="汇率多少",
        executor=executor,
    )
    assert seen == ["英镑兑人民币汇率"]
    assert result.used is True and result.supported is True
    assert result.queries == ("英镑兑人民币汇率",)
    assert result.text == "今天约 9.31"

    # 第二轮请求必须带上 assistant 的 tool_calls 与对应的 tool 结果。
    second = client.calls[1]["messages"]
    assistant = next(m for m in second if m["role"] == "assistant")
    assert assistant["tool_calls"][0]["function"]["name"] == "web_search"
    tool_msg = next(m for m in second if m["role"] == "tool")
    assert tool_msg["tool_call_id"] == "call_1"
    assert "9.31" in tool_msg["content"]
    # 第二轮仍挂着工具（模型可能改用 fetch_url），不调工具即定稿。
    assert client.calls[1]["tools"] == [WEB_SEARCH_TOOL, FETCH_URL_TOOL, *tool_search.EXTRA_TOOLS]


def test_unknown_tool_is_ignored_with_a_readable_tool_message():
    client = _FakeClient([
        ("", [{"id": "c9", "name": "rm_rf", "arguments": "{}"}]),
        ("好的", []),
    ])
    result = run_tool_search(
        client, system_instruction="S", history=[], user_text="x",
        executor=lambda query: pytest.fail("executor must not run"),
    )
    assert result.used is False and result.queries == ()
    tool_msg = next(m for m in client.calls[1]["messages"] if m["role"] == "tool")
    assert "不支持的工具" in tool_msg["content"]


def test_executor_failure_never_looks_like_a_successful_search():
    client = _FakeClient([("", [_tool_call("汇率")]), ("查不到实时数据", [])])

    def boom(query: str) -> str:
        raise RuntimeError("network down")

    result = run_tool_search(
        client, system_instruction="S", history=[], user_text="x", executor=boom,
    )
    assert result.used is True
    tool_msg = next(m for m in client.calls[1]["messages"] if m["role"] == "tool")
    assert "工具执行失败" in tool_msg["content"]


def test_client_without_tool_support_falls_back_to_plain_chat():
    client = _NoToolClient()
    result = run_tool_search(
        client, system_instruction="S", history=[], user_text="x",
        executor=lambda query: pytest.fail("executor must not run"),
    )
    assert result.text == "plain reply"
    assert result.supported is False and result.used is False
    assert client.chat_calls[0]["user_text"] == "x"


def test_default_executor_without_provider_returns_readable_note(monkeypatch):
    monkeypatch.delenv("COMPANION_SEARCH_PROVIDER", raising=False)
    monkeypatch.delenv("COMPANION_SEARCH_API_KEY", raising=False)
    body = default_search_executor("英镑 汇率")
    assert "未配置通用搜索服务" in body and "不要凭记忆编造" in body
    assert "关键词为空" in default_search_executor("   ")


def test_default_executor_serper_formats_organic_results(monkeypatch):
    monkeypatch.setenv("COMPANION_SEARCH_PROVIDER", "serper")
    monkeypatch.setenv("COMPANION_SEARCH_API_KEY", "k")
    seen = {}

    def fake_post(url, payload, headers, *, timeout_seconds):
        seen["url"], seen["payload"], seen["headers"] = url, payload, headers
        return {"organic": [{"title": "英镑汇率", "link": "https://x", "snippet": "9.31"}]}

    monkeypatch.setattr(tool_search, "_http_post_json", fake_post)
    body = default_search_executor("英镑兑人民币")
    assert seen["url"] == "https://google.serper.dev/search"
    assert seen["headers"]["X-API-KEY"] == "k"
    assert "英镑汇率" in body and "9.31" in body


def test_default_executor_tavily_formats_results(monkeypatch):
    monkeypatch.setenv("COMPANION_SEARCH_PROVIDER", "tavily")
    monkeypatch.setenv("COMPANION_SEARCH_API_KEY", "k")
    monkeypatch.setattr(
        tool_search, "_http_post_json",
        lambda url, payload, headers, *, timeout_seconds: {
            "results": [{"title": "T", "url": "https://y", "content": "正文"}],
        },
    )
    body = default_search_executor("q")
    assert "T" in body and "正文" in body


def test_default_executor_provider_failure_is_readable(monkeypatch):
    monkeypatch.setenv("COMPANION_SEARCH_PROVIDER", "serper")
    monkeypatch.setenv("COMPANION_SEARCH_API_KEY", "k")

    def boom(*args, **kwargs):
        raise RuntimeError("network down")

    monkeypatch.setattr(tool_search, "_http_post_json", boom)
    assert "搜索服务调用失败" in default_search_executor("q")


def test_result_payload_is_truncated(monkeypatch):
    monkeypatch.setenv("COMPANION_SEARCH_PROVIDER", "serper")
    monkeypatch.setenv("COMPANION_SEARCH_API_KEY", "k")
    monkeypatch.setattr(
        tool_search, "_http_post_json",
        lambda url, payload, headers, *, timeout_seconds: {
            "organic": [{"title": "t", "link": "u", "snippet": "x" * 10000}],
        },
    )
    assert len(default_search_executor("q")) == tool_search.MAX_RESULT_CHARS


def test_fetch_url_tool_uses_the_guarded_fetch_executor():
    client = _FakeClient([
        ("", [{"id": "c1", "name": "fetch_url", "arguments": '{"url": "https://example.com/"}'}]),
        ("页面写着 Example Domain", []),
    ])
    seen: list[str] = []

    def fetch(url: str) -> str:
        seen.append(url)
        return "Example Domain"

    result = run_tool_search(
        client, system_instruction="S", history=[], user_text="看看这个页面",
        executor=lambda q: pytest.fail("search executor must not run"),
        fetch_executor=fetch,
    )
    assert seen == ["https://example.com/"]
    assert result.used is True and result.queries == ()
    assert result.text == "页面写着 Example Domain"
    tool_msg = next(m for m in client.calls[1]["messages"] if m["role"] == "tool")
    assert tool_msg["tool_call_id"] == "c1" and "Example Domain" in tool_msg["content"]


def test_default_fetch_executor_reads_public_page_and_blocks_private(monkeypatch):
    from app import net_explore

    monkeypatch.setattr(net_explore, "fetch_url_body", lambda url, **kw: "正文内容")
    assert "正文内容" in tool_search.default_fetch_executor("https://example.com/")

    monkeypatch.setattr(net_explore, "fetch_url_body", lambda url, **kw: "")
    assert "无法获取该页面内容" in tool_search.default_fetch_executor("http://127.0.0.1/")
    assert "网址为空" in tool_search.default_fetch_executor("   ")


def test_parse_argument_reads_named_field():
    assert tool_search.parse_argument('{"url": "https://x"}', "url") == "https://x"
    assert tool_search.parse_argument('{"query": "q"}', "url") == ""


def test_second_round_lets_the_model_switch_to_fetch_url():
    """搜索服务没配时，第一轮回执引导模型改用 fetch_url；第二轮必须仍挂着工具。"""
    client = _FakeClient([
        ("", [_tool_call("英镑汇率")]),
        ("", [{"id": "c2", "name": "fetch_url", "arguments": '{"url": "https://www.xe.com/"}'}]),
        ("XE 显示 9.31", []),
    ])
    fetched: list[str] = []
    result = run_tool_search(
        client, system_instruction="S", history=[], user_text="汇率多少",
        executor=lambda query: "未配置搜索服务，请改用 fetch_url 直接读取页面。",
        fetch_executor=lambda url: fetched.append(url) or "GBP/CNY 9.31",
    )
    assert fetched == ["https://www.xe.com/"]
    assert result.queries == ("英镑汇率",)
    assert result.fetched == ("https://www.xe.com/",)
    assert result.used is True and result.text == "XE 显示 9.31"
    assert len(client.calls) == 3


def test_round_budget_exhaustion_forces_a_final_answer():
    client = _FakeClient([
        ("", [_tool_call("q1")]),
        ("", [_tool_call("q2")]),
        ("最终答复", []),
    ])
    result = run_tool_search(
        client, system_instruction="S", history=[], user_text="x",
        executor=lambda query: "结果", max_rounds=2,
    )
    assert result.text == "最终答复"
    assert result.queries == ("q1", "q2")
    # 轮数用尽后的定稿请求不再挂工具。
    assert client.calls[-1]["tools"] is None


def test_unconfigured_search_omits_dead_web_search_tool(monkeypatch):
    monkeypatch.delenv("COMPANION_SEARCH_PROVIDER", raising=False)
    monkeypatch.delenv("COMPANION_SEARCH_API_KEY", raising=False)
    client = _FakeClient([("直接答复", [])])
    result = run_tool_search(
        client,
        system_instruction="S",
        history=[],
        user_text="你好",
        executor=default_search_executor,
        fetch_executor=tool_search.default_fetch_executor,
        exchange_rate_executor=lambda b, t: f"1 {b} = 8.5 {t}",
        weather_executor=lambda c: f"{c} 晴",
    )
    assert result.text == "直接答复"
    assert client.calls[0]["tools"] == [
        FETCH_URL_TOOL,
        tool_search.EXCHANGE_RATE_TOOL,
        tool_search.WEATHER_TOOL,
        *tool_search.EXTRA_TOOLS,
    ]


def test_exchange_rate_and_weather_tools_execute_directly():
    client = _FakeClient([
        ("", [
            {"id": "c1", "name": "get_exchange_rate", "arguments": '{"base":"gbp","target":"cny"}'},
            {"id": "c2", "name": "get_weather", "arguments": '{"city":"北京"}'},
        ]),
        ("1 GBP = 8.57 CNY，北京晴", []),
    ])
    result = run_tool_search(
        client,
        system_instruction="S",
        history=[],
        user_text="查汇率和天气",
        executor=default_search_executor,
        fetch_executor=tool_search.default_fetch_executor,
        exchange_rate_executor=lambda b, t: f"1 {b} = 8.57 {t}",
        weather_executor=lambda c: f"城市：{c} 天气：晴",
    )
    assert result.used is True
    assert result.fetched == ("exchange_rate:GBP->CNY", "weather:北京")
    assert result.text == "1 GBP = 8.57 CNY，北京晴"


def test_default_exchange_rate_executor_prefers_frankfurter_and_falls_back(monkeypatch):
    def fake_get(url, *, timeout_seconds):
        if "frankfurter" in url:
            return {"base": "GBP", "date": "2026-12-21", "rates": {"CNY": 8.5717}}
        raise AssertionError("should not hit fallback when primary succeeds")

    monkeypatch.setattr(tool_search, "_http_get_json", fake_get)
    body = tool_search.default_exchange_rate_executor("gbp", "cny")
    assert "8.5717" in body and "frankfurter" in body

    def fallback_get(url, *, timeout_seconds):
        if "frankfurter" in url:
            raise RuntimeError("down")
        return {"rates": {"CNY": 8.6}, "time_last_update_utc": "Mon"}

    monkeypatch.setattr(tool_search, "_http_get_json", fallback_get)
    body2 = tool_search.default_exchange_rate_executor("GBP", "CNY")
    assert "8.6" in body2 and "open.er-api.com" in body2


def test_default_weather_executor_formats_open_meteo(monkeypatch):
    def fake_get(url, *, timeout_seconds):
        if "geocoding-api" in url:
            return {"results": [{"name": "北京", "country": "中国", "latitude": 39.9, "longitude": 116.4}]}
        return {
            "current": {
                "time": "2026-12-22T17:00",
                "temperature_2m": 3.2,
                "apparent_temperature": 0.5,
                "relative_humidity_2m": 40,
                "weather_code": 0,
                "wind_speed_10m": 8.1,
            }
        }

    monkeypatch.setattr(tool_search, "_http_get_json", fake_get)
    body = tool_search.default_weather_executor("北京")
    assert "北京 · 中国" in body and "晴" in body and "3.2°C" in body


def test_replayed_arguments_are_always_valid_json():
    assert tool_search._safe_arguments('{"query": "x"}') == '{"query": "x"}'
    assert tool_search._safe_arguments("") == "{}"
    assert tool_search._safe_arguments("not json") == "{}"
    assert tool_search._safe_arguments('{"query": "截断') == "{}"
    assert tool_search._safe_arguments({"query": "x"}) == '{"query": "x"}'
    assert tool_search._safe_arguments(None) == "{}"


def test_tool_call_without_id_gets_a_synthesised_one():
    client = _FakeClient([
        ("", [{"id": "", "name": "web_search", "arguments": '{"query": "q"}'}]),
        ("定稿", []),
    ])
    run_tool_search(
        client, system_instruction="S", history=[], user_text="x",
        executor=lambda q: "结果",
    )
    assistant = next(m for m in client.calls[1]["messages"] if m["role"] == "assistant")
    assert assistant["tool_calls"][0]["id"].startswith("call_")
    tool_msg = next(m for m in client.calls[1]["messages"] if m["role"] == "tool")
    assert tool_msg["tool_call_id"] == assistant["tool_calls"][0]["id"]


def test_endpoint_failure_falls_back_to_plain_chat_instead_of_losing_the_turn():
    """实测 2026-12-23：中转站一次 422 让整轮没有回复；工具链路失败必须退回普通 chat。"""

    class _Boom:
        def build_messages(self, *, system_instruction, history, user_text):
            return [{"role": "user", "content": user_text}]

        def complete(self, messages, *, tools=None):
            raise RuntimeError("422 Unprocessable Entity")

        def chat(self, *, system_instruction, history, user_text):
            return "退回普通对话的回复"

    result = run_tool_search(
        _Boom(), system_instruction="S", history=[], user_text="x",
        executor=lambda q: "结果",
    )
    assert result.text == "退回普通对话的回复"
    assert result.supported is False and result.used is False
