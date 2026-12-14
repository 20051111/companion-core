"""Offline C1 tests: assistant media landing slot and rich-media stripping.

Everything here is tmp_path-only, with zero network, zero real LLM and zero real
embedding. The core fixtures and helpers are reused from ``tests/test_core.py``.
"""

import inspect
import itertools
from dataclasses import replace
from types import SimpleNamespace

import pytest

from app import cli_chat, memory_pager
from app.config import MediaCfg, OutputCfg
from app.core import CompanionCore, CoreError, handle_turn, sanitize_reply, split_bubbles
from app.embedder import FakeEmbedder
from app.llm import ChatClient, GeminiClient
from app.media import MediaLibrary
from app.memory_pager import MemoryPager, estimate_media_tokens
from app.rawlog import RawLogError
from app.session import TurnCoordinator
from tests.test_core import _clock, _read_jsonl, make_core  # noqa: F401
from tests.test_media_library import _png

_OTHER_SWITCHES = (
    "strip_bubbles",
    "collapse_inner_newlines",
    "drop_lone_pipes",
    "drop_cjk_inner_spaces",
    "drop_trailing_reminder",
)

# A reply that stays a single, already-normalised bubble once its media markup is gone,
# so "strip first, then clean" is observable as one deterministic string per switch set.
_RAW = "前几 天的事 ![图](https://x/y.png) | lo-fi 歌单 <img src=\"u\"> 早点睡！"
_STRIPPED = "前几 天的事 图 | lo-fi 歌单  早点睡！"


# --------------------------------------------------------------------------- commit


def test_commit_forwards_assistant_media_refs_verbatim(make_core):
    core = make_core()
    ctx = core.prepare("离线查询")
    assert ctx is not None
    refs = ["media/2025-12-09/" + "a" * 64 + ".png", "memory/media/2025-12-09/b.wav"]

    committed = core.commit(ctx, "回复", media_refs=refs)

    assert committed == "回复"
    [row] = _read_jsonl(core.raw_log)
    assert row["role"] == "assistant"
    assert row["text"] == "回复"
    assert row["media_refs"] == refs
    assert core.raw_log.read_all()[-1].media_refs == tuple(refs)


def test_commit_without_and_with_empty_refs_writes_empty_list(make_core):
    core = make_core()
    assert core.commit(None, "甲", media_refs=None) == "甲"
    assert core.commit(None, "乙", media_refs=[]) == "乙"
    assert [row["media_refs"] for row in _read_jsonl(core.raw_log)] == [[], []]


def test_commit_rejects_base64_ref_without_writing(make_core):
    core = make_core()
    core.commit(None, "已落盘")
    before = core.raw_log.path.read_bytes()

    with pytest.raises(CoreError) as caught:
        core.commit(None, "回复", media_refs=["data:image/png;base64,AAAA"])

    assert isinstance(caught.value.__cause__, RawLogError)
    assert "Base64" in str(caught.value)
    assert core.raw_log.path.read_bytes() == before


def test_handle_turn_never_produces_assistant_media(make_core):
    core = make_core(replies=("ok",))
    assert core.handle_turn("图", media=["memory/media/a.png"]) == ["ok"]
    assert [row["media_refs"] for row in _read_jsonl(core.raw_log)] == [["memory/media/a.png"], []]
    assert core._rich_request == ()
    assert core.client.rich_calls == []


def test_commit_signature_is_keyword_only_and_public_signatures_unchanged(make_core):
    parameters = inspect.signature(CompanionCore.commit).parameters
    assert list(parameters) == ["self", "ctx", "reply", "media_refs"]
    assert parameters["media_refs"].kind is inspect.Parameter.KEYWORD_ONLY
    assert parameters["media_refs"].default is None

    core = make_core()
    assert str(inspect.signature(core.handle_turn)) == "(text: str, media: list | None = None) -> list[str]"
    assert str(inspect.signature(handle_turn)) == "(text: str, media: list | None = None) -> list[str]"
    with pytest.raises(TypeError):
        core.commit(None, "x", ["memory/media/a.png"])

    chat = inspect.signature(ChatClient.chat).parameters
    assert list(chat) == ["self", "system_instruction", "history", "user_text"]
    assert all(item.kind is inspect.Parameter.KEYWORD_ONLY for item in list(chat.values())[1:])
    rich = inspect.signature(GeminiClient.chat_rich).parameters
    assert list(rich) == ["self", "system_instruction", "history", "user_text", "media"]
    assert all(item.kind is inspect.Parameter.KEYWORD_ONLY for item in list(rich.values())[1:])


