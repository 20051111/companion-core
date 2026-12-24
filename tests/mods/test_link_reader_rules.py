"""`link_reader` Stage 2 规则层离线单测（CC-11 规则总线注册口径）。

口径：
- 纯函数与真实 RuleMatcher 回归，缓存隔离至 tmp_path，零网络、零 LLM / embedding，不读写真实
  ``memory/`` · ``data/`` · ``modsdata/``；
- 重点覆盖：词表符合宿主硬上限、``is_own_rule`` 判定、追问顺延轮数、
  域名关键词归一化与裁剪、``rule_spec`` 可直接注册且不污染常量。
"""
from __future__ import annotations

import ast
from concurrent.futures import Future
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.rule_matcher import RuleMatcher
from mods import link_reader
from mods.link_reader.runtime import Runtime
from mods.link_reader.rules import (
    DEFAULT_CARRY_TURNS,
    DOMAIN_RULE_ID,
    HOST_MAX_KEYWORD_CHARS,
    HOST_MAX_KEYWORD_LENGTH,
    HOST_MAX_KEYWORDS,
    RULE_IDS,
    URL_KEYWORDS,
    URL_RULE_ID,
    carry_turns,
    domain_keywords,
    is_own_rule,
    rule_spec,
)

MOD_DIR = Path(__file__).resolve().parents[2] / "mods" / "link_reader"


# --------------------------------------------------------------------------- 词表与规则 ID


def test_rule_ids_are_stable_and_unique():
    assert URL_RULE_ID == "link_reader_url"
    assert RULE_IDS == (URL_RULE_ID,)
    assert len(set(RULE_IDS)) == len(RULE_IDS)


def test_keyword_table_respects_host_limits():
    assert isinstance(URL_KEYWORDS, tuple)
    assert URL_KEYWORDS
    assert len(URL_KEYWORDS) <= HOST_MAX_KEYWORDS
    assert len(set(URL_KEYWORDS)) == len(URL_KEYWORDS)

    total = 0
    for word in URL_KEYWORDS:
        assert type(word) is str
        assert word and word.strip() == word
        assert not any(char.isspace() for char in word), "宿主拒绝空白项"
        assert len(word) <= HOST_MAX_KEYWORD_LENGTH
        total += len(word)
    assert total <= HOST_MAX_KEYWORD_CHARS

    assert "http://" in URL_KEYWORDS and "https://" in URL_KEYWORDS


def test_is_own_rule_only_accepts_own_string_ids():
    assert is_own_rule(URL_RULE_ID) is True
    assert DOMAIN_RULE_ID != URL_RULE_ID
    assert is_own_rule(DOMAIN_RULE_ID) is True
    for other in RULE_IDS:
        assert is_own_rule(other) is True


@pytest.mark.parametrize(
    "bad",
    [None, "", "weather_sense_rain", "link_reader_url ", "LINK_READER_URL", 123, 1.5,
     b"link_reader_url", ["link_reader_url"], object()],
)
def test_is_own_rule_rejects_everything_else(bad):
    assert is_own_rule(bad) is False


# --------------------------------------------------------------------------- 追问顺延轮数


@pytest.mark.parametrize("value", [2, 3])
def test_carry_turns_accepts_in_range_ints(value):
    assert carry_turns(SimpleNamespace(carry_turns=value)) == value


@pytest.mark.parametrize("bad", [None, -1, 0, 1, 4, 10, 11, 1.5, "2", True, False, [2], object()])
def test_carry_turns_falls_back_on_invalid_values(bad):
    assert carry_turns(SimpleNamespace(carry_turns=bad)) == DEFAULT_CARRY_TURNS


def test_carry_turns_defaults_when_attribute_missing():
    assert carry_turns(None) == DEFAULT_CARRY_TURNS
    assert carry_turns(SimpleNamespace()) == DEFAULT_CARRY_TURNS
    assert DEFAULT_CARRY_TURNS == 2


