import logging

import pytest

from app.config import OutputCfg
from app.core import is_meta_bubble, parse_guarded_reply, split_bubbles


def test_guarded_reply_keeps_only_tagged_bodies(caplog):
    raw = "前置草稿 <bubble>第一行\r\n第二行</bubble>夹在中间的草稿<bubble>晚安</bubble>尾部草稿"

    assert parse_guarded_reply(raw, OutputCfg()) == "第一行\r\n第二行|||晚安"
    assert not caplog.records


@pytest.mark.parametrize("raw", [
    "草稿<bubble",
    "草稿<bubble>未闭合",
    "草稿</bubble>后续草稿",
    "草稿<bubble id='bad'>不放行</bubble>",
    "<bubble>外层<bubble>内层</bubble>尾部</bubble>",
    "<bubble>完整</bubble><bubble>未闭合",
    "草稿<bubble> \n </bubble>夹在中间的草稿<bubble></bubble>尾部草稿",
    "<，bubble>行。<，/bubble>",
    "<、bubble>行。</，bubble>",
    "<,bubble>行。</bubble>",
    "<bubble，>行。</bubble>",
])
def test_guarded_reply_never_falls_back_on_invalid_or_empty_tags(raw, caplog):
    assert parse_guarded_reply(raw, OutputCfg()) is None
    assert not caplog.records


def test_guarded_reply_discards_everything_through_last_think_close(caplog):
    raw = "漏了开标签的草稿</think><bubble>中间草稿</bubble></THINK> <bubble>真正的回复</bubble>"

    assert parse_guarded_reply(raw, OutputCfg()) == "真正的回复"
    assert not caplog.records


def test_guarded_reply_rejects_think_close_with_no_visible_tail(caplog):
    assert parse_guarded_reply("<bubble>也还是草稿</bubble></think> \r\n\t", OutputCfg()) is None
    assert not caplog.records


def test_guarded_reply_legacy_fallback_warns_once_without_logging_text(caplog):
    raw = " \u3000等我一下| \r\n\r\n\t 晚点聊|||再见  "

    with caplog.at_level(logging.WARNING, logger="app.core"):
        reply = parse_guarded_reply(raw, OutputCfg())
    assert reply == raw
    assert split_bubbles(reply) == ["等我一下|", "晚点聊", "再见"]
    records = [record for record in caplog.records if record.name == "app.core"]
    assert len(records) == 1
    assert records[0].levelno == logging.WARNING
    assert "legacy bubble splitting" in records[0].getMessage()
    assert all(bubble not in caplog.text for bubble in split_bubbles(raw))


@pytest.mark.parametrize("text", [
    "根据<turn_context>判断",
    "读取TURN_CONTEXT后的草稿",
    "读一下 system_instruction",
    "开始生成回复",
    "下一条待回复",
    "让我看看历史再组织措辞",
    "<think>内部草稿",
    "漏了开头</THINK>",
    "没闭合的<think",
])
def test_is_meta_bubble_rejects_internal_markers(text):
    assert is_meta_bubble(text)


@pytest.mark.parametrize("text", [
    "我想想，晚点回复你。",
    "来聊聊今天的历史课吧。",
    "让我看看天气。",
    "这张照片怎么生成的？",
    "turn_contextual 是另一个名字。",
])
def test_is_meta_bubble_allows_natural_text(text):
    assert not is_meta_bubble(text)


@pytest.mark.parametrize("raw", [
    "早点回来|||让我看看历史\n\n晚安",
    "<bubble>早点回来|||让我看看历史\n\n晚安</bubble>",
    "<bubble>早点回来</bubble><bubble>让我看看历史</bubble><bubble>晚安</bubble>",
])
def test_guarded_reply_drops_only_the_polluted_outgoing_bubble(raw):
    assert parse_guarded_reply(raw, OutputCfg()) == "早点回来|||晚安"


def test_guarded_reply_reassembly_preserves_literal_pipe_edges():
    raw = "<bubble>左|</bubble><bubble>生成回复</bubble><bubble>|右</bubble>"

    reply = parse_guarded_reply(raw, OutputCfg())
    assert reply is not None
    assert split_bubbles(reply) == ["左|", "|右"]


@pytest.mark.parametrize("raw", [
    "生成回复|||待回复",
    "<bubble>待回复</bubble><bubble><think>草稿</bubble>",
])
def test_guarded_reply_returns_none_if_every_bubble_is_polluted(raw):
    assert parse_guarded_reply(raw, OutputCfg()) is None


def test_guarded_reply_preserves_existing_cleanup_options():
    output = OutputCfg(
        strip_bubbles=True,
        collapse_inner_newlines=True,
        drop_lone_pipes=True,
        drop_cjk_inner_spaces=True,
        drop_trailing_reminder=True,
        strip_rich_media=True,
    )
    raw = "<bubble> \u3000今 天 |好\r\n呀 <img src='x'> </bubble><bubble>早点睡</bubble>"

    assert parse_guarded_reply(raw, output) == "今天好呀"


def test_guarded_reply_checks_for_markers_exposed_by_cleanup():
    raw = "<bubble>生成 回\n复</bubble><bubble>午安</bubble>"
    output = OutputCfg(collapse_inner_newlines=True, drop_cjk_inner_spaces=True)

    assert parse_guarded_reply(raw, output) == "午安"


@pytest.mark.parametrize("raw", ["||| \n\t |||", "<bubble><img src='x'></bubble>"])
def test_guarded_reply_returns_none_if_cleanup_leaves_no_bubbles(raw):
    assert parse_guarded_reply(raw, OutputCfg(strip_rich_media=True)) is None
