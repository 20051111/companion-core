"""CC-11: the standalone pattern compiler behind the host rule bus.

Only the documented contract is asserted: ``compile_patterns(*, keywords=(),
regexes=())`` returns an object exposing ``matches(text) -> bool`` and
``first_match(text) -> str | None`` (the leftmost fragment actually hit in the
text, or ``None``), and rejects illegal input with ``ValueError``.  Every
rejection is decided while compiling, so no test ever executes a dangerous
expression or waits on a clock.
"""

import logging
import string

import pytest

from app.rule_patterns import compile_patterns


def assert_rejected(**kwargs):
    """Compile an illegal rule group and return the raised ``ValueError``."""
    with pytest.raises(ValueError) as excinfo:
        compile_patterns(**kwargs)
    return excinfo.value


# ---------------------------------------------------------------------------
# 字面词表：中文与元字符一律按字面匹配
# ---------------------------------------------------------------------------

LITERAL_CASES = (
    # (词表项, 绝不能命中的文本)
    ("天气", "晴天"),
    ("C++", "CC"),
    ("(剧场版)", "剧场版"),
    ("[未完]", "未完"),
    ("a.b", "axb"),
    ("a*b", "aaab"),
    ("a+b", "aab"),
    ("a?b", "ab"),
    ("a|b", "a"),
    ("a{2}", "aa"),
    ("{x}", "x"),
    ("$100", "100"),
    ("^锚", "锚"),
    ("50%", "50"),
    ("back\\slash", "backslash"),
    ("d\\d", "d5"),
    ("3.14", "3X14"),
    ("(a+)+", "aaa"),
    ("[a-z]+", "abc"),
)


@pytest.mark.parametrize("keyword,miss", LITERAL_CASES)
def test_keywords_are_matched_literally(keyword, miss):
    pattern = compile_patterns(keywords=(keyword,))
    assert pattern.matches(keyword) is True
    assert pattern.matches(f"前{keyword}后") is True
    assert pattern.matches(miss) is False


def test_overlapping_and_duplicated_keywords():
    pattern = compile_patterns(keywords=("天气", "天气预报", "气", "天气"))
    assert pattern.matches("今天天气预报") is True
    assert pattern.matches("气") is True
    assert pattern.matches("天") is False
    assert pattern.matches("预报") is False


def test_keywords_and_regexes_are_combined():
    pattern = compile_patterns(keywords=("天气", "C++"), regexes=("https?://", r"\d{4}"))
    for text in ("今天天气不错", "我写 C++", "见 https://example.com", "http://x", "2024"):
        assert pattern.matches(text) is True
    for text in ("晴天", "我写 C", "ftp://x", "abcd", ""):
        assert pattern.matches(text) is False


def test_matching_is_case_sensitive():
    pattern = compile_patterns(keywords=("Weather",), regexes=("HTTP",))
    assert pattern.matches("Weather") is True
    assert pattern.matches("weather") is False
    assert pattern.matches("HTTP") is True
    assert pattern.matches("http") is False


@pytest.mark.parametrize("container", [list, tuple, set, frozenset])
def test_documented_containers_are_accepted(container):
    pattern = compile_patterns(keywords=container(["天气", "C++"]), regexes=container(["https?://"]))
    assert pattern.matches("天气") is True
    assert pattern.matches("C++") is True
    assert pattern.matches("https://x") is True
    assert pattern.matches("晴天") is False


def test_compiled_pattern_is_reusable_and_stateless():
    pattern = compile_patterns(keywords=("天气",), regexes=(r"\d{2}",))
    for _ in range(3):
        assert pattern.matches("天气") is True
        assert pattern.matches("12") is True
        assert pattern.matches("晴") is False


