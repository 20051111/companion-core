"""C6c BYOK HostSearchClient, rich HTML/video JSON-LD extraction, and link_reader metadata exposure."""

from __future__ import annotations

import json
from concurrent.futures import Future
from types import ModuleType, SimpleNamespace

from app import mod_host, net_explore as net
from app.config import AsyncWorkerCfg, ModBackendCfg, ModHostCfg
from app.mod_host import ModHost
from mods.link_reader.runtime import Runtime


class _FakeResponse:
    def __init__(self, body: bytes, *, status: int = 200, content_type: str = "text/html; charset=utf-8") -> None:
        self.status = status
        self._body = body
        self.headers = SimpleNamespace(
            get=lambda k, default=None: content_type if k.lower() == "content-type" else default,
            get_content_charset=lambda: "utf-8",
        )

    def read(self, n: int = -1) -> bytes:
        return self._body if n < 0 else self._body[:n]

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _public_resolver(host, port, type=None):
    return [(2, 1, 6, "", ("93.184.216.34", 0))]


def test_rich_html_extracts_title_meta_and_video_jsonld():
    html_doc = """
    <html>
      <head>
        <title>演示视频标题 - VideoSite</title>
        <meta property="og:description" content="一段关于猫猫的科普简介" />
        <script type="application/ld+json">
          {"@type": "VideoObject", "name": "演示视频标题", "transcript": "第一句字幕内容：猫咪喜欢纸箱。"}
        </script>
      </head>
      <body><main><p>页面正文说明。</p></main></body>
    </html>
    """.encode("utf-8")
    opener = SimpleNamespace(open=lambda req, timeout=None: _FakeResponse(html_doc))
    info = net.fetch_url_metadata(
        "https://video.example/watch?v=1",
        resolver=_public_resolver,
        opener=opener,
    )
    assert info["title"] == "演示视频标题 - VideoSite"
    assert "猫猫的科普简介" in info["summary"]
    assert "猫咪喜欢纸箱" in info["body"]
    assert "页面正文说明" in info["body"]


def test_host_search_client_returns_normalized_url_summary():
    html_doc = b"<html><head><title>Article Title</title><meta name='description' content='Short summary here'></head><body><p>Body text</p></body></html>"
    opener = SimpleNamespace(open=lambda req, timeout=None: _FakeResponse(html_doc))
    client = net.HostSearchClient(resolver=_public_resolver, opener=opener)
    prompt = net.build_net_explore_prompt("提取该网页要点：https://example.org/post", mode="search")
    raw = client.chat(
        system_instruction=prompt.system_instruction,
        history=[],
        user_text=prompt.user_text,
    )
    parsed = json.loads(raw)
    items = parsed[net.NET_EXPLORE_RESULT_KEY]
    assert len(items) == 1
    assert items[0]["title"] == "Article Title"
    assert items[0]["summary"] == "Short summary here"
    assert items[0]["url"] == "https://example.org/post"


def test_mod_host_explicit_openai_byok_supports_url_body_and_search(tmp_path, monkeypatch):
    directory = tmp_path / ModHostCfg().config_dir
    directory.mkdir(parents=True)
    mod = ModuleType("mods.demo")
    (directory / "demo.yaml").write_text("enabled: true\nmodule: mods.demo\nnetwork: true\n", encoding="utf-8")
    monkeypatch.setattr(mod_host, "_import_mod", lambda root, decl: mod)

    cfg = SimpleNamespace(
        mod_host=ModHostCfg(enabled=True, gate_enabled=True, inject_enabled=True, url_body_enabled=True),
        async_worker=AsyncWorkerCfg(mod_jobs_enabled=True),
        purify_backend=SimpleNamespace(kind="openai", command="agy", workdir=str(tmp_path / "agy"),
                                       timeout_seconds=120, print_timeout="5m"),
        mod_backend=ModBackendCfg(kind="openai"),
        models=SimpleNamespace(fast_worker_a="", fast_worker_a_effort="medium"),
    )
    host = ModHost(tmp_path, cfg)
    url_client = host.net_explore_client("demo", mode="url_body")
    search_client = host.net_explore_client("demo", mode="search")
    assert isinstance(url_client, net.UrlBodyClient)
    assert isinstance(search_client, net.HostSearchClient)


def test_link_reader_exposed_state_includes_sanitized_recent_links(tmp_path):
    future: Future = Future()
    runtime = Runtime(tmp_path, explore=lambda query, **kw: future, clock=lambda: 1765121400)
    runtime.on_turn_start(SimpleNamespace(text="看看 https://docs.example/guide?token=secret123", msg_ids=(1,), now=1765121400))
    future.set_result([{"title": "使用指南", "summary": "核心要点", "url": "https://docs.example/guide?token=secret123"}])
    state = runtime.exposed()
    assert state["ready"] is True
    assert len(state["recent_links"]) == 1
    link = state["recent_links"][0]
    assert link["host"] == "docs.example"
    assert link["title"] == "使用指南"
    assert link["summary"] == "核心要点"
    assert "secret123" not in link["url"]
