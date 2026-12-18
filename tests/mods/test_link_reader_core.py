"""`link_reader` Stage 1 纯函数层离线单测（params / urls / blocks）。

口径：
- 全部使用 ``tmp_path``，**零真实网络 / 零 LLM / 零 embedding**，不读写真实
  ``memory/`` · ``data/`` · ``modsdata/``；
- 只断言宿主无关的纯函数契约（参数回退、URL 识别与校验、纯文本注入块），
  不涉及任何宿主挂钩。
"""
from __future__ import annotations

import ast
import logging
import re
from dataclasses import asdict
from pathlib import Path

import pytest
import yaml

from mods.link_reader.blocks import (
    DEFAULT_MAX_CHARS,
    DEFAULT_MAX_UNREAD,
    HARD_MAX_CHARS,
    PENDING_TEXT,
    REASON_FAILED,
    REASON_INVALID,
    REASON_NOT_SUBMITTED,
    REASON_TOO_LONG,
    UNTRUSTED_NOTICE,
    render_pending,
    render_rejected,
    render_results,
)
from mods.link_reader.params import DEFAULTS, PARAMS_FILE_NAME, Params, load_params
from mods.link_reader.urls import (
    MAX_QUERY_CHARS,
    MAX_URL_CHARS,
    MAX_URLS_PER_TEXT,
    QUERY_INSTRUCTION,
    build_query,
    extract_urls,
    redact,
    validate_url,
)

MOD_DIR = Path(__file__).resolve().parents[2] / "mods" / "link_reader"
PARAMS_LOGGER = "mods.link_reader.params"


def _warnings(caplog) -> list[logging.LogRecord]:
    return [record for record in caplog.records if record.levelno >= logging.WARNING]


# --------------------------------------------------------------------------- params


def test_missing_file_writes_template_and_returns_defaults(tmp_path):
    path = tmp_path / PARAMS_FILE_NAME
    params = load_params(path)

    assert params == DEFAULTS
    assert path.exists()
    template = path.read_text(encoding="utf-8")
    assert yaml.safe_load(template) == asdict(DEFAULTS)
    assert any(
        line.startswith("#") and re.search(r"[\u4e00-\u9fff]", line)
        for line in template.splitlines()
    ), "模板必须带中文注释"
    # 原子写：不留临时文件
    assert [item.name for item in tmp_path.iterdir()] == [PARAMS_FILE_NAME]


def test_second_load_of_generated_template_emits_no_warning(tmp_path, caplog):
    path = tmp_path / PARAMS_FILE_NAME
    load_params(path)
    written = path.read_bytes()

    with caplog.at_level(logging.WARNING, logger=PARAMS_LOGGER):
        assert load_params(path) == DEFAULTS

    assert _warnings(caplog) == []
    assert path.read_bytes() == written


def test_valid_overrides_take_effect_without_rewriting_file(tmp_path):
    path = tmp_path / PARAMS_FILE_NAME
    path.write_text(
        "carry_turns: 3\n"
        "max_results: 3\n"
        "timeout_seconds: 12.5\n"
        "result_ttl_seconds: 120\n"
        "max_block_chars: 800\n"
        "max_unread_notes: 1\n"
        "cache_max_entries: 7\n",
        encoding="utf-8",
    )
    written = path.read_bytes()

    assert load_params(path) == Params(
        carry_turns=3,
        max_results=3,
        timeout_seconds=12.5,
        result_ttl_seconds=120,
        max_block_chars=800,
        max_unread_notes=1,
        cache_max_entries=7,
    )
    assert path.read_bytes() == written


@pytest.mark.parametrize("value", [0, 1, 4, 5, 10])
def test_out_of_window_carry_turns_use_default(tmp_path, value):
    path = tmp_path / PARAMS_FILE_NAME
    path.write_text(f"carry_turns: {value}\nmax_results: 3\n", encoding="utf-8")
    assert load_params(path) == Params(carry_turns=2, max_results=3)