# ------------------------------------------------------------------- media accounting


def test_assistant_media_refs_are_never_charged(make_core, tmp_path, monkeypatch):
    # One token per character: exact fixtures without a tiktoken cache or download.
    monkeypatch.setattr(memory_pager, "_encoding", lambda _: SimpleNamespace(encode=lambda text: text))
    library = MediaLibrary(tmp_path / "media-lib", clock=_clock)
    record = library.import_bytes(_png())
    assert estimate_media_tokens(record) == 258

    def build(name, *, assistant_refs, enabled):
        core = make_core(name)
        if enabled:
            core.pager = MemoryPager(
                raw_log=core.raw_log, store=core.store, embedder=FakeEmbedder(8),
                client=core.purify_client, clock=_clock,
                config=replace(core.config, media=MediaCfg(enabled=True)),
                purify_instruction=cli_chat.PURIFY_INSTRUCTION, media_library=library,
            )
        core.raw_log.append("user", "看图", [record.path])
        core.commit(None, "回复", media_refs=[record.path] if assistant_refs else None)
        return core

    text_tokens = len("看图") + len("回复")
    with_refs = build("with-refs", assistant_refs=True, enabled=True)
    without_refs = build("without-refs", assistant_refs=False, enabled=True)
    for core in (with_refs, without_refs):
        assert core.pager.window_tokens() == text_tokens + 258
        assert core.stats()["window_tokens"] == text_tokens + 258
    assert with_refs.stats() == without_refs.stats()
    assert _read_jsonl(with_refs.raw_log)[-1]["media_refs"] == [record.path]

    disabled = build("disabled", assistant_refs=True, enabled=False)
    assert disabled.pager.window_tokens() == text_tokens
    assert disabled.stats()["window_tokens"] == disabled.pager.window_tokens()


# ------------------------------------------------------------------ sanitize_reply


_RICH_SAMPLES = (
    "看这个 ![猫](https://x/y.png) 好看",
    "![猫](https://x/y.png)",
    "前 ![](https://x/y.png) 后",
    "看 <img src=\"https://x/y.png\" alt=\"x\"> 图",
    "甲<video src=\"a.mp4\" controls>内容</video>乙",
    "甲<audio src=\"a.mp3\" />乙",
    "甲<IMG SRC='u' ALT=\"x\">乙<Video src=\"v\">内</VIDEO>丙<AUDIO src=\"a\"></AUDIO>丁",
)


@pytest.mark.parametrize("text", _RICH_SAMPLES)
def test_strip_rich_media_disabled_is_byte_identical(text):
    assert OutputCfg().strip_rich_media is False
    assert sanitize_reply(text, OutputCfg()).encode("utf-8") == text.encode("utf-8")
    cleaned = sanitize_reply(text, OutputCfg(strip_rich_media=False))
    assert cleaned.encode("utf-8") == text.encode("utf-8")


@pytest.mark.parametrize(("text", "expected"), [
    ("看这个 ![猫](https://x/y.png) 好看", "看这个 猫 好看"),
    ("![猫](https://x/y.png)", "猫"),
    ("前 ![](https://x/y.png) 后", "前  后"),
    ("看 <img src=\"https://x/y.png\" alt=\"x\"> 图", "看  图"),
    ("甲<video src=\"a.mp4\" controls>内容</video>乙", "甲乙"),
    ("甲<audio src=\"a.mp3\" />乙", "甲乙"),
    ("甲<IMG SRC='u' ALT=\"x\">乙<Video src=\"v\">内</VIDEO>丙<AUDIO src=\"a\"></AUDIO>丁", "甲乙丙丁"),
])
def test_strip_rich_media_removes_markup_and_keeps_alt(text, expected):
    cleaned = sanitize_reply(text, OutputCfg(strip_rich_media=True))
    assert cleaned == expected
    assert "https://" not in cleaned and "<" not in cleaned


@pytest.mark.parametrize("text", [
    "看 [文档](https://x/y) 吧",
    "<b>hi</b>",
    "<a href=\"https://x\">链接</a>",
    "| a | b |\n| --- | --- |\n| 1 | 2 |",
    "普通文本 https://x/y.png 不带语法",
])
def test_strip_rich_media_leaves_links_tables_and_other_html(text):
    cleaned = sanitize_reply(text, OutputCfg(strip_rich_media=True))
    assert cleaned.encode("utf-8") == text.encode("utf-8")