# --------------------------------------------------------------------------- 域名关键词


def test_domain_keywords_normalizes_and_dedupes():
    urls = [
        "https://Example.com/a",
        "http://example.com:8080/b?token=SECRET",
        "https://other.example/c",
    ]

    assert domain_keywords(urls) == ("example.com", "other.example")


def test_domain_keywords_accepts_list_and_strips_trailing_dot():
    assert domain_keywords(["https://Example.COM./x"]) == ("example.com",)


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/",
        "http://localhost/",
        "https://user:pass@example.com/",
        "ftp://example.com/",
        "https://example.com/" + "a" * 600,
        "",
        None,
        123,
        object(),
    ],
)
def test_domain_keywords_drops_invalid_entries(url):
    assert domain_keywords([url]) == ()


@pytest.mark.parametrize("bad", [None, "https://example.com/", 123, object(), {"a": 1}])
def test_domain_keywords_degrades_on_non_sequence(bad):
    assert domain_keywords(bad) == ()


def test_domain_keywords_respects_host_cap():
    urls = [f"https://h{index}.example/x" for index in range(HOST_MAX_KEYWORDS + 20)]

    words = domain_keywords(urls)

    assert len(words) == HOST_MAX_KEYWORDS
    assert len(set(words)) == len(words)
    assert all(type(word) is str and word for word in words)


# --------------------------------------------------------------------------- 注册规格


def test_rule_spec_shape_and_extra_keywords():
    params = SimpleNamespace(carry_turns=3)

    spec = rule_spec(params, ("Example.com", "example.com", "  ", 123, None))

    assert set(spec) == {"rule_id", "keywords", "carry_turns"}
    assert spec["rule_id"] == URL_RULE_ID
    assert spec["carry_turns"] == 3
    assert isinstance(spec["keywords"], tuple)
    assert spec["keywords"][: len(URL_KEYWORDS)] == URL_KEYWORDS
    assert spec["keywords"].count("Example.com") == 1
    assert "example.com" in spec["keywords"]
    assert len(spec["keywords"]) == len(URL_KEYWORDS) + 2


def test_rule_spec_caps_keywords_and_defaults_carry_turns():
    extra = [f"h{index}.example" for index in range(HOST_MAX_KEYWORDS + 50)]

    spec = rule_spec(None, extra)

    assert len(spec["keywords"]) == HOST_MAX_KEYWORDS
    assert spec["carry_turns"] == DEFAULT_CARRY_TURNS


@pytest.mark.parametrize("bad", [None, 123, "word", object()])
def test_rule_spec_ignores_invalid_extra_keywords(bad):
    assert rule_spec(SimpleNamespace(carry_turns=1), bad)["keywords"] == URL_KEYWORDS


def test_rule_spec_does_not_mutate_module_constant():
    before = tuple(URL_KEYWORDS)

    rule_spec(SimpleNamespace(carry_turns=1), ("x.example",))

    assert URL_KEYWORDS == before


