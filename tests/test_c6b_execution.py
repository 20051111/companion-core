"""C6b Stage 2：宿主生成与提交分离，不涉及闸门、调度和端侧分发。"""

import json
import logging
from dataclasses import replace
from datetime import datetime
from threading import Event
from unittest.mock import Mock
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo

import pytest

from app.context_builder import BUBBLE_CONTRACT, BuiltContext
from app.core import CoreError, split_bubbles
from app.host_turn import HostTurnRequest
from app.llm import LLMError
from app.mod_host import OutboundMessage
from app.rawlog import RawLogError
from tests.test_c6b_context import timeline_records
from tests.test_core import _enable_fallback, _clock, make_core  # noqa: F401


HEADER = "<soul>\n静态角色\n</soul>\n<user_profile>\n静态档案\n</user_profile>"
BRIEF = "本轮私有简报 <提醒> & 近况"
SCENE = "  Scene/原样:Z  "
PROACTIVE = HostTurnRequest(brief=BRIEF, scene=SCENE)


def _seed(core):
    core.raw_log.append("user", "明天聊吗")
    core.raw_log.append("assistant", "晚安，明天见")


def _assert_commit(core, before, outbound, text, scene=""):
    assert isinstance(outbound, OutboundMessage)
    assert (outbound.text, outbound.media, outbound.scene) == (text, (), scene)
    after = core.raw_log.path.read_bytes()
    assert after.startswith(before)
    line, = after[len(before):].splitlines()
    row = json.loads(line)
    assert row["msg_id"] == len(before.splitlines()) + 1
    assert (row["role"], row["text"], row["media_refs"]) == ("assistant", text, [])


@pytest.mark.parametrize("kind", ["brief", "pending_ids"])
def test_host_generation_is_read_only_then_commits_one_assistant(make_core, kind):
    core = make_core(replies=("  第 一条 ||| 第 二条  ", "普通回复"), clock=_clock)
    core.config = replace(core.config, output=replace(core.config.output, drop_cjk_inner_spaces=True))
    _seed(core)
    request = PROACTIVE
    if kind == "pending_ids":
        core.raw_log.append("user", "第一条留言")
        core.raw_log.append("user", "第二条留言")
        request = HostTurnRequest(pending_ids=(3, 4), scene=SCENE)
    before = core.raw_log.path.read_bytes()

    ctx, reply = core._generate_host_turn(request)
    assert isinstance(ctx, BuiltContext)
    assert core.raw_log.path.read_bytes() == before
    assert core.client.call_log == [(HEADER, tuple(ctx.history), ctx.user_text)]
    _, history, dynamic = core.client.call_log[0]
    assert [item["role"] for item in history] == ["user", "assistant"]
    assert "明天聊吗" in history[0]["text"]
    assert history[1]["text"] == "晚安，明天见"
    assert SCENE.strip() not in dynamic
    if kind == "brief":
        assert dynamic.count(escape(BRIEF)) == 1
        assert "catchup_timeline" not in dynamic
    else:
        records = timeline_records(ctx)
        assert [body for _, _, _, body in records] == ["第一条留言", "第二条留言"]
        expected = datetime.fromtimestamp(_clock(), ZoneInfo(core.config.timezone))
        assert [stamp for _, _, stamp, _ in records] == [f"{expected:%Y-%m-%d %H:%M}"] * 2
        assert escape(BRIEF) not in dynamic

    outbound = core._commit_host_turn(ctx, reply, scene=request.scene)
    _assert_commit(core, before, outbound, "第一条|||第二条", SCENE)
    assert split_bubbles(outbound.text) == ["第一条", "第二条"]

    assert core.handle_turn("普通输入") == ["普通回复"]
    header, history, dynamic = core.client.call_log[-1]
    assert header == HEADER
    assert history[-1] == {"role": "assistant", "text": outbound.text}
    assert "普通输入" in dynamic
    assert "本轮私有简报" not in dynamic + "".join(item["text"] for item in history)
    assert "catchup_timeline" not in dynamic