@pytest.mark.parametrize(
    "kwargs",
    [
        {"keywords": ("天气",)},
        {"regexes": ("https?://",)},
        {"regexes": ("^早安$",)},
        {"regexes": ("a?b",)},
        {"keywords": ("C++",), "regexes": (r"\d{4}",)},
    ],
)
def test_no_valid_group_can_match_empty_text(kwargs):
    assert compile_patterns(**kwargs).matches("") is False


# ---------------------------------------------------------------------------
# 受限自定义正则：安全子集必须可用
# ---------------------------------------------------------------------------


def test_optional_scheme_regex():
    pattern = compile_patterns(regexes=("https?://",))
    assert pattern.matches("见 https://example.com") is True
    assert pattern.matches("http://x") is True
    assert pattern.matches("https:/x") is False
    assert pattern.matches("https//x") is False
    assert pattern.matches("ftp://x") is False


def test_character_class_with_range_and_repetition():
    pattern = compile_patterns(regexes=("[0-9]{2,4}年",))
    assert pattern.matches("2024年") is True
    assert pattern.matches("24年") is True
    assert pattern.matches("2年") is False
    assert pattern.matches("年") is False


def test_negated_character_class():
    pattern = compile_patterns(regexes=("[^0-9]{2}",))
    assert pattern.matches("ab") is True
    assert pattern.matches("a b") is True
    assert pattern.matches("12") is False
    assert pattern.matches("a1") is False


def test_anchors_are_honoured():
    both = compile_patterns(regexes=("^早安$",))
    assert both.matches("早安") is True
    assert both.matches("说早安") is False
    assert both.matches("早安呀") is False

    head = compile_patterns(regexes=("^早",))
    assert head.matches("早安") is True
    assert head.matches("安早") is False

    tail = compile_patterns(regexes=("安$",))
    assert tail.matches("早安") is True
    assert tail.matches("安早") is False


def test_finite_repetition():
    ranged = compile_patterns(regexes=("a{2,3}",))
    assert ranged.matches("aa") is True
    assert ranged.matches("aaa") is True
    assert ranged.matches("baab") is True
    assert ranged.matches("a") is False
    assert ranged.matches("b") is False

    exact = compile_patterns(regexes=("a{2}",))
    assert exact.matches("aa") is True
    assert exact.matches("a") is False


def test_escaped_metacharacter_is_literal():
    pattern = compile_patterns(regexes=(r"3\.14",))
    assert pattern.matches("3.14") is True
    assert pattern.matches("3X14") is False


def test_shorthand_classes():
    digits = compile_patterns(regexes=(r"\d{4}",))
    assert digits.matches("2024") is True
    assert digits.matches("abcd") is False

    words = compile_patterns(regexes=(r"\w{1,8}",))
    assert words.matches("abc") is True
    assert words.matches("---") is False

    spaces = compile_patterns(regexes=(r"\s",))
    assert spaces.matches("a b") is True
    assert spaces.matches("ab") is False

    negated = compile_patterns(regexes=(r"\D",))
    assert negated.matches("a") is True
    assert negated.matches("1") is False


def test_dot_matches_one_character_but_not_newline():
    pattern = compile_patterns(regexes=("a.c",))
    assert pattern.matches("abc") is True
    assert pattern.matches("a.c") is True
    assert pattern.matches("ac") is False
    assert pattern.matches("a\nc") is False


def test_optional_atom_still_requires_a_real_match():
    pattern = compile_patterns(regexes=("a?b",))
    assert pattern.matches("b") is True
    assert pattern.matches("ab") is True
    assert pattern.matches("c") is False
    assert pattern.matches("") is False


def test_documented_bounds_are_accepted():
    assert compile_patterns(regexes=("a{32}",)).matches("a" * 32) is True
    assert compile_patterns(regexes=("a{32}",)).matches("a" * 31) is False
    assert compile_patterns(regexes=("a{32}" * 8,)).matches("a" * 256) is True
    assert compile_patterns(regexes=("a{1,8}b{1,8}",)).matches("ab") is True
    assert compile_patterns(keywords=("x" * 256,)).matches("x" * 256) is True
    assert compile_patterns(keywords=tuple(f"k{i}" for i in range(256))).matches("k255") is True
    letters = (string.ascii_lowercase + string.digits)[:32]
    assert compile_patterns(regexes=tuple(letters)).matches("q") is True


