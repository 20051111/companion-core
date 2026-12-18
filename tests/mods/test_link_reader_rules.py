"""`link_reader` Stage 2 规则层离线单测（CC-11 规则总线注册口径）。

口径：
- 纯数据 / 纯函数断言，零 IO、零网络、零 LLM / embedding，不读写真实
  ``memory/`` · ``data/`` · ``modsdata/``；
- 重点覆盖：词表符合宿主硬上限、``is_own_rule`` 判定、追问顺延轮数、
  域名关键词归一化与裁剪、``rule_spec`` 可直接注册且不污染常量。
"""
from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace

import pytest

from mods.link_reader.rules import (
    DEFAULT_CARRY_TURNS,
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


@pytest.mark.parametrize("value", [0, 1, 2, 10])
def test_carry_turns_accepts_in_range_ints(value):
    assert carry_turns(SimpleNamespace(carry_turns=value)) == value


@pytest.mark.parametrize("bad", [None, -1, 11, 1.5, "2", True, False, [2], object()])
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