@pytest.mark.parametrize("kind", ["brief", "pending_ids"])
@pytest.mark.parametrize("raw_reply", [
    pytest.param(" \t\n ", id="whitespace"),
    pytest.param("|||  ||||||", id="separators"),
    pytest.param("| ||| ||", id="empty-after-cleanup"),
])
def test_host_commit_rejects_no_valid_bubbles(make_core, monkeypatch, kind, raw_reply):
    core = make_core(replies=(raw_reply,), clock=_clock)
    core.config = replace(core.config, output=replace(core.config.output, drop_lone_pipes=True))
    _seed(core)
    request = PROACTIVE
    if kind == "pending_ids":
        core.raw_log.append("user", "离线留言")
        request = HostTurnRequest(pending_ids=(3,), scene=SCENE)
    before = core.raw_log.path.read_bytes()
    mark_accessed = Mock(wraps=core.store.mark_accessed)
    monkeypatch.setattr(core.store, "mark_accessed", mark_accessed)
    ctx, reply = core._generate_host_turn(request)
    assert reply == raw_reply
    # 空库也要覆盖提交时有待补记的召回，避免未调用统计只是因为没有 ID。
    ctx = replace(ctx, recalled_ids=("fixture-memory",))
    with pytest.raises(CoreError):
        core._commit_host_turn(ctx, reply, scene=request.scene)
    assert core.raw_log.path.read_bytes() == before
    mark_accessed.assert_not_called()


@pytest.mark.parametrize("kind", ["brief", "pending_ids"])
@pytest.mark.parametrize("append_fails", [False, True], ids=["success", "append-failure"])
def test_host_commit_restores_previous_prompt_preview(make_core, monkeypatch, kind, append_fails):
    core = make_core(replies=("晚安，明天见", "宿主回复"), clock=_clock)
    assert core.handle_turn("明天聊吗") == ["晚安，明天见"]
    preview = core.prompt_preview()
    assert "明天聊吗" in preview["user_text"]
    request = PROACTIVE
    if kind == "pending_ids":
        core.raw_log.append("user", "离线留言")
        request = HostTurnRequest(pending_ids=(3,), scene=SCENE)
    before = core.raw_log.path.read_bytes()
    ctx, reply = core._generate_host_turn(request)
    assert core.prompt_preview() == preview
    if append_fails:
        monkeypatch.setattr(core.raw_log, "append", Mock(side_effect=RawLogError("append failed")))
        with pytest.raises(CoreError, match="append failed"):
            core._commit_host_turn(ctx, reply, scene=request.scene)
        assert core.raw_log.path.read_bytes() == before
    else:
        outbound = core._commit_host_turn(ctx, reply, scene=request.scene)
        _assert_commit(core, before, outbound, "宿主回复", SCENE)
    assert core.prompt_preview() == preview


def test_host_guard_retries_same_snapshot_and_filters_bubbles(make_core):
    core = make_core(thinking_effort="low", replies=(
        "<bubble>让我看看历史</bubble>",
        "<bubble>不可见</bubble></think>旁白<bubble>你好</bubble>"
        "<bubble>生成回复</bubble><bubble>在吗</bubble>",
    ))
    _seed(core)
    core.raw_log.append("user", "快照之后才到达")
    before = core.raw_log.path.read_bytes()
    ctx, reply = core._generate_host_turn(PROACTIVE, last_msg_id=2)
    # low 档 Thinking 打开时，静态头按既有 B6 口径追加输出契约，其余部分逐字节不变。
    guarded_header = HEADER + BUBBLE_CONTRACT
    assert core.client.call_log == [(guarded_header, tuple(ctx.history), ctx.user_text)] * 2
    assert ctx.window_msg_ids == (1, 2)
    assert "快照之后才到达" not in ctx.user_text
    assert core.raw_log.path.read_bytes() == before
    assert reply == "你好|||在吗"
    _assert_commit(core, before, core._commit_host_turn(ctx, reply), reply)