# ---------------------------------------------------------------------------
# 非法正则：编译期一律拒绝，绝不执行
# ---------------------------------------------------------------------------

ILLEGAL_REGEXES = (
    # 语法错误 / 未闭合
    "(", ")", "[", "]", "a|b", "a{", "a{1,2", "a{2,1}", "a{1,2}{3}", "a{b", "}", "{", "{1}",
    "\\", "a\\",
    # 反向引用与不受支持的转义
    "\\1", "(a)\\1", "\\g<1>", "\\b", "\\n", "\\x41",
    # 分组与环视
    "(a)", "(?:a)", "(?=a)", "(?!a)", "(?<=a)", "(?<!a)",
    # 嵌套 / 歧义回溯
    "(a+)+", "(a|aa)+", "(x*)*", "(a*)*", ".*.*", "a**", "a+", "a*",
    "a{1,32}b{1,32}", "a{1,9}b{1,8}", "a{32}" * 9,
    # 空匹配
    "a?", "a{0}", "a{0,0}", "a{0,3}", "^", "$", "^$",
    # 锚点位置非法
    "a^b", "a$b",
    # 字符类畸形
    "[z-a]", "[]", "[a", "[[a]]", "[a-",
    # 重复次数越界
    "a{33}", "a{1,33}", "a{1,100}", "a{1000}",
    "*", "+", "?", "|",
)


@pytest.mark.parametrize("source", ILLEGAL_REGEXES)
def test_illegal_regex_is_rejected_at_compile_time(source):
    assert_rejected(regexes=(source,))


def test_one_bad_item_rejects_the_whole_group():
    assert_rejected(keywords=("天气", "C++"), regexes=("https?://", "(a+)+"))


# ---------------------------------------------------------------------------
# 畸形输入形态
# ---------------------------------------------------------------------------


def test_empty_rule_set_is_rejected():
    assert_rejected()
    assert_rejected(keywords=(), regexes=())
    assert_rejected(keywords=[], regexes=[])


@pytest.mark.parametrize(
    "keywords",
    ["天气", None, 123, {"天气": 1}, iter(["天气"]), b"\xe5\xa4\xa9"],
)
def test_container_must_be_a_documented_sequence(keywords):
    assert_rejected(keywords=keywords)


@pytest.mark.parametrize("item", [None, 1, 1.5, b"x", ["天气"], ("天气",), {"a": 1}])
def test_items_must_be_strings(item):
    assert_rejected(keywords=("天气", item))
    assert_rejected(regexes=("a", item))


@pytest.mark.parametrize("blank", ["", " ", "   ", "\t", "\n", " \t\n "])
def test_blank_items_are_rejected(blank):
    assert_rejected(keywords=(blank,))
    assert_rejected(keywords=("天气", blank))
    assert_rejected(regexes=(blank,))


def test_item_length_limits():
    keyword = compile_patterns(keywords=("x" * 256,))
    assert keyword.matches("x" * 256) is True
    assert keyword.matches("x") is False
    assert_rejected(keywords=("x" * 257,))

    regex = compile_patterns(regexes=("a" * 256,))
    assert regex.matches("a" * 256) is True
    assert regex.matches("aaa") is False
    assert_rejected(regexes=("a" * 257,))


def test_item_count_limits():
    assert compile_patterns(keywords=tuple(f"k{i}" for i in range(256))).matches("k0") is True
    assert_rejected(keywords=tuple(f"k{i}" for i in range(257)))
    letters = string.ascii_lowercase + string.digits
    assert compile_patterns(regexes=tuple(letters[:32])).matches("a") is True
    assert_rejected(regexes=tuple(letters[:33]))