def test_invalid_values_fall_back_per_key_with_one_warning_each(tmp_path, caplog):
    path = tmp_path / PARAMS_FILE_NAME
    path.write_text(
        "carry_turns: true\n"            # bool 不得冒充 int
        "max_results: 999\n"             # 越界
        "timeout_seconds: 0\n"           # 必须 > 0
        "result_ttl_seconds: LEAK_TTL\n" # 类型不符（值不得进日志）
        "max_block_chars: 1.5\n"         # 非 int
        "max_unread_notes: -7\n"         # 越界
        'cache_max_entries: "LEAK_CACHE"\n',
        encoding="utf-8",
    )

    with caplog.at_level(logging.WARNING, logger=PARAMS_LOGGER):
        assert load_params(path) == DEFAULTS

    records = _warnings(caplog)
    assert len(records) == 7
    keys = ["carry_turns", "max_results", "timeout_seconds", "result_ttl_seconds",
            "max_block_chars", "max_unread_notes", "cache_max_entries"]
    for key in keys:
        assert sum(key in record.getMessage() for record in records) == 1
    joined = "\n".join(record.getMessage() for record in records)
    assert "LEAK_TTL" not in joined and "LEAK_CACHE" not in joined


@pytest.mark.parametrize("literal", ["nan", ".nan", "inf", ".inf", "-.inf"])
def test_non_finite_numbers_fall_back(tmp_path, caplog, literal):
    path = tmp_path / PARAMS_FILE_NAME
    path.write_text(f"timeout_seconds: {literal}\n", encoding="utf-8")

    with caplog.at_level(logging.WARNING, logger=PARAMS_LOGGER):
        assert load_params(path) == DEFAULTS

    assert len(_warnings(caplog)) == 1


def test_unknown_key_logs_name_only(tmp_path, caplog):
    path = tmp_path / PARAMS_FILE_NAME
    path.write_text("mystery_key: SECRET_UNKNOWN_VALUE\ncarry_turns: 3\n", encoding="utf-8")

    with caplog.at_level(logging.WARNING, logger=PARAMS_LOGGER):
        params = load_params(path)

    assert params == Params(carry_turns=3)
    records = _warnings(caplog)
    assert len(records) == 1
    message = records[0].getMessage()
    assert "mystery_key" in message
    assert "SECRET_UNKNOWN_VALUE" not in message


def test_non_string_key_logs_type_only(tmp_path, caplog):
    path = tmp_path / PARAMS_FILE_NAME
    path.write_text("1: SECRET_INT_KEY_VALUE\n", encoding="utf-8")

    with caplog.at_level(logging.WARNING, logger=PARAMS_LOGGER):
        assert load_params(path) == DEFAULTS

    records = _warnings(caplog)
    assert len(records) == 1
    message = records[0].getMessage()
    assert "int" in message
    assert "SECRET_INT_KEY_VALUE" not in message


@pytest.mark.parametrize(
    "text",
    ["", "- item\n", "carry_turns: [", "just a string", "42\n"],
)
def test_broken_or_non_mapping_file_falls_back_without_rewriting(tmp_path, caplog, text):
    path = tmp_path / PARAMS_FILE_NAME
    path.write_text(text, encoding="utf-8")
    original = path.read_bytes()

    with caplog.at_level(logging.WARNING, logger=PARAMS_LOGGER):
        assert load_params(path) == DEFAULTS

    assert len(_warnings(caplog)) == 1
    assert path.read_bytes() == original


def test_unreadable_path_falls_back_without_touching_it(tmp_path, caplog):
    directory = tmp_path / PARAMS_FILE_NAME
    directory.mkdir()

    with caplog.at_level(logging.WARNING, logger=PARAMS_LOGGER):
        assert load_params(directory) == DEFAULTS

    assert len(_warnings(caplog)) == 1
    assert directory.is_dir()
    assert list(directory.iterdir()) == []


@pytest.mark.parametrize("bad_path", [None, 123, object()])
def test_load_params_never_raises_on_bad_path(bad_path, caplog):
    with caplog.at_level(logging.WARNING, logger=PARAMS_LOGGER):
        assert load_params(bad_path) == DEFAULTS

    assert len(_warnings(caplog)) == 1