def test_default_request_is_not_executable(make_core):
    core = make_core()
    _seed(core)
    before = core.raw_log.path.read_bytes()
    with pytest.raises(CoreError):
        core._generate_host_turn(HostTurnRequest())
    assert core.client.calls == 0
    assert core.raw_log.path.read_bytes() == before


@pytest.mark.parametrize("when", ["before", "during_chat"])
def test_cancelled_host_generation_returns_no_result(make_core, monkeypatch, when):
    core = make_core()
    _seed(core)
    before = core.raw_log.path.read_bytes()
    cancel = Event()
    chat = core.client.chat

    def cancel_during_chat(**kwargs):
        cancel.set()
        return chat(**kwargs)

    if when == "before":
        cancel.set()
    else:
        monkeypatch.setattr(core.client, "chat", cancel_during_chat)
    assert core._generate_host_turn(PROACTIVE, cancel=cancel) is None
    assert core.client.calls == (0 if when == "before" else 1)
    assert core.raw_log.path.read_bytes() == before


@pytest.mark.parametrize("failure", ["model", "append"])
def test_host_failure_propagates_without_local_error_log(make_core, monkeypatch, caplog, failure):
    core = make_core()
    _seed(core)
    before = core.raw_log.path.read_bytes()
    caplog.clear()
    if failure == "model":
        failing = Mock(side_effect=LLMError("model failed"))
        monkeypatch.setattr(core.client, "chat", failing)
        with pytest.raises(CoreError, match="model failed"):
            core._generate_host_turn(PROACTIVE)
    else:
        ctx, reply = core._generate_host_turn(PROACTIVE)
        failing = Mock(side_effect=RawLogError("append failed"))
        monkeypatch.setattr(core.raw_log, "append", failing)
        with pytest.raises(CoreError, match="append failed"):
            core._commit_host_turn(ctx, reply, scene=SCENE)
    failing.assert_called_once()
    assert core.raw_log.path.read_bytes() == before
    assert not [record for record in caplog.records if record.levelno >= logging.ERROR]


def test_outbound_message_legacy_positional_arguments():
    text_only = OutboundMessage("正文")
    assert (text_only.text, text_only.media, text_only.scene) == ("正文", (), "")
    with_media = OutboundMessage("正文", ("fixture.png",))
    assert (with_media.text, with_media.media, with_media.scene) == ("正文", ("fixture.png",), "")


@pytest.mark.parametrize("replies", [
    pytest.param((
        "<bubble>让我看看历史</bubble>", "旁白</think><bubble>生成回复</bubble>",
    ), id="polluted-bubbles-and-think-residue"),
    pytest.param((
        "turn_context 内部核查", "让我看看历史",
    ), id="untagged-internal-narration"),
])
def test_host_guard_double_rejection_is_silent_and_reuses_snapshot(make_core, caplog, replies):
    core = make_core(thinking_effort="low", replies=replies)
    _seed(core)
    before = core.raw_log.path.read_bytes()
    caplog.clear()
    with pytest.raises(CoreError, match="reply rejected by output guard"):
        core._generate_host_turn(PROACTIVE)
    assert core.client.calls == 2
    assert core.client.call_log == [core.client.call_log[0]] * 2
    assert core.raw_log.path.read_bytes() == before
    assert not [record for record in caplog.records
                if record.name == "app.core" and record.levelno >= logging.WARNING]