def test_strip_rich_media_runs_before_bubble_cleanup():
    cfg = OutputCfg(strip_rich_media=True)
    # The removed block spans a blank line: cleaning first would have split it into bubbles.
    block = "甲<video src=\"v\">\n\n内</video>乙"
    assert sanitize_reply(block, cfg) == "甲乙"
    assert split_bubbles(sanitize_reply(block, cfg)) == ["甲乙"]
    # An alt text carrying a separator only becomes a boundary after stripping.
    alt = "![a|||b](https://x/y.png)"
    assert sanitize_reply(alt, cfg) == "a|||b"
    assert split_bubbles(sanitize_reply(alt, cfg)) == ["a", "b"]


def test_strip_rich_media_keeps_bubble_boundaries():
    cfg = OutputCfg(strip_rich_media=True)
    kept = sanitize_reply("甲|||![图](https://x/y.png)|||乙", cfg)
    assert kept == "甲|||图|||乙"
    assert split_bubbles(kept) == ["甲", "图", "乙"]
    emptied = sanitize_reply("甲|||![](https://x/y.png)|||乙", cfg)
    assert emptied == "甲|||乙"
    assert split_bubbles(emptied) == ["甲", "乙"]


def test_strip_rich_media_never_drops_the_only_bubble():
    cfg = OutputCfg(strip_rich_media=True, drop_trailing_reminder=True)
    assert sanitize_reply("![早点睡](https://x/y.png)", cfg) == "早点睡"


def test_strip_rich_media_alone_matches_the_stripped_text():
    assert sanitize_reply(_RAW, OutputCfg(strip_rich_media=True)) == _STRIPPED


@pytest.mark.parametrize("switches", [
    (name,) for name in _OTHER_SWITCHES
] + [pair for pair in itertools.combinations(_OTHER_SWITCHES, 2)] + [tuple(_OTHER_SWITCHES)])
def test_strip_rich_media_combines_with_existing_switches(switches):
    others = {name: True for name in switches}
    result = sanitize_reply(_RAW, OutputCfg(strip_rich_media=True, **others))
    # Strip first, then the existing bubble-level cleanup: the same value, deterministically.
    assert result == sanitize_reply(_STRIPPED, OutputCfg(**others))
    assert result == sanitize_reply(_RAW, OutputCfg(strip_rich_media=True, **others))
    assert "https://" not in result and "<img" not in result
    assert result and "歌单" in result


def test_all_switches_together_are_strip_then_clean():
    everything = {name: True for name in _OTHER_SWITCHES}
    result = sanitize_reply(_RAW, OutputCfg(strip_rich_media=True, **everything))
    assert result == sanitize_reply(_STRIPPED, OutputCfg(**everything))
    assert result == "前几天的事图  lo-fi 歌单早点睡！"


# ------------------------------------------------------------- REPL / coordinator path


def test_repl_logs_and_shows_the_stripped_reply(make_core, monkeypatch):
    reply = "看这个 ![猫](https://x/y.png) 好看"
    core = make_core(replies=(reply,))
    core.config = replace(core.config, output=OutputCfg(strip_rich_media=True))
    monkeypatch.setattr(cli_chat, "_interactive", False)
    lines = iter(["hi", "/exit"])
    output = []
    cli_chat.run_repl(core, input_fn=lambda _: next(lines), output_fn=output.append, base_window=0.0)

    assistant = _read_jsonl(core.raw_log)[-1]
    assert assistant["role"] == "assistant"
    assert assistant["text"] == "看这个 猫 好看"
    assert assistant["media_refs"] == []
    assert "https://" not in assistant["text"]
    expected_display = [
        line for bubble in split_bubbles(assistant["text"])
        for line in cli_chat.with_speaker("TA", bubble)
    ]
    assert output == expected_display == ["TA：看这个 猫 好看"]
    assert all("https://" not in line for line in output)


def test_coordinator_commits_and_reports_the_stripped_reply(make_core):
    reply = "看这个 ![猫](https://x/y.png) 好看"
    core = make_core(replies=(reply,))
    core.config = replace(core.config, output=OutputCfg(strip_rich_media=True))
    replies = []
    coordinator = TurnCoordinator(core, base_window=0.0, on_reply=replies.append)
    try:
        coordinator.submit("hi")
        coordinator.barrier()
    finally:
        coordinator.close()

    user, assistant = _read_jsonl(core.raw_log)
    assert user["role"] == "user" and user["text"] == "hi"
    assert assistant["role"] == "assistant"
    assert assistant["text"] == "看这个 猫 好看"
    assert assistant["media_refs"] == []
    assert replies == [assistant["text"]]
    assert "https://" not in replies[0]
    assert core.client.calls == 1