def test_total_size_budget():
    pattern = compile_patterns(keywords=("x" * 256,) * 32)
    assert pattern.matches("x" * 256) is True
    assert pattern.matches("x") is False
    assert_rejected(keywords=("x" * 256,) * 33)


def test_regex_cost_budget():
    # 字符类按源码长度加权：同一词表在 {1,2} 下便宜，在 {1,32} 下超出整组预算。
    cheap = "[" + "a" * 100 + "]{1,2}"
    heavy = "[" + "a" * 100 + "]{1,32}"
    assert compile_patterns(regexes=(cheap,)).matches("aa") is True
    assert_rejected(regexes=(heavy,))


@pytest.mark.parametrize("text", [None, 1, 1.5, b"x", ["天气"], ("天气",), {"a": 1}])
def test_matches_requires_a_string(text):
    pattern = compile_patterns(keywords=("天气",))
    with pytest.raises(ValueError):
        pattern.matches(text)


# ---------------------------------------------------------------------------
# 失败隔离、脱敏与零副作用
# ---------------------------------------------------------------------------


def test_rejected_compile_leaves_existing_patterns_untouched():
    good = compile_patterns(keywords=("天气",), regexes=("https?://",))
    assert_rejected(keywords=("天气",), regexes=("(a+)+",))
    assert good.matches("天气") is True
    assert good.matches("https://x") is True
    assert good.matches("晴") is False

    fresh = compile_patterns(keywords=("天气",), regexes=("https?://",))
    assert fresh.matches("天气") is True
    assert fresh.matches("晴") is False


def test_rejection_never_echoes_the_offending_input():
    secret = "sk-" + "live" + "0123456789abcdef"
    cases = (
        {"regexes": ("(" + secret + "+)+",)},
        {"keywords": (secret + " " * 300,)},
        {"regexes": ("[z-a]" + secret,)},
        {"keywords": ("天气",), "regexes": (secret[:1] + "{1,99}",)},
    )
    for kwargs in cases:
        message = str(assert_rejected(**kwargs))
        assert isinstance(message, str) and message
        for fragment in (secret, secret[3:15], "天气", "[z-a]"):
            assert fragment not in message


def test_compile_and_match_emit_no_logs(caplog):
    with caplog.at_level(logging.DEBUG):
        pattern = compile_patterns(keywords=("天气",), regexes=("https?://",))
        assert pattern.matches("天气") is True
        assert pattern.matches("https://x") is True
        assert pattern.matches("晴") is False
        assert_rejected(regexes=("(a+)+",))
    assert caplog.records == []


def test_matching_touches_no_files(monkeypatch):
    def explode(*args, **kwargs):
        raise AssertionError("unexpected file access")

    monkeypatch.setattr("builtins.open", explode)
    pattern = compile_patterns(keywords=("天气",), regexes=("https?://",))
    assert pattern.matches("天气") is True
    assert pattern.matches("https://x") is True
    assert pattern.matches("晴") is False


# ---------------------------------------------------------------------------
# 命中片段：first_match 回传首个实际命中的原文，绝不回传表达式源码
# ---------------------------------------------------------------------------


def test_first_match_returns_the_literal_keyword():
    pattern = compile_patterns(keywords=("天气",))
    assert pattern.first_match("今天天气不错") == "天气"
    assert pattern.first_match("晴天") is None


@pytest.mark.parametrize("keyword,miss", LITERAL_CASES)
def test_first_match_returns_special_character_keywords_verbatim(keyword, miss):
    pattern = compile_patterns(keywords=(keyword,))
    assert pattern.first_match(keyword) == keyword
    assert pattern.first_match(f"前{keyword}后") == keyword
    assert pattern.first_match(miss) is None