# --------------------------------------------------------------------------- urls


def test_extract_preserves_order_and_deduplicates():
    text = "看 https://a.example/1 还有 https://b.example/2 再看 https://a.example/1"
    assert extract_urls(text) == ("https://a.example/1", "https://b.example/2")


def test_extract_strips_trailing_punctuation_and_unbalanced_brackets():
    text = "中文。https://a.example/x。英文 https://b.example/y, 括号 (https://c.example/z)"
    assert extract_urls(text) == (
        "https://a.example/x",
        "https://b.example/y",
        "https://c.example/z",
    )


def test_extract_keeps_balanced_brackets_and_scheme_case():
    assert extract_urls("https://d.example/wiki/Page_(2026)") == (
        "https://d.example/wiki/Page_(2026)",
    )
    assert extract_urls("HTTPS://E.EXAMPLE/Path") == ("HTTPS://E.EXAMPLE/Path",)


def test_extract_only_http_and_https():
    text = "ftp://f.example/a file:///etc/passwd http://g.example/b javascript:alert(1)"
    assert extract_urls(text) == ("http://g.example/b",)


def test_extract_caps_count_and_keeps_overlong_first_in_place():
    many = " ".join(f"https://h{i}.example/x" for i in range(MAX_URLS_PER_TEXT + 3))
    assert len(extract_urls(many)) == MAX_URLS_PER_TEXT

    overlong = "https://i.example/" + "a" * (MAX_URL_CHARS + 10)
    assert extract_urls(f"{overlong} https://j.example/ok") == (overlong, "https://j.example/ok")
    assert build_query(overlong) is None


@pytest.mark.parametrize("bad", [None, "", 123, b"https://k.example/", ["https://k.example/"], object()])
def test_extract_degrades_safely(bad):
    assert extract_urls(bad) == ()


@pytest.mark.parametrize(
    "url",
    [
        "https://user:pass@example.com/",
        "https://user@example.com/",
        "http://localhost/",
        "http://LOCALHOST/",
        "http://foo.localhost/",
        "http://foo.local/",
        "http://metadata.google.internal/",
        "http://127.0.0.1:8080/",
        "http://[::1]/",
        "http://10.1.2.3/",
        "http://192.168.0.1/",
        "http://172.16.5.5/",
        "http://169.254.169.254/latest/meta-data/",
        "http://100.100.100.200/",
        "http://[fd00:ec2::254]/",
        "http://[fe80::1]/",
        "http://0.0.0.0/",
        "http://224.0.0.1/",
        "http://240.0.0.1/",
    ],
)
def test_validate_rejects_credentials_and_internal_addresses(url):
    assert validate_url(url) is None


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com/a b",
        "https://example.com/a\nb",
        "https://example.com/a\tb",
        "https://example.com/a\x00b",
        "https://example.com/a\x7fb",
        "https://example.com/a\\b",
        "https://example.com:0/",
        "https://example.com:99999/",
    ],
)
def test_validate_rejects_whitespace_control_and_bad_port(url):
    assert validate_url(url) is None


@pytest.mark.parametrize(
    "url",
    [
        "ftp://example.com/",
        "file:///etc/passwd",
        "javascript:alert(1)",
        "https:///path-only",
        "//example.com/no-scheme",
    ],
)
def test_validate_rejects_non_http_schemes(url):
    assert validate_url(url) is None


def test_validate_rejects_overlong_and_non_string():
    assert validate_url("https://example.com/" + "a" * (MAX_URL_CHARS + 1)) is None
    for bad in (None, "", 123, b"https://example.com/", ["https://example.com/"], object()):
        assert validate_url(bad) is None


def test_validate_accepts_public_http_url_unchanged():
    url = "https://example.com/path?q=1#frag"
    assert validate_url(url) == url


def test_redact_drops_userinfo_query_and_fragment():
    assert redact("https://user:pass@example.com:8443/p?q=SECRET#f") == "https://example.com:8443"
    assert redact("https://example.com/p?token=SECRET") == "https://example.com"
    assert redact("http://[::1]:80/x") == "http://[::1]:80"


