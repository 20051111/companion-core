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

logger = logging.getLogger(__name__)

__all__ = [
    "WEB_SEARCH_TOOL",
    "FETCH_URL_TOOL",
    "MAX_RESULT_CHARS",
    "MAX_RESULTS",
    "UNAVAILABLE_NOTE",
    "ToolSearchResult",
    "SearchExecutor",
    "parse_query",
    "run_tool_search",
    "default_search_executor",
    "default_fetch_executor",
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

#: 回灌给模型的单次搜索结果字符上限（控制 token）。
MAX_RESULT_CHARS = 3000

#: 单次搜索返回的条数上限。
MAX_RESULTS = 5

#: 未配置搜索服务时回灌给模型的固定说明（宁可说没有，也不喂垃圾结果让模型编造）。
UNAVAILABLE_NOTE = (
    "未配置搜索服务（环境变量 COMPANION_SEARCH_PROVIDER / COMPANION_SEARCH_API_KEY）。"
    "请改用 fetch_url 直接读取**结构化或静态**的公开数据源——"
    "汇率类可试 https://api.frankfurter.app/latest?from=GBP&to=CNY 、"
    "https://open.er-api.com/v6/latest/GBP 或中国银行外汇牌价 https://www.boc.cn/sourcedb/whpj/ ；"
    "其它主题同理：优先 JSON API 或官网数据表，避开 JS 渲染页面。"
    "仍然拿不到就如实告知用户本轮无法获取实时数据，不要凭记忆编造。"
)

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


def run_tool_search(
    client: Any,
    *,
    system_instruction: str,
    history: list[dict],
    user_text: str,
    executor: SearchExecutor,
    fetch_executor: SearchExecutor | None = None,
    max_rounds: int = 3,
) -> ToolSearchResult:
    """挂 ``web_search`` + ``fetch_url`` 跑最多 ``max_rounds`` 轮；模型不调工具就原样返回它的回复。

    * ``web_search`` 走 ``executor``（需要搜索服务）；
    * ``fetch_url`` 走 ``fetch_executor``（缺省用引擎受控抓取，**零凭据**）。

    允许第二轮是必要的：搜索服务没配时，第一轮回执会引导模型「改用 fetch_url 直接读页面」，
    第二轮必须仍然挂着工具它才有机会照做。轮数用尽后再问一次（不带工具）强制定稿。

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

    tools = [WEB_SEARCH_TOOL, FETCH_URL_TOOL]
    messages = list(build(
        system_instruction=system_instruction, history=history, user_text=user_text,
    ))
    queries: list[str] = []
    fetched: list[str] = []
    text = ""
    for _ in range(max(1, int(max_rounds))):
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
                    "id": call.get("id") or "",
                    "type": "function",
                    "function": {
                        "name": call.get("name") or "", "arguments": call.get("arguments") or "",
                    },
                }
                for call in calls
            ],
        })
        for call in calls:
            call_id = call.get("id") or ""
            name = call.get("name")
            if name == "web_search":
                argument = parse_argument(call.get("arguments"), "query")
                queries.append(argument)
                runner: SearchExecutor | None = executor
            elif name == "fetch_url" and fetch_executor is not None:
                argument = parse_argument(call.get("arguments"), "url")
                fetched.append(argument)
                runner = fetch_executor
            else:
                messages.append({
                    "role": "tool", "tool_call_id": call_id, "content": "不支持的工具，本轮忽略。",
                })
                continue
            logger.info("tool_search: %s(%s)", name, argument)
            try:
                payload = runner(argument)
            except Exception as exc:  # 执行器失败必须可读，绝不能让模型以为搜到了
                logger.warning("%s executor failed (%s)", name, type(exc).__name__)
                payload = "工具执行失败，本轮无法获取该数据，请如实告知用户。"
            messages.append({
                "role": "tool",
                "tool_call_id": call_id,
                "content": (payload or "（无结果）")[:MAX_RESULT_CHARS],
            })

    # 轮数用尽：再问一次且不再给工具，强制模型定稿。
    text, _ = complete(messages)
    return ToolSearchResult(
        text=text or "", used=bool(queries or fetched), supported=True,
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