@pytest.mark.parametrize("trigger", ["max_consecutive_failures", "timeout"])
def test_host_generation_isolates_fallback_threshold_and_notice(make_core, caplog, trigger):
    fallback = Mock()
    fallback.call_log = []
    fallback.chat = Mock(return_value="fallback must not be used")
    # 宿主阶段预置一对足以触发超时的时间；宿主回合若读取时钟就会立刻露出破绽。
    clock = Mock(side_effect=[100.0, 100.0 + 60.5] if trigger == "timeout" else [100.0, 100.0])
    core = make_core(replies=("普通回复",), fallback_client=fallback, monotonic=clock)
    _enable_fallback(
        core, timeout_seconds=60,
        max_consecutive_failures=3 if trigger == "timeout" else 1,
    )
    notifications = []
    core.on_fallback = lambda: notifications.append(core.fallback_active)
    core.fallback_active = 0
    core._consecutive_main_failures = 1 if trigger == "timeout" else 0
    _seed(core)
    before = core.raw_log.path.read_bytes()
    failures_before = core._consecutive_main_failures
    primary_error = LLMError("primary failed")
    core.client.chat = Mock(side_effect=[primary_error, "普通回复"])
    caplog.clear()
    with pytest.raises(CoreError, match="^primary failed$") as caught:
        core._generate_host_turn(PROACTIVE)
    assert caught.value.__cause__ is primary_error
    assert core.client.chat.call_count == 1
    # 宿主回合直连主模型：既不计时，也绝不触碰兜底客户端。
    assert clock.call_count == 0
    fallback.chat.assert_not_called()
    assert notifications == []
    assert core.fallback_active == 0
    assert core._consecutive_main_failures == failures_before
    assert core.raw_log.path.read_bytes() == before
    assert "Main chat switched to fallback model" not in caplog.text
    assert not [record for record in caplog.records
                if record.name == "app.core" and record.levelno >= logging.WARNING]

    # 失败宿主回合之后，普通回合仍走主模型且正常落盘，不继承任何宿主状态。
    clock.side_effect = [200.0, 200.0 + 1.0]
    assert core.handle_turn("普通输入") == ["普通回复"]
    assert core.client.chat.call_count == 2
    assert clock.call_count == 2
    fallback.chat.assert_not_called()
    assert notifications == []
    assert core.fallback_active == 0
    assert core._consecutive_main_failures == 0
    assert "Main chat switched to fallback model" not in caplog.text
    rows = [json.loads(line) for line in core.raw_log.path.read_text(encoding="utf-8").splitlines()]
    assert [(row["role"], row["text"]) for row in rows[-2:]] == [
        ("user", "普通输入"), ("assistant", "普通回复"),
    ]


def test_host_generation_restores_pending_rich_request_and_uses_plain_chat(make_core):
    core = make_core(replies=("宿主回复", "普通回复"))
    rich_request = ({"kind": "image", "data": b"fixture-image", "mime": "image/png"},)
    core._rich_request = rich_request
    core.client.chat_rich = Mock(side_effect=AssertionError("host turn must not use rich media"))
    _seed(core)
    before = core.raw_log.path.read_bytes()
    ctx, reply = core._generate_host_turn(PROACTIVE)
    assert core._rich_request is rich_request
    assert core.client.call_log == [(HEADER, tuple(ctx.history), ctx.user_text)]
    assert not core.client.rich_calls
    core.client.chat_rich.assert_not_called()
    _assert_commit(core, before, core._commit_host_turn(ctx, reply), "宿主回复")
    assert core._rich_request is rich_request

    # 普通回合仍按既有契约忽略挂起的富媒体请求，宿主回合也没有消费或改变它。
    assert core.handle_turn("普通输入") == ["普通回复"]
    assert core._rich_request is rich_request
    assert not core.client.rich_calls
    core.client.chat_rich.assert_not_called()


def test_ordinary_turn_still_uses_fallback_when_both_models_fail(make_core):
    primary_error = LLMError("primary failed")
    fallback_error = LLMError("fallback failed", kind="quota")
    fallback = Mock(calls=0)
    fallback.call_log = []
    fallback.chat = Mock(side_effect=fallback_error)
    fallback.calls = 0
    core = make_core(fallback_client=fallback, monotonic=lambda: 0.0)
    _enable_fallback(core, max_consecutive_failures=1)
    core.client.chat = Mock(side_effect=primary_error)
    core.on_fallback = Mock()
    with pytest.raises(LLMError, match="^fallback failed$") as caught:
        core.handle_turn("普通输入")
    assert caught.value is fallback_error
    assert core.client.chat.call_count == 1
    fallback.chat.assert_called_once()
    core.on_fallback.assert_called_once()
    assert core.fallback_active == 1
    assert core._consecutive_main_failures == 1