@pytest.mark.parametrize("bad", [None, "", 123, "not a url", "https:///path", object()])
def test_redact_degrades_safely(bad):
    assert redact(bad) == ""


def test_build_query_appends_instruction_within_limit():
    url = "https://example.com/a"
    query = build_query(url)

    assert query == f"{url} {QUERY_INSTRUCTION}"
    assert len(query) <= MAX_QUERY_CHARS


@pytest.mark.parametrize("key", ["token", "access_token", "API-Key", "%73ig", "Signature", "X-Amz-Signature"])
def test_build_query_removes_credentials_and_preserves_business_params(key):
    query = build_query(f"https://example.com/a?q=a%2Bb&{key}=SECRET&tag=x&tag=y#SECRET_FRAGMENT")

    assert query == f"https://example.com/a?q=a%2Bb&tag=x&tag=y {QUERY_INSTRUCTION}"
    assert "SECRET" not in query


def test_raw_query_over_budget_is_rejected_even_if_redaction_would_fit():
    url = "https://example.com/a?q=1&access_token=" + "s" * MAX_QUERY_CHARS
    assert len(url) < MAX_URL_CHARS
    assert build_query(url) is None


def test_build_query_boundary_is_inclusive_and_never_truncates():
    base = "https://example.com/"
    budget = MAX_QUERY_CHARS - len(QUERY_INSTRUCTION) - 1

    exact = base + "a" * (budget - len(base))
    query = build_query(exact)
    assert query is not None
    assert len(query) == MAX_QUERY_CHARS
    assert exact in query

    overlong = exact + "a"
    assert validate_url(overlong) is not None  # 仅因长度被拒，不是别的原因
    assert build_query(overlong) is None


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/",
        "https://user:pass@example.com/",
        "ftp://example.com/",
        "https://example.com/" + "a" * (MAX_URL_CHARS + 1),
        None,
        "",
        123,
        object(),
    ],
)
def test_build_query_returns_none_for_invalid_input(url):
    assert build_query(url) is None


# --------------------------------------------------------------------------- blocks

_FORBIDDEN_CLAIMS = ("已读取成功", "已成功读取", "读取成功", "已读完", "已读")


def _assert_plain_untrusted(block: str) -> None:
    assert UNTRUSTED_NOTICE in block
    assert "<" not in block and ">" not in block


def test_results_block_is_plain_text_and_untrusted():
    block = render_results(
        "https://example.com/a?token=SECRET_MAIN",
        [
            {
                "title": "标题<script>",
                "summary": "摘要\n第二行 > 引用",
                "url": "https://example.com/a?token=SECRET_ITEM",
            }
        ],
        [],
    )

    _assert_plain_untrusted(block)
    assert "＜" in block and "＞" in block
    assert "标题" in block and "第二行" in block
    assert "SECRET_MAIN" not in block and "SECRET_ITEM" not in block
    for claim in _FORBIDDEN_CLAIMS:
        assert claim not in block


def test_results_block_without_valid_items_is_empty():
    assert render_results(None, [], []) == ""
    assert render_results(None, [None, 42, "text", {}], None) == ""
    assert render_results(None, {"title": "x"}, []) == ""
    assert render_results(None, object(), object()) == ""


def test_results_block_marks_unread_with_redacted_urls():
    block = render_results(
        "https://example.com/a",
        [{"title": "T", "summary": "S"}],
        ["https://a.example/1?token=SECRET_A", "https://b.example/2"],
        max_unread=3,
    )

    assert "本轮另有 2 条链接未读取" in block
    assert "https://a.example/1" in block and "https://b.example/2" in block
    assert "SECRET_A" not in block


def test_unread_supports_dict_items():
    block = render_results(
        "https://example.com/a",
        [{"title": "T", "summary": "S"}],
        [{"display_url": "https://c.example/3"}, {"url": "https://d.example/4"}],
        max_unread=5,
    )

    assert "本轮另有 2 条链接未读取" in block
    assert "https://c.example/3" in block and "https://d.example/4" in block