@pytest.mark.parametrize("window", [2, 3])
def test_domain_refresh_preserves_real_url_window(tmp_path, monkeypatch, window):
    matcher = RuleMatcher()
    requests = []

    def explore(query, **kwargs):
        future = Future()
        requests.append(future)
        return future

    runtime = Runtime(tmp_path, SimpleNamespace(carry_turns=window), explore=explore)
    monkeypatch.setattr(link_reader, "_runtime", runtime)
    for attr in ("_rule_handle", "_registered_url_carry", "_registered_terms", "_last_turn_key"):
        monkeypatch.setattr(link_reader, attr, None)
    link_reader.bind_rules(SimpleNamespace(register=partial(matcher.register, link_reader.MOD_NAME)))

    def turn(number, text):
        current = SimpleNamespace(text=text, msg_ids=(number,), now=number)
        # 与宿主一致：先扫描并派发，再由 on_turn_start 发现新域名。
        hits = matcher.scan_turn(text)
        if hits:
            link_reader.on_rule_hits(current, hits)
        link_reader.on_turn_start(current)
        return hits, link_reader.dynamic_blocks(current)

    for index, domain in enumerate(("first.example", "second.example"), start=1):
        start = index * 10
        url = f"https://{domain}/article"
        hits, blocks = turn(start, url)
        assert [(hit.rule_id, hit.carried) for hit in hits] == [(URL_RULE_ID, False)]
        assert "尚未读取到该链接内容" in blocks[0]
        assert len(requests) == index
        title = f"离线摘录{index}"
        requests[-1].set_result([{"title": title, "summary": "测试摘要", "url": url}])
        assert [hit.rule_id for hit in matcher.preview(domain)] == [DOMAIN_RULE_ID]
        for offset in range(1, window + 1):
            hits, blocks = turn(start + offset, "那篇文章讲了什么？")
            assert [(hit.rule_id, hit.carried) for hit in hits] == [(URL_RULE_ID, True)]
            assert title in blocks[0]
        assert turn(start + window + 1, "换个话题") == ((), ())

    hits, blocks = turn(30, "second.example 的要点呢？")
    assert [(hit.rule_id, hit.carried) for hit in hits] == [(DOMAIN_RULE_ID, False)]
    assert blocks == (), "明确询问要点也不能绕过期限"
    hits, blocks = turn(31, "继续")
    assert [(hit.rule_id, hit.carried) for hit in hits] == [(DOMAIN_RULE_ID, True)]
    assert blocks == (), "点名查缓存不能续期自动摘录"
    hits, blocks = turn(32, "first.example 的摘要是什么？")
    assert [(hit.rule_id, hit.carried) for hit in hits] == [(DOMAIN_RULE_ID, False)]
    assert blocks == ()
    assert len(requests) == 2

    # 连续提交两条链接，让两个独立的追问窗口重叠。
    for number, domain in enumerate(("first.example", "second.example"), start=33):
        url = f"https://{domain}/new"
        _, (placeholder,) = turn(number, url)
        assert "尚未读取到该链接内容" in placeholder
        requests[-1].set_result([{"title": f"离线摘录{number - 32}", "url": url}])
    hits, blocks = turn(35, "first.example 的摘要是什么？")
    assert any(h.rule_id == DOMAIN_RULE_ID and not h.carried for h in hits)
    assert "离线摘录1" in blocks[0] and "离线摘录2" not in blocks[0]
    hits, blocks = turn(36, "second.example 的要点呢？")
    assert any(h.rule_id == DOMAIN_RULE_ID and not h.carried for h in hits)
    assert "离线摘录2" in blocks[0] and "离线摘录1" not in blocks[0]
    assert len(requests) == 4

    # 窗口重叠期间：仅点名另一域名但未明确询问摘录，不应注入任一方摘录。
    for number, domain in enumerate(("first.example", "second.example"), start=40):
        url = f"https://{domain}/overlap"
        _, (placeholder,) = turn(number, url)
        assert "尚未读取到该链接内容" in placeholder
        requests[-1].set_result([{"title": f"重叠摘录{number - 39}", "url": url}])
    hits, blocks = turn(42, "我顺便提一下 first.example")
    assert any(h.rule_id == DOMAIN_RULE_ID and not h.carried for h in hits)
    assert blocks == ()


# --------------------------------------------------------------------------- 源码纪律


def test_rules_module_is_pure_and_host_free():
    source = (MOD_DIR / "rules.py").read_text(encoding="utf-8")
    tree = ast.parse(source, filename="rules.py")

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0] not in {
                    "app", "mods", "re", "logging", "os", "pathlib", "socket", "urllib.request",
                }, alias.name
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            assert node.module.split(".")[0] not in {
                "app", "mods", "re", "logging", "os", "pathlib", "socket", "urllib.request",
            }, node.module

    assert "re.compile" not in source
    assert "open(" not in source