def test_first_match_returns_the_regex_fragment():
    scheme = compile_patterns(regexes=("https?://",))
    assert scheme.first_match("见 https://example.com") == "https://"
    assert scheme.first_match("http://x") == "http://"
    assert scheme.first_match("ftp://x") is None

    digits = compile_patterns(regexes=(r"\d{4}",))
    assert digits.first_match("今年 2024 年") == "2024"
    assert digits.first_match("abcd") is None

    ranged = compile_patterns(regexes=("[0-9]{2,4}年",))
    assert ranged.first_match("2024年") == "2024年"
    assert ranged.first_match("24年") == "24年"
    assert ranged.first_match("2年") is None

    anchored = compile_patterns(regexes=("^早安$",))
    assert anchored.first_match("早安") == "早安"
    assert anchored.first_match("说早安") is None

    escaped = compile_patterns(regexes=(r"3\.14",))
    assert escaped.first_match("x3.14y") == "3.14"
    assert escaped.first_match("3X14") is None


def test_first_match_reports_the_leftmost_hit():
    keywords = compile_patterns(keywords=("天气", "预报"))
    assert keywords.first_match("明天预报有雨，今天天气好") == "预报"
    assert keywords.first_match("今天天气好，明天预报有雨") == "天气"

    mixed = compile_patterns(keywords=("天气",), regexes=("https?://",))
    assert mixed.first_match("先看 https://x 再聊天气") == "https://"
    assert mixed.first_match("先聊天气再看 https://x") == "天气"


def test_first_match_returns_none_when_nothing_hits():
    pattern = compile_patterns(keywords=("天气",), regexes=(r"\d{2}",))
    for text in ("晴天", "abc", ""):
        assert pattern.first_match(text) is None


def test_first_match_never_returns_an_empty_or_foreign_fragment():
    pattern = compile_patterns(keywords=("天气",), regexes=(r"\d{2}",))
    for text in ("今天天气不错", "编号 12", "天气12"):
        fragment = pattern.first_match(text)
        assert type(fragment) is str
        assert fragment
        assert fragment in text
        assert pattern.matches(fragment) is True


def test_first_match_and_matches_agree_and_matches_stays_a_strict_bool():
    pattern = compile_patterns(keywords=("天气", "C++"), regexes=("https?://", r"\d{4}"))
    for text in (
        "今天天气不错",
        "我写 C++",
        "见 https://example.com",
        "2024",
        "晴天",
        "我写 C",
        "ftp://x",
        "abcd",
        "",
    ):
        hit = pattern.matches(text)
        assert type(hit) is bool
        assert (pattern.first_match(text) is not None) is hit


@pytest.mark.parametrize("text", [None, 1, 1.5, b"x", ["天气"], ("天气",), {"a": 1}])
def test_first_match_requires_a_string(text):
    pattern = compile_patterns(keywords=("天气",))
    with pytest.raises(ValueError):
        pattern.first_match(text)


def test_first_match_is_reusable_and_stateless():
    pattern = compile_patterns(keywords=("天气",), regexes=(r"\d{2}",))
    for _ in range(3):
        assert pattern.first_match("天气") == "天气"
        assert pattern.first_match("12") == "12"
        assert pattern.first_match("晴") is None


def test_first_match_emits_no_logs(caplog):
    with caplog.at_level(logging.DEBUG):
        pattern = compile_patterns(keywords=("天气",), regexes=("https?://",))
        assert pattern.first_match("今天天气不错") == "天气"
        assert pattern.first_match("见 https://x") == "https://"
        assert pattern.first_match("晴") is None
    assert caplog.records == []


def test_first_match_touches_no_files(monkeypatch):
    def explode(*args, **kwargs):
        raise AssertionError("unexpected file access")

    monkeypatch.setattr("builtins.open", explode)
    pattern = compile_patterns(keywords=("天气",), regexes=("https?://",))
    assert pattern.first_match("今天天气不错") == "天气"
    assert pattern.first_match("见 https://x") == "https://"
    assert pattern.first_match("晴") is None