def test_unread_count_only_when_over_limit():
    unread = [f"https://e{i}.example/x" for i in range(5)]
    block = render_results(
        "https://example.com/a",
        [{"title": "T", "summary": "S"}],
        unread,
        max_unread=3,
    )

    assert "本轮另有 5 条链接未读取（超出列举上限，仅记条数）。" in block
    assert "https://e0.example/x" not in block


@pytest.mark.parametrize("bad_max_unread", [True, False, -1, "3", 1.5, None, object()])
def test_invalid_max_unread_falls_back_to_default(bad_max_unread):
    unread = [f"https://f{i}.example/x" for i in range(DEFAULT_MAX_UNREAD + 1)]
    block = render_results(
        "https://example.com/a",
        [{"title": "T", "summary": "S"}],
        unread,
        max_unread=bad_max_unread,
    )

    assert "本轮另有 4 条链接未读取（超出列举上限，仅记条数）。" in block


def test_pending_block_is_honest_placeholder():
    block = render_pending("https://example.com/a?token=SECRET_PENDING", [])

    _assert_plain_untrusted(block)
    assert PENDING_TEXT in block
    assert "尚未读取到该链接内容" in block
    assert "https://example.com/a" in block
    assert "SECRET_PENDING" not in block


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        (REASON_TOO_LONG, "链接过长"),
        (REASON_INVALID, "链接不合法或不受支持"),
        (REASON_NOT_SUBMITTED, "本轮未提交读取（限流或通道未获批）"),
        (REASON_FAILED, "读取失败，无内容"),
        ("bogus_reason", "原因未知"),
        (None, "原因未知"),
        (object(), "原因未知"),
    ],
)
def test_rejected_block_states_reason_without_claiming_read(reason, expected):
    block = render_rejected(reason, "https://example.com/a", [])

    _assert_plain_untrusted(block)
    assert "未能读取该链接内容" in block
    assert expected in block
    assert "不得声称已读" in block


@pytest.mark.parametrize("max_chars", [0, 200, 500, DEFAULT_MAX_CHARS, HARD_MAX_CHARS + 500])
def test_all_blocks_respect_max_chars(max_chars):
    results = [{"title": "T" * 300, "summary": "S" * 600, "url": "https://example.com/a"}]
    unread = [f"https://g{i}.example/x" for i in range(4)]

    for block in (
        render_results("https://example.com/a", results, unread, max_chars=max_chars),
        render_pending("https://example.com/a", unread, max_chars=max_chars),
        render_rejected(REASON_FAILED, "https://example.com/a", unread, max_chars=max_chars),
    ):
        assert isinstance(block, str)
        assert len(block) <= min(max_chars, HARD_MAX_CHARS)


@pytest.mark.parametrize("bad_max_chars", [None, "1200", 1.5, True, object()])
def test_invalid_max_chars_falls_back_to_default(bad_max_chars):
    results = [{"title": "T" * 300, "summary": "S" * 600}]
    block = render_results("https://example.com/a", results, [], max_chars=bad_max_chars)

    assert 0 < len(block) <= DEFAULT_MAX_CHARS


def test_renderers_never_raise_on_malformed_input():
    for block in (
        render_results(object(), (object(),), object(), max_chars=object(), max_unread=object()),
        render_pending(object(), object(), max_chars=object(), max_unread=object()),
        render_rejected(object(), object(), object(), max_chars=object(), max_unread=object()),
    ):
        assert isinstance(block, str)
        assert "<" not in block and ">" not in block


# --------------------------------------------------------------------------- 源码纪律


def test_link_reader_sources_are_host_free_and_spawn_nothing():
    files = sorted(MOD_DIR.glob("*.py"))
    assert files, "mods/link_reader 下应至少有一个纯函数模块"

    for path in files:
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name.split(".")[0] not in {"app", "mods"}, path.name
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                assert node.module.split(".")[0] not in {"app", "mods"}, path.name

        lowered = source.lower()
        for banned in ("threading", "subprocess", "multiprocessing"):
            assert banned not in lowered, f"{path.name} 不得出现 {banned}"
