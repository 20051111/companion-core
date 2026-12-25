"""Offline Stage 5 acceptance tests for the conversation core and CLI."""

import ast
import hashlib
import inspect
import io
import json
import logging
import random
import re
import threading
import time
from contextlib import ExitStack
from dataclasses import replace
from types import SimpleNamespace

import pytest
import yaml

from app import cli_chat, core as core_module
from app.config import FallbackCfg, OutputCfg, load_config
from app.context_builder import ContextBuilder
from app.core import CompanionCore, CoreError, configure, handle_turn, sanitize_reply, split_bubbles

from app.embedder import FakeEmbedder
from app.host_turn import HostTurnRequest
from app.llm import FakeClient, GeminiClient, LLMError, OpenAICompatClient
from app.memory_pager import MemoryPager, estimate_tokens
from app.rawlog import RawLog, RawLogError, RawMessage
from app.retrieval import Retriever
from app.store import Store


def _clock() -> int:
    return 1765121400


def _write_profiles(directory):
    directory.mkdir(parents=True)
    (directory / "SOUL.md").write_text("静态角色", encoding="utf-8")
    (directory / "USER.md").write_text("静态档案", encoding="utf-8")


def _read_jsonl(raw_log):
    return [json.loads(line) for line in raw_log.path.read_text(encoding="utf-8").splitlines()]


_HISTORY_STAMP_RE = re.compile(r"^\[\d{2}-\d{2} \d{2}:\d{2}(?: · 距上一条 [^\]]*)?\] ")


def _strip_history_stamp(text: str, role: str = "user") -> str:
    """Remove the B1.5 time anchor from a *user* history row only.

    Assistant rows are never stamped (spec red line), so they pass through byte-for-byte:
    stripping them too would mask a violation instead of catching it.
    """
    if role != "user":
        return text
    return _HISTORY_STAMP_RE.sub("", text, count=1)


def _strip_history_item(item: dict) -> dict:
    """``{"role","text"}`` history row with the user time anchor removed; assistant rows unchanged."""
    return {**item, "text": _strip_history_stamp(item["text"], item["role"])}


@pytest.fixture
def make_core(tmp_path, example_yaml_path):
    with ExitStack() as stack:
        def build(name="core", *, replies=("ok|||fine",), purify_replies=("[]",), full_window=False,
                  thinking_effort="none", **core_kwargs):
            root = tmp_path / name
            profiles = root / "profiles"
            _write_profiles(profiles)
            cfg = load_config(example_yaml_path, repo_root=root)
            # B6 (方案 A): "none" pins the legacy reply path these tests were written against;
            # guarded-mode tests opt in explicitly with thinking_effort="low".
            cfg = replace(cfg, models=replace(cfg.models, main_chat_thinking_effort=thinking_effort))
            raw_log = RawLog(profiles / "raw_logs.jsonl", clock=_clock)
            if full_window:
                for index, role in enumerate(("user", "assistant", "user", "assistant")):
                    raw_log.append(role, f"message {index}:" + " word" * 38)
                cfg = replace(cfg, window=replace(cfg.window, hard_limit_tokens=50, evict_target_tokens=20))
            store = stack.enter_context(Store(root / "episodic.db", categories=cfg.pager.categories, clock=_clock))
            embedder = FakeEmbedder(8)
            client = FakeClient(replies)
            purify_client = FakeClient(purify_replies)
            retriever = Retriever(store=store, embedder=embedder, retrieval_cfg=cfg.retrieval, clock=_clock)
            context_builder = ContextBuilder(
                raw_log=raw_log, store=store, retriever=retriever, memory_dir=profiles,
                timezone_name=cfg.timezone, clock=_clock,
                bubble_contract=thinking_effort != "none",
            )
            pager = MemoryPager(
                raw_log=raw_log, store=store, embedder=embedder, client=purify_client,
                config=cfg, clock=_clock, purify_instruction=cli_chat.PURIFY_INSTRUCTION,
            )
            return CompanionCore(
                config=cfg, raw_log=raw_log, store=store, retriever=retriever,
                context_builder=context_builder, client=client, pager=pager, purify_client=purify_client,
                **core_kwargs,
            )

        yield build


def test_handle_turn_signature_contract(make_core):
    signature = inspect.signature(handle_turn)
    assert str(signature) == "(text: str, media: list | None = None) -> list[str]"
    core = make_core(replies=("ok", "ok"))
    assert inspect.signature(core.handle_turn) == signature
    assert core.handle_turn("hi", media=None) == core.handle_turn("hi", media=[]) == ["ok"]
    assert [line["media_refs"] for line in _read_jsonl(core.raw_log)] == [[], [], [], []]


def test_four_phase_methods_match_handle_turn_side_effects(make_core):
    baseline = make_core("baseline")
    phased = make_core("phased", clock=_clock)
    query = "offline query & context"
    refs = ["fixture.png"]
    vector = FakeEmbedder(8).embed([query])[0]
    for core in (baseline, phased):
        core.raw_log.append("user", "earlier question")
        core.raw_log.append("assistant", "earlier answer")
        core.store.insert("fixture memory", vector)

    assert baseline.handle_turn(query, media=refs) == ["ok", "fine"]
    phased.ingest_user(query, media=refs)
    ctx = phased.prepare(query)
    assert ctx is not None and ctx.recalled_ids
    phased.commit(ctx, phased.generate(ctx))

    baseline_logs = _read_jsonl(baseline.raw_log)
    phased_logs = _read_jsonl(phased.raw_log)
    assert len(baseline_logs) == len(phased_logs) == 4
    assert baseline_logs == phased_logs
    assert len(baseline.client.call_log) == len(phased.client.call_log) == 1
    assert baseline.client.call_log == phased.client.call_log


def test_prepare_is_read_only_and_commit_defers_mark_accessed(make_core):
    query = "query"
    vector = FakeEmbedder(8).embed([query])[0]
    deferred = make_core("deferred", clock=_clock)
    immediate = make_core("immediate")
    deferred_id = deferred.store.insert("fixture memory", vector)
    immediate_id = immediate.store.insert("fixture memory", vector)
    assert deferred.store.get(deferred_id).access_count == 0
    assert immediate.store.get(immediate_id).access_count == 0

    ctx = deferred.prepare(query)
    assert ctx is not None and ctx.recalled_ids == (deferred_id,)
    assert deferred.store.get(deferred_id).access_count == 0
    deferred.commit(ctx, "reply")
    assert deferred.store.get(deferred_id).access_count == 1

    ctx = immediate.prepare(query, mark_accessed=True)
    assert ctx is not None and ctx.recalled_ids == (immediate_id,)
    assert immediate.store.get(immediate_id).access_count == 1


def test_prepare_returns_none_when_cancelled(make_core):
    core = make_core()
    cancel = threading.Event()
    cancel.set()
    assert core.prepare("x", cancel=cancel) is None
    assert core.client.calls == 0
    assert core.raw_log.read_all() == []


def test_generate_checks_cancel_before_llm_call(make_core):
    core = make_core()
    ctx = core.prepare("x")
    assert ctx is not None
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(CoreError, match="turn cancelled"):
        core.generate(ctx, cancel=cancel)
    assert core.client.calls == 0


class _ScriptedChat:
    def __init__(self, *outcomes):
        self._outcomes = iter(outcomes)
        self.call_log = []

    def chat(self, *, system_instruction, history, user_text):
        self.call_log.append((system_instruction, tuple(history), user_text))
        outcome = next(self._outcomes)
        if isinstance(outcome, LLMError):
            raise outcome
        return outcome


_FALLBACK_SLOT = {
    "enabled": True, "model": "test-fallback", "endpoint": "https://example.invalid/v1",
    "api_key": "unused-fixture-key",
}


def _enable_fallback(core, **overrides):
    core.config = replace(core.config, fallback=FallbackCfg(**(_FALLBACK_SLOT | overrides)))


def test_default_fallback_disabled_preserves_handle_turn_bytes(make_core, caplog):
    def unexpected_clock():
        pytest.fail("A disabled fallback must not time primary calls")

    reply = " \u3000原文 |\r\n第二行\r\n\r\n第二条 \u3000"
    fallback = FakeClient(("unused",))
    core = make_core(replies=(reply,), fallback_client=fallback, monotonic=unexpected_clock)
    assert core.config.fallback.enabled is False

    assert [bubble.encode("utf-8") for bubble in core.handle_turn("你好")] == [
        "原文 |\r\n第二行".encode("utf-8"), "第二条".encode("utf-8"),
    ]
    assert _read_jsonl(core.raw_log)[-1]["text"].encode("utf-8") == reply.encode("utf-8")
    assert fallback.calls == 0
    stats = core.stats()
    assert stats["fallback_active"] == 0
    assert all(type(value) is int for value in stats.values())
    assert not [record for record in caplog.records if record.levelno >= logging.WARNING]


def test_fallback_retries_when_primary_reaches_failure_limit(make_core, caplog):
    error = LLMError("primary failed")
    fallback = FakeClient(("兜底|||第一条", "兜底第二条"))
    core = make_core(fallback_client=fallback, monotonic=lambda: 0.0)
    _enable_fallback(core, max_consecutive_failures=2)
    core.client = primary = _ScriptedChat(error, error)
    core.raw_log.append("user", "earlier question")
    core.raw_log.append("assistant", "earlier reply")

    with pytest.raises(LLMError) as caught:
        core.handle_turn("first failure")
    assert caught.value is error
    assert len(primary.call_log) == 1 and fallback.calls == 0
    assert core.stats()["fallback_active"] == 0

    # Exactly N failures: a strict > here would incorrectly raise on this turn.
    assert core.handle_turn("retry this turn", media=["fixture.png"]) == ["兜底", "第一条"]
    assert len(primary.call_log) == 2 and fallback.calls == 1
    assert primary.call_log[-1][1]  # Compare a request with a nonempty history.
    assert fallback.call_log[0] == primary.call_log[-1]
    assert core.handle_turn("next turn") == ["兜底第二条"]
    assert len(primary.call_log) == 2 and fallback.calls == 2
    active = core.stats()["fallback_active"]
    assert type(active) is int and active == 1
    assert [(row["role"], row["text"], row["media_refs"]) for row in _read_jsonl(core.raw_log)[2:]] == [
        ("user", "first failure", []), ("user", "retry this turn", ["fixture.png"]),
        ("assistant", "兜底|||第一条", []), ("user", "next turn", []), ("assistant", "兜底第二条", []),
    ]
    assert [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING] == [
        "Main chat switched to fallback model",
    ]


@pytest.mark.parametrize(("elapsed", "primary_error", "switched"), [
    (59.5, False, False), (60.0, False, False), (60.5, False, True),
    (60.0, True, False), (60.5, True, True),
])
def test_fallback_uses_independent_single_call_timeout(make_core, elapsed, primary_error, switched):
    ticks = iter((100.0, 100.0 + elapsed))
    fallback = FakeClient(("fallback reply",))
    core = make_core(fallback_client=fallback, monotonic=lambda: next(ticks))
    _enable_fallback(core, timeout_seconds=60, max_consecutive_failures=2)
    error = LLMError("primary failed")
    core.client = primary = _ScriptedChat(error if primary_error else "primary reply")

    if primary_error and not switched:
        with pytest.raises(LLMError) as caught:
            core.handle_turn("check timeout")
        assert caught.value is error
    else:
        assert core.handle_turn("check timeout") == ["fallback reply" if switched else "primary reply"]
    assert len(primary.call_log) == 1
    assert fallback.call_log == (primary.call_log if switched else [])
    assert core.stats()["fallback_active"] == int(switched)


def test_fallback_success_resets_consecutive_primary_failures(make_core):
    fallback = FakeClient(("fallback reply",))
    core = make_core(fallback_client=fallback, monotonic=lambda: 0.0)
    _enable_fallback(core, max_consecutive_failures=2)
    error = LLMError("primary failed")
    core.client = _ScriptedChat(error, "primary success", error, error)

    with pytest.raises(LLMError):
        core.handle_turn("first failure")
    assert core.handle_turn("success resets streak") == ["primary success"]
    with pytest.raises(LLMError):
        core.handle_turn("first failure after reset")
    assert fallback.calls == 0 and core.stats()["fallback_active"] == 0
    assert core.handle_turn("second failure after reset") == ["fallback reply"]
    assert fallback.calls == 1 and core.stats()["fallback_active"] == 1


@pytest.mark.parametrize("entrypoint", ["handle_turn", "generate"])
def test_fallback_failure_preserves_entrypoint_error_contract(make_core, entrypoint):
    fallback_error = LLMError("fallback failed", kind="quota")
    fallback = _ScriptedChat(fallback_error)
    core = make_core(fallback_client=fallback, monotonic=lambda: 0.0)
    _enable_fallback(core, max_consecutive_failures=1)
    core.client = primary = _ScriptedChat(LLMError("primary failed"))

    if entrypoint == "handle_turn":
        with pytest.raises(LLMError) as caught:
            core.handle_turn("chat")
        assert caught.value is fallback_error
        assert [(message.role, message.text) for message in core.history()] == [("user", "chat")]
    else:
        ctx = core.prepare("chat")
        with pytest.raises(CoreError, match="^fallback failed$") as caught:
            core.generate(ctx)
        assert caught.value.__cause__ is fallback_error
        assert core.history() == []
    assert len(primary.call_log) == 1 and fallback.call_log == primary.call_log
    assert core.stats()["fallback_active"] == 1


def test_commit_writes_assistant_log_and_defers_mark_accessed(make_core):
    core = make_core(clock=lambda: 42)
    query = "offline query"
    memory_id = core.store.insert("fixture memory", FakeEmbedder(8).embed([query])[0])
    ctx = core.prepare(query)
    assert ctx is not None and ctx.recalled_ids == (memory_id,)
    assert core.store.get(memory_id).access_count == 0

    core.commit(ctx, "raw|||reply")
    [message] = core.raw_log.read_all()
    assert (message.role, message.text) == ("assistant", "raw|||reply")
    memory = core.store.get(memory_id)
    assert memory.access_count == 1
    assert memory.last_accessed == 42

    core.commit(None, "x")
    assert core.raw_log.read_all()[-1].text == "x"
    assert core.store.get(memory_id).access_count == 1


@pytest.mark.parametrize(("output_cfg", "reply", "expected"), [
    (OutputCfg(drop_trailing_reminder=True), "辛苦啦|||早点睡", "辛苦啦"),
    (OutputCfg(), " \u3000raw|\r\n|||reply \u3000", " \u3000raw|\r\n|||reply \u3000"),
])
def test_commit_returns_the_reply_it_appended(make_core, output_cfg, reply, expected):
    core = make_core()
    core.config = replace(core.config, output=output_cfg)
    user_text = " \u3000用户 原文|\r\n "
    core.ingest_user(user_text)
    before = core.raw_log.path.read_bytes()
    ctx = core.prepare(user_text)

    committed = core.commit(ctx, reply)
    assert isinstance(committed, str)
    assert committed.encode("utf-8") == expected.encode("utf-8")
    assert core.raw_log.path.read_bytes().startswith(before)
    user, assistant = _read_jsonl(core.raw_log)
    assert (user["role"], user["text"]) == ("user", user_text)
    assert assistant["role"] == "assistant"
    assert assistant["text"].encode("utf-8") == expected.encode("utf-8")


def test_commit_updates_last_prompt_like_handle_turn(make_core):
    direct = make_core("direct")
    phased = make_core("phased")
    query = "offline query & context"
    for core in (direct, phased):
        core.raw_log.append("user", "earlier question")
        core.raw_log.append("assistant", "earlier answer")
    assert direct.handle_turn(query) == ["ok", "fine"]
    phased.ingest_user(query)
    ctx = phased.prepare(query)
    assert ctx is not None
    phased.commit(ctx, phased.generate(ctx))

    preview = phased.prompt_preview()
    assert preview == direct.prompt_preview()
    for core in (direct, phased):
        system_instruction, history, user_text = core.client.call_log[-1]
        assert core.prompt_preview() == {
            "system_instruction": system_instruction,
            "history": list(history),
            "user_text": user_text,
            "tags": ["soul", "user_profile", "recalled_memories", "turn_context"],
        }
    assert preview["user_text"].endswith("offline query &amp; context")
    before = _read_jsonl(phased.raw_log)
    phased.prompt_preview()
    assert _read_jsonl(phased.raw_log) == before  # Preview is read-only.


def test_commit_with_none_ctx_clears_last_prompt(make_core):
    core = make_core()
    core.handle_turn("a")
    assert core.prompt_preview()["user_text"].endswith("a")
    log_before = _read_jsonl(core.raw_log)

    core.commit(None, "x")
    preview = core.prompt_preview()
    # Empty input: the assembled text ends right after the turn_context block, i.e. its last line is "".
    assert preview["user_text"].endswith("</turn_context>\n")
    assert preview["user_text"].split("\n")[-1] == ""
    system_instruction, _, _ = core.client.call_log[-1]
    assert preview["system_instruction"] == system_instruction
    expected_history = [{"role": m.role, "text": m.text} for m in core.raw_log.read_all()]
    stripped_history = [_strip_history_item(item) for item in preview["history"]]
    assert stripped_history == expected_history
    assert stripped_history[-1] == {"role": "assistant", "text": "x"}
    assert core.client.calls == 1  # The preview never calls the model.
    assert _read_jsonl(core.raw_log) == log_before + [dict(log_before[-1], msg_id=3, role="assistant", text="x")]

    core.ingest_user("b")
    ctx = core.prepare("b")
    assert ctx is not None
    expected = {"system_instruction": ctx.system_instruction, "history": list(ctx.history),
                "user_text": ctx.user_text,
                "tags": ["soul", "user_profile", "recalled_memories", "turn_context"]}
    core.commit(ctx, "b-reply")
    assert core.prompt_preview() == expected
    assert expected["user_text"].endswith("b")
    assert [_strip_history_item(item) for item in expected["history"]] == [
        {"role": m.role, "text": m.text} for m in core.raw_log.read_all()[:3]
    ]
    assert [m.text for m in core.raw_log.read_all()] == ["a", "ok|||fine", "x", "b", "b-reply"]


def test_clock_default_is_wall_time(make_core):
    now = make_core()._now()
    assert isinstance(now, int)
    assert abs(now - time.time()) < 5
    assert make_core("injected", clock=lambda: 42)._now() == 42


def test_split_bubbles_rules():
    cases = {
        "a|||||b": ["a", "b"], "a|||b|||c": ["a", "b", "c"], "hello": ["hello"],
        "": [], "|||": [], "  x ||| y  ": ["x", "y"], "|||  ||| x | y || z |||": ["x | y || z"],
        "第一段\n|||第二段": ["第一段", "第二段"],
        "第一段\n\n第二段": ["第一段", "第二段"],
        "第一段\n\n\n第二段": ["第一段", "第二段"],
        "标题\n- 项目一\n- 项目二": ["标题\n- 项目一\n- 项目二"],
        "a\n \n\t\n\nb": ["a", "b"],
        "a\n\n|||\n\nb": ["a", "b"],
        "a\nb\n\nc": ["a\nb", "c"],
        "第一段\r\n\r\n第二段": ["第一段", "第二段"],
        "a\r\nb\r\n\r\nc": ["a\r\nb", "c"],
        "a\r\n\r\n\r\nb": ["a", "b"],
        "a\r\n\nb": ["a", "b"],
        "a\n\r\nb": ["a", "b"],
        "a\r\nb": ["a\r\nb"],  # a single CRLF is not a split point
        "a\rb": ["a\rb"],  # lone CR is out of scope
        "a\rb\rc": ["a\rb\rc"],
    }
    for text, expected in cases.items():
        assert split_bubbles(text) == expected


@pytest.mark.parametrize(("text", "expected"), [
    ("", []), ("|||", []), ("\r\n\r\n", []), (" \u3000\t", []),
    ("你好", ["你好"]), (" a ", ["a"]), ("\u3000a\u3000", ["a"]),
    ("a|||b", ["a", "b"]), ("a||||b", ["a", "b"]), ("|||a|||", ["a"]),
    ("a|", ["a|"]), ("a | b", ["a | b"]), ("a || b", ["a || b"]),
    ("a\nb", ["a\nb"]), ("a\r\nb", ["a\r\nb"]), ("a\r\nb\r\n\r\nc", ["a\r\nb", "c"]),
    ("a\n\nb", ["a", "b"]), ("a\rb", ["a\rb"]),
    ("lo-fi 歌单|||辛苦啦|||早点睡", ["lo-fi 歌单", "辛苦啦", "早点睡"]),
    (" \u3000早 上|好\r\n||| \u3000later\u3000 ", ["早 上|好", "later"]),
])
def test_sanitize_reply_defaults_preserve_legacy_bytes(make_core, text, expected):
    assert sanitize_reply(text, OutputCfg()).encode("utf-8") == text.encode("utf-8")
    core = make_core(replies=(text,))
    core.pager = SimpleNamespace(evict=lambda: None)
    assert core.handle_turn("query") == expected
    assert _read_jsonl(core.raw_log)[-1]["text"].encode("utf-8") == text.encode("utf-8")


def test_sanitize_reply_strip_bubbles():
    text = " \u3000a | b\nline\u3000||| \t |||\u3000前几 天 \r\n"
    assert sanitize_reply(text, OutputCfg(strip_bubbles=True)) == "a | b\nline|||前几 天"


@pytest.mark.parametrize("blank_line", ["\n\n", "\r\n\r\n", "\n\r\n"])
def test_sanitize_reply_collapse_inner_newlines_keeps_two_bubbles(blank_line):
    text = f"\u3000第一\r\n行\n接着说 {blank_line}\t第二\n条\u3000"
    cleaned = sanitize_reply(text, OutputCfg(collapse_inner_newlines=True))
    assert cleaned == "第一行接着说|||第二条"
    assert split_bubbles(cleaned) == ["第一行接着说", "第二条"]


@pytest.mark.parametrize(("text", "expected"), [
    ("a|", "a"), ("a|||b", "a|||b"), ("a||||b", "a|||b"), ("a | b", "a  b"),
    ("a||b", "ab"), ("a\x00|b|||c", "a\x00b|||c"),
])
def test_sanitize_reply_drop_lone_pipes(text, expected):
    assert sanitize_reply(text, OutputCfg(drop_lone_pipes=True)) == expected


@pytest.mark.parametrize(("text", "expected"), [
    ("前几 天", "前几天"), ("前几\u3000 天", "前几天"),
    ("Ca2+ 中和", "Ca2+ 中和"), ("lo-fi 歌单", "lo-fi 歌单"),
    ("kitten 的向量", "kitten 的向量"), ("R-M 系统", "R-M 系统"), ("（无）", "（无）"),
    ("（ 无 ）", "（ 无 ）"), ("中\t文", "中\t文"),
])
def test_sanitize_reply_drop_cjk_inner_spaces(text, expected):
    assert sanitize_reply(text, OutputCfg(drop_cjk_inner_spaces=True)).encode("utf-8") == expected.encode("utf-8")


@pytest.mark.parametrize(("text", "expected"), [
    ("辛苦啦|||早点睡", ["辛苦啦"]), ("早点睡", ["早点睡"]),
    ("辛苦啦|||\u3000快去吧！?～ ", ["辛苦啦"]), ("辛苦啦|||赶紧休息", ["辛苦啦"]),
    ("辛苦啦|||多穿一点", ["辛苦啦"]), ("辛苦啦|||回来跟我说一声", ["辛苦啦"]),
    ("辛苦啦|||回来再聊", ["辛苦啦"]), ("辛苦啦|||说一声就好", ["辛苦啦"]),
    ("辛苦啦|||跟我汇报一下", ["辛苦啦"]), ("辛苦啦|||回来汇报一下", ["辛苦啦"]),
    ("辛苦啦|||我走了", ["辛苦啦", "我走了"]), ("辛苦啦|||别难过，我陪你", ["辛苦啦", "别难过，我陪你"]),
    ("辛苦啦|||记得喝水", ["辛苦啦", "记得喝水"]), ("辛苦啦|||注意保暖", ["辛苦啦", "注意保暖"]),
    ("辛苦啦|||小心着凉", ["辛苦啦", "小心着凉"]), ("早点睡|||晚安", ["早点睡", "晚安"]),
    ("好|||快去吧|||早点睡", ["好", "快去吧"]), (" |||早点睡|||\u3000", ["早点睡"]),
    ("赶紧休息|||晚安|||早点睡", ["赶紧休息", "晚安"]), ("快去吧|||早点睡", ["快去吧"]),
])
def test_sanitize_reply_drop_trailing_reminder(text, expected):
    assert sanitize_reply(text, OutputCfg(drop_trailing_reminder=True)) == "|||".join(expected)


@pytest.mark.parametrize(("output_cfg", "reply", "expected"), [
    (OutputCfg(strip_bubbles=True), " a\r\n\r\nb |||   ", ["a", "b"]),
    (OutputCfg(collapse_inner_newlines=True), " a\r\nb\n\n c ", ["ab", "c"]),
    (OutputCfg(collapse_inner_newlines=True), "a| ||\n|b", ["a", "b"]),
    (OutputCfg(drop_lone_pipes=True), " a | b||||c| ", ["a  b", "c"]),
    (OutputCfg(drop_cjk_inner_spaces=True), " 前几 天\n\n lo-fi 歌单 ", ["前几天", "lo-fi 歌单"]),
    (OutputCfg(drop_trailing_reminder=True), " 辛苦啦\r\n\r\n 早点睡 ", ["辛苦啦"]),
    (OutputCfg(drop_lone_pipes=True, drop_trailing_reminder=True), "|| |||早点睡", ["早点睡"]),
    (OutputCfg(strip_bubbles=True, collapse_inner_newlines=True, drop_lone_pipes=True,
               drop_cjk_inner_spaces=True, drop_trailing_reminder=True),
     " \u3000前几 天\r\n的事 |\n\n lo-fi 歌单|||| 早点睡！ ", ["前几天的事", "lo-fi 歌单"]),
    (OutputCfg(drop_lone_pipes=True), " ||  |||\u3000", []),
])
def test_handle_turn_sanitized_reply_log_matches_bubbles(make_core, output_cfg, reply, expected):
    core = make_core(replies=(reply,))
    core.config = replace(core.config, output=output_cfg)
    core.pager = SimpleNamespace(evict=lambda: None)
    user_text = " \u3000我的 | 问 题\r\n "
    bubbles = core.handle_turn(user_text)
    assert bubbles == expected
    user, assistant = _read_jsonl(core.raw_log)
    assert (user["role"], user["text"]) == ("user", user_text)
    assert (assistant["role"], assistant["text"]) == ("assistant", "|||".join(bubbles))


def test_handle_turn_cleanup_keeps_rawlog_error_for_non_string_reply(make_core):
    core = make_core()
    core.config = replace(core.config, output=OutputCfg(strip_bubbles=True))
    core.client = SimpleNamespace(chat=lambda **_: None)
    with pytest.raises(CoreError, match="^text must be a string$"):
        core.handle_turn("query")
    assert [row["role"] for row in _read_jsonl(core.raw_log)] == ["user"]


def _lf_only_reference(text: str) -> list[str]:
    """Executable definition of the pre-S5.21 implementation (LF only)."""
    normalized = re.sub(r"\n{2,}", "|||", text)
    return [bubble for part in re.split(r"\|{3,}", normalized) if (bubble := part.strip())]


def test_split_bubbles_lf_only_matches_reference():
    # Zero-regression half of the invariant; holds for the current (unchanged) implementation.
    rng = random.Random(20261209)
    for _ in range(2000):
        text = "".join(rng.choice("ab\n| ") for _ in range(rng.randint(0, 24)))
        assert "\r" not in text
        assert split_bubbles(text) == _lf_only_reference(text), text


def test_split_bubbles_crlf_invariant():
    # One CRLF counts as one newline unit: two adjacent units separate bubbles and nothing else
    # is rewritten. The reference is the pre-S5.21 LF-only rule applied after CRLF -> LF, not the
    # new rule (a lone \r between two units would otherwise count differently after normalising).
    rng = random.Random(20261209)
    tokens = ("\r\n", "\n", "\r", "a", "b", "|||", " ")
    for _ in range(2000):
        text = "".join(rng.choice(tokens) for _ in range(rng.randint(0, 24)))
        normalized = text.replace("\r\n", "\n")
        assert [b.replace("\r\n", "\n") for b in split_bubbles(text)] == _lf_only_reference(normalized), text


def test_split_bubbles_crlf_end_to_end(make_core):
    original = "第一段\r\n\r\n第二段"
    core = make_core(replies=(original,))
    assert core.handle_turn("hi") == ["第一段", "第二段"]
    [user, assistant] = _read_jsonl(core.raw_log)
    assert assistant["text"] == original  # D12: the raw log keeps the model's bytes verbatim.
    assert cli_chat.format_replay(core.raw_log.read_all(), "TA", "你") == ["你：hi", "TA：第一段", "TA：第二段"]


def test_log_double_write_and_d12_raw_reply(make_core):
    original_reply = "  first|||||second\n"
    core = make_core(replies=(original_reply,))
    text = "  刚到家 & 喝杯水  "
    assert core.raw_log.read_all() == []
    assert core.handle_turn(text) == ["first", "second"]
    user, assistant = _read_jsonl(core.raw_log)
    assert [user["role"], assistant["role"]] == ["user", "assistant"]
    assert [user["msg_id"], assistant["msg_id"]] == [1, 2]
    assert user["text"] == text
    assert assistant["text"] == original_reply
    _, history, user_text = core.client.call_log[0]
    assert history == ()
    assert "<recalled_memories>" in user_text
    assert user_text.endswith("  刚到家 &amp; 喝杯水  ")


def test_media_refs_passthrough(make_core):
    core = make_core(replies=("ok", "ok", "ok"))
    refs = ["memory/media/a.png"]  # Opaque paths, not opened by the core.
    core.handle_turn("图", media=refs)
    core.handle_turn("无图")
    core.handle_turn("空图", media=[])
    lines = _read_jsonl(core.raw_log)
    assert [line["media_refs"] for line in lines[::2]] == [refs, [], []]
    assert [line["media_refs"] for line in lines[1::2]] == [[], [], []]


@pytest.mark.parametrize("entrypoint", ["handle_turn", "ingest_user"])
@pytest.mark.parametrize("mixed", [False, True], ids=["all-invalid", "mixed"])
def test_enabled_user_entrypoints_filter_refs_before_append(make_core, caplog, entrypoint, mixed):
    core = make_core()
    core.config = replace(core.config, media=replace(core.config.media, enabled=True))
    safe = ["profiles/media/2020-01-01/abcdef012345.png", r"D:\sandbox\media\图.png"] if mixed else []
    unsafe = ["https://example.invalid/image.png?rkey=SECRET-URL", "rkey=SECRET-KEY",
              "base64,cHJpdmF0ZQ==", "data:image/png;base64,c2VjcmV0"]
    refs = [unsafe[0], *safe[:1], *unsafe[1:], *safe[1:]]
    caplog.set_level(logging.DEBUG, logger="app")
    if entrypoint == "handle_turn":
        assert core.handle_turn("用户正文", media=refs) == ["ok", "fine"]
        assert core.client.calls == 1 and not core.client.rich_calls
        assert core.client.call_log[0][2].splitlines()[-1] == "用户正文"
        assert [row["media_refs"] for row in _read_jsonl(core.raw_log)] == [safe, []]
    else:
        message = core.ingest_user("用户正文", media=refs)
        assert message.media_refs == tuple(safe)
        assert core.raw_log.read_all() == [message] and core.client.calls == 0

    raw = core.raw_log.path.read_bytes()
    user = json.loads(raw.splitlines()[0])
    assert (user["role"], user["text"], user["media_refs"]) == ("user", "用户正文", safe)
    warning, = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert not warning.exc_info
    for forbidden in (*unsafe, "example.invalid", "SECRET-", "rkey=", "base64,", "cHJpdmF0ZQ", "c2VjcmV0"):
        assert forbidden.encode() not in raw
        assert forbidden not in caplog.text
    assert all(value not in caplog.text for value in ("用户正文", *safe))


@pytest.mark.parametrize(("refs", "error"), [
    (["data:image/png;base64,AAAA"], "Base64 data is not allowed in raw logs"),
    ([""], "media_refs must contain non-empty strings"),
    ([None], "media_refs must contain non-empty strings"),
    ("fixture.png", "media_refs must be a list of strings"),
])
def test_disabled_user_entrypoints_preserve_rawlog_validation(make_core, refs, error):
    core = make_core()
    assert not core.config.media.enabled
    with pytest.raises(RawLogError, match=f"^{error}$"):
        core.ingest_user("图", media=refs)
    with pytest.raises(CoreError, match=f"^{error}$") as caught:
        core.handle_turn("图", media=refs)
    assert isinstance(caught.value.__cause__, RawLogError)
    assert not core.raw_log.read_all() and core.client.calls == 0


def test_single_llm_call_per_turn(make_core):
    core = make_core()
    assert core.handle_turn("请记住这个上下文") == ["ok", "fine"]
    assert core.client.calls == 1
    assert core.purify_client.calls == 0


def test_configure_logging_silences_http_clients(tmp_path, example_yaml_path):
    cfg = load_config(example_yaml_path, repo_root=tmp_path)
    noisy_loggers = ("httpx", "httpcore", "openai", "urllib3")
    try:
        # The level fallback only applies to loggers that already exist.
        for name in noisy_loggers:
            logging.getLogger(name).setLevel(logging.NOTSET)
        cli_chat._configure_logging(cfg.logging)
        for name in noisy_loggers:
            assert logging.getLogger(name).level == logging.WARNING
        assert logging.getLogger("app.core").level == logging.NOTSET
    finally:
        for name in noisy_loggers:
            logging.getLogger(name).setLevel(logging.NOTSET)


def test_configure_logging_silences_httpx_family(tmp_path, example_yaml_path):
    cfg = load_config(example_yaml_path, repo_root=tmp_path)
    noisy_loggers = ("httpx", "httpx2", "httpcore", "openai", "urllib3")
    try:
        for name in noisy_loggers:
            logging.getLogger(name).setLevel(logging.NOTSET)
        cli_chat._configure_logging(cfg.logging)
        for name in noisy_loggers:
            assert logging.getLogger(name).level == logging.WARNING
        assert logging.getLogger("app.core").level == logging.NOTSET
    finally:
        for name in noisy_loggers:
            logging.getLogger(name).setLevel(logging.NOTSET)


def test_noisy_http_records_are_dropped_even_for_late_loggers():
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.addFilter(cli_chat._DropNoisyHTTP())
    handler.setLevel(logging.INFO)
    root = logging.getLogger()
    root.addHandler(handler)
    loggers = []
    try:
        for name, message in (
            ("httpx2.late", "HTTP Request: POST https://x"),
            ("httpx", "noise"),
            ("httpcore.connection", "noise"),
            ("openai._base_client", "noise"),
            ("urllib3.connectionpool", "noise"),
        ):
            logger = logging.getLogger(name)
            loggers.append(logger)
            logger.setLevel(logging.INFO)
            logger.info(message)
            assert stream.getvalue() == ""

        logger = logging.getLogger("app.core")
        loggers.append(logger)
        logger.setLevel(logging.INFO)
        logger.info("mine")
        assert "mine" in stream.getvalue()
    finally:
        root.removeHandler(handler)
        handler.close()
        for logger in loggers:
            logger.setLevel(logging.NOTSET)


def test_configure_logging_attaches_filter_to_handlers(tmp_path, example_yaml_path):
    cfg = load_config(example_yaml_path, repo_root=tmp_path)
    assert cfg.logging.file == ""
    root = logging.getLogger()
    original_handlers = root.handlers[:]
    original_level = root.level
    noisy_levels = {
        logger: logger.level
        for name, logger in root.manager.loggerDict.items()
        if name.startswith(cli_chat.NOISY_LOG_PREFIXES) and isinstance(logger, logging.Logger)
    }
    root.handlers.clear()  # basicConfig does nothing while pytest's handlers are attached.
    try:
        cli_chat._configure_logging(cfg.logging)
        assert len(root.handlers) == 1
        assert all(
            any(isinstance(f, cli_chat._DropNoisyHTTP) for f in handler.filters)
            for handler in root.handlers
        )
        assert logging.getLogger("app.core").level == logging.NOTSET
    finally:
        for handler in root.handlers:
            handler.close()
        root.handlers[:] = original_handlers
        root.setLevel(original_level)
        for logger, level in noisy_levels.items():
            logger.setLevel(level)


def test_emit_with_prompt_redraws_only_when_interactive(capsys):
    collector = []
    cli_chat.emit_with_prompt(collector.append, "hello", interactive=False, awaiting_input=True)
    assert collector == ["hello"]
    assert capsys.readouterr().out == ""

    collector.clear()
    cli_chat.emit_with_prompt(collector.append, "hello", interactive=True, awaiting_input=False)
    assert collector == ["hello"]
    assert capsys.readouterr().out == ""

    collector.clear()
    cli_chat.emit_with_prompt(collector.append, "hello", interactive=True, awaiting_input=True)
    assert collector == ["hello"]
    output = capsys.readouterr().out
    assert output.startswith("\r\033[2K") and output.endswith("你：")


def test_echo_user_line_replaces_terminal_echo_when_interactive(monkeypatch):
    captured = io.StringIO()
    got = []
    with monkeypatch.context() as patch:
        patch.setattr(cli_chat.sys, "stdout", captured)
        cli_chat.echo_user_line(got.append, "还行", user_name="小明", interactive=True)
        assert got == ["小明：还行"]
        assert captured.getvalue().startswith("\033[1A\r\033[2K")

        before = len(captured.getvalue())
        cli_chat.echo_user_line(got.append, "还行", user_name="小明", interactive=False)
        assert len(captured.getvalue()) == before
        assert got == ["小明：还行", "小明：还行"]


def test_set_interactive_toggles_flag():
    try:
        assert cli_chat._interactive is False
        cli_chat.set_interactive(True)
        assert cli_chat._interactive is True
        cli_chat.set_interactive(False)
        assert cli_chat._interactive is False
    finally:
        cli_chat.set_interactive(False)


def test_d9_log_discipline_across_app(repo_root):
    forbidden = {"loguru", "structlog", "logbook"}
    for path in (repo_root / "app").rglob("*.py"):
        source = path.read_text(encoding="utf-8")
        if path.name != "cli_chat.py":
            assert "print(" not in source, path
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Import):
                assert all(alias.name.split(".")[0] not in forbidden for alias in node.names), path
            if isinstance(node, ast.ImportFrom) and node.module:
                assert node.module.split(".")[0] not in forbidden, path


def test_evict_hook_after_reply_and_failure_isolated(make_core, caplog):
    facts = [{"channel": "event", "fact": "用户习惯睡前阅读", "category": "fact", "importance": 3}]
    success = make_core("success", full_window=True, purify_replies=(json.dumps(facts),))
    failure = make_core("failure", full_window=True, purify_replies=("bad", "bad", "bad"))
    exception = make_core("exception", full_window=True)
    observed = []

    def raise_after_reading_log():
        observed.extend(_read_jsonl(exception.raw_log))
        raise RuntimeError("pager unavailable")

    exception.pager = SimpleNamespace(evict=raise_after_reading_log)
    for core in (success, failure, exception):
        before = _read_jsonl(core.raw_log)
        assert len(before) == 4
        assert core.handle_turn("再来一句") == ["ok", "fine"]
        after = _read_jsonl(core.raw_log)
        assert len(after) == 6 and after[:4] == before
        assert [(m["msg_id"], m["role"], m["text"]) for m in after[4:]] == [
            (5, "user", "再来一句"), (6, "assistant", "ok|||fine"),
        ]
        assert core.client.calls == 1
    assert success.purify_client.calls == 1
    assert success.store.count() == len(facts)
    assert success.stats()["active_cursor_id"] > 0
    assert failure.purify_client.calls == 3
    assert failure.store.count() == 0
    assert failure.stats()["active_cursor_id"] > 0
    assert observed == _read_jsonl(exception.raw_log)
    assert "Memory paging failed after reply" in caplog.text


def test_repl_cleans_the_reply_before_splitting_for_display(make_core, monkeypatch):
    reply = " \u3000辛 苦|啦\r\n\r\n晚安|||早点睡！ "
    core = make_core(replies=(reply,))
    core.config = replace(core.config, output=OutputCfg(
        drop_cjk_inner_spaces=True, drop_lone_pipes=True, drop_trailing_reminder=True,
    ))
    split_inputs = []
    sanitized_inputs = []

    def record_split(text):
        split_inputs.append(text)
        return split_bubbles(text)

    def record_sanitize(text, output_cfg):
        sanitized_inputs.append(text)
        return sanitize_reply(text, output_cfg)

    monkeypatch.setattr(cli_chat, "_interactive", False)
    monkeypatch.setattr(cli_chat, "split_bubbles", record_split)
    monkeypatch.setattr(core_module, "sanitize_reply", record_sanitize)
    monkeypatch.setattr(cli_chat, "sanitize_reply", record_sanitize, raising=False)
    lines = iter(["user | text", "/exit"])
    output = []
    cli_chat.run_repl(core, input_fn=lambda _: next(lines), output_fn=output.append, base_window=0.0)

    assert sanitized_inputs == [reply]
    assert split_inputs == ["辛苦啦|||晚安"]
    assert output == ["TA：辛苦啦", "TA：晚安"]
    assert [(row["role"], row["text"]) for row in _read_jsonl(core.raw_log)] == [
        ("user", "user | text"), ("assistant", "辛苦啦|||晚安"),
    ]


def test_repl_displays_committed_bytes_without_dropping_second_reminder(make_core, monkeypatch):
    core = make_core(replies=(" \u3000晚安  |||  早点睡  |||  快去休息！ ",))
    core.config = replace(core.config, output=OutputCfg(strip_bubbles=True, drop_trailing_reminder=True))
    commit = core.commit
    committed = []
    shown = []

    def record_commit(ctx, reply):
        cleaned = commit(ctx, reply)
        committed.append(cleaned.encode("utf-8"))
        return cleaned

    def record_display(reply):
        shown.append(reply.encode("utf-8"))
        return split_bubbles(reply)

    monkeypatch.setattr(core, "commit", record_commit)
    monkeypatch.setattr(cli_chat, "split_bubbles", record_display)
    monkeypatch.setattr(cli_chat, "_interactive", False)
    lines = iter(["晚安", "/exit"])
    output = []
    cli_chat.run_repl(core, input_fn=lambda _: next(lines), output_fn=output.append, base_window=0.0)

    assistant = _read_jsonl(core.raw_log)[-1]
    assert assistant["role"] == "assistant"
    assert shown == committed == [assistant["text"].encode("utf-8")] == ["晚安|||早点睡".encode("utf-8")]
    assert output == ["TA：晚安", "TA：早点睡"]


@pytest.mark.parametrize("first_outcome", ["first fallback reply", LLMError("fallback failed")])
def test_repl_shows_fallback_notice_once_before_turn_output(make_core, monkeypatch, first_outcome):
    fallback = _ScriptedChat(first_outcome, "second fallback reply")
    core = make_core(fallback_client=fallback, monotonic=lambda: 0.0)
    _enable_fallback(core, max_consecutive_failures=1)
    core.client = primary = _ScriptedChat(LLMError("primary failed"))
    monkeypatch.setattr(cli_chat, "_interactive", False)
    lines = iter(["first", "/stats", "second", "/exit"])
    output = []
    cli_chat.run_repl(core, input_fn=lambda _: next(lines), output_fn=output.append, base_window=0.0)

    first_output = "错误：fallback failed" if isinstance(first_outcome, LLMError) else "TA：first fallback reply"
    assert sum("已切换兜底模型" in block for block in output) == 1
    assert output[0:2] == ["系统：已切换兜底模型", first_output]
    assert output[2].endswith("\nfallback_active: 1")
    assert output[3:] == ["TA：second fallback reply"]
    assert len(primary.call_log) == 1 and len(fallback.call_log) == 2
    assert core.on_fallback is None


def test_slash_commands_never_call_model(make_core):
    core = make_core()
    keyword = "offline diagnostic keyword"
    core.store.insert("测试记忆", FakeEmbedder(8).embed([keyword])[0])
    lines = iter(["/stats", "/evict", f"/search {keyword}", "/prompt"])
    output = []
    cli_chat.run_repl(core, input_fn=lambda _: next(lines), output_fn=output.append, base_window=0.0)
    assert core.client.calls == core.purify_client.calls == 0
    assert len(output) == 4
    assert "evict: no_boundary" in output[1]
    assert "测试记忆" in output[2] and "cosine=1.000" in output[2]
    for tag in ("soul", "user_profile", "recalled_memories", "turn_context"):
        assert f"<{tag}>" in output[3]
    assert core.raw_log.read_all() == []


def _seed_evict_boundary(core):
    for role, text in (("user", "昨天去哪了？"), ("assistant", "去了图书馆。"),
                       ("user", "今天呢？"), ("assistant", "在家读书。")):
        core.raw_log.append(role, text)


def test_core_evict_forwards_force_below_threshold(make_core):
    core = make_core(full_window=False)
    _seed_evict_boundary(core)
    assert core.evict().reason == "below_threshold"
    result = core.evict(force=True)
    assert not result.skipped and result.evicted_count > 0
    assert core.store.get_active_cursor() == result.cut.cut_msg_id
    assert str(inspect.signature(core.handle_turn)) == "(text: str, media: list | None = None) -> list[str]"


def test_evict_command_forces_below_threshold(make_core):
    facts = [{"channel": "event", "fact": "用户昨天去了图书馆", "category": "fact", "importance": 3}]
    core = make_core(purify_replies=(json.dumps(facts),))
    _seed_evict_boundary(core)
    assert not core.pager.should_evict()
    lines = iter(["/evict", "/exit"])
    output = []
    cli_chat.run_repl(core, input_fn=lambda _: next(lines), output_fn=output.append, base_window=0.0)
    [line] = output
    assert "evicted_count:" in line and "; backup: " in line
    assert core.purify_client.calls == 1
    assert core.client.calls == 0
    assert core.store.count() == len(facts)


def test_handle_turn_does_not_force_evict_below_threshold(make_core):
    core = make_core(full_window=False)
    _seed_evict_boundary(core)
    core.handle_turn("x")
    assert core.stats()["active_cursor_id"] == 0
    assert core.store.count() == 0
    assert core.purify_client.calls == 0


def test_evict_archive_pairs_cli_purify_instruction_sha(make_core):
    from pathlib import Path

    facts = [{"channel": "event", "fact": "用户在开发火星项目", "category": "fact", "importance": 4}]
    core = make_core(purify_replies=(json.dumps(facts),))
    _seed_evict_boundary(core)
    result = core.evict(force=True)
    [archive_path] = [p for p in Path(core.config.paths.memory_dir, "archive").iterdir() if p.suffix == ".json"]
    archive = json.loads(archive_path.read_text(encoding="utf-8"))
    assert archive["purify_instruction_sha"] == hashlib.sha256(cli_chat.PURIFY_INSTRUCTION.encode("utf-8")).hexdigest()[:12]
    assert archive["purify_raw"] == json.dumps(facts)
    assert archive["model"] == "fake"
    assert archive["cut_msg_id"] == result.cut.cut_msg_id
    assert [f["inserted_id"] for f in archive["facts"]] == list(result.inserted_ids)
    assert all(f["dedup"] == "insert" for f in archive["facts"])


def test_history_returns_recent_messages_oldest_first(make_core):
    core = make_core()
    for index, role in enumerate(("user", "assistant") * 3):
        core.raw_log.append(role, f"message {index}")
    assert [message.msg_id for message in core.history()] == [1, 2, 3, 4, 5, 6]
    assert [message.msg_id for message in core.history(2)] == [5, 6]


def test_history_limit_validation(make_core):
    core = make_core()
    for limit in (0, -1, True, "3"):
        with pytest.raises(CoreError, match="limit must be a positive integer"):
            core.history(limit)


def test_history_slash_command_is_read_only_and_zero_llm(make_core, monkeypatch):
    core = make_core(full_window=True)

    def blocked_evict():
        pytest.fail("History must not invoke the pager")

    monkeypatch.setattr(core.pager, "evict", blocked_evict)
    before = core.raw_log.path.read_bytes()
    lines = iter(["/history", "/history 2", "/history abc", "/exit"])
    output = []
    cli_chat.run_repl(core, input_fn=lambda _: next(lines), output_fn=output.append, base_window=0.0)
    assert core.client.calls == core.pager._client.calls == 0
    assert core.raw_log.path.read_bytes() == before
    assert len(output) == 3
    assert "#1 你" in output[0] and "#4 TA" in output[0]
    assert "#3 你" in output[1] and "#4 TA" in output[1]
    assert "#1 你" not in output[1] and "#2 TA" not in output[1]
    assert output[2].startswith("用法：")


def test_replay_prints_recent_history_before_loop(make_core):
    core = make_core()
    for index, role in enumerate(("user", "assistant", "user", "assistant")):
        core.raw_log.append(role, f"message {index}")
    before = core.raw_log.path.read_bytes()
    output = []

    cli_chat.run_repl(
        core,
        input_fn=lambda _: next(iter(["/exit"])),
        output_fn=output.append,
        replay=20,
        assistant_name="小雪",
        user_name="小明",
        base_window=0.0,
    )

    # Bannerless, id-less, timestamp-less: only the conversation itself.
    assert output == ["小明：message 0", "小雪：message 1", "小明：message 2", "小雪：message 3"]
    assert all("——" not in line and "#" not in line for line in output)
    assert core.client.calls == core.pager._client.calls == 0
    assert core.raw_log.path.read_bytes() == before


def test_replay_defaults_off_and_empty_history_silent(make_core):
    core = make_core()
    for index, role in enumerate(("user", "assistant")):
        core.raw_log.append(role, f"message {index}")
    output = []
    cli_chat.run_repl(
        core,
        input_fn=lambda _: next(iter(["/exit"])),
        output_fn=output.append,
        base_window=0.0,
    )
    assert "—— 上次的对话 ——" not in output

    empty_core = make_core("empty")
    output2 = []
    cli_chat.run_repl(
        empty_core,
        input_fn=lambda _: next(iter(["/exit"])),
        output_fn=output2.append,
        replay=20,
        base_window=0.0,
    )
    assert output2 == []


def test_with_speaker_prefixes_every_physical_line():
    assert cli_chat.with_speaker("小雪", "第一行\n第二行") == ["小雪：第一行", "小雪：第二行"]
    assert cli_chat.with_speaker("小雪", "第一行\n\n第二行") == ["小雪：第一行", "小雪：第二行"]
    assert cli_chat.with_speaker("小雪", "a\r\nb") == ["小雪：a", "小雪：b"]
    assert cli_chat.with_speaker("小雪", "") == []
    assert cli_chat.with_speaker("小雪", "  \n  ") == []
    assert cli_chat.with_speaker("A", "  缩进  ") == ["A：  缩进  "]


def test_replay_prefixes_continuation_lines(make_core):
    core = make_core()
    core.raw_log.append("assistant", "第一句\n第二句")
    lines = cli_chat.format_replay(core.raw_log.read_all(), "小雪", "小明")
    assert all(line.startswith(("小雪：", "小明：")) for line in lines)
    assert "第二句" not in lines


def test_format_replay_is_bannerless_and_named():
    first_text = "  原样保留\n" + "字" * 320 + "  "
    messages = [
        RawMessage(1, _clock(), "user", first_text, ()),
        RawMessage(2, _clock(), "assistant", "  第一条 ||| 第二条 |||  |||", ()),
        RawMessage(3, _clock(), "user", "下一句", ()),
        RawMessage(4, _clock(), "assistant", "第三条|||||第四条", ()),
    ]
    lines = cli_chat.format_replay(messages, "小雪", "小明")
    assert isinstance(lines, list) and all(isinstance(line, str) for line in lines)
    assert all(not re.search(r"#\d+|\d{4}-\d{2}-\d{2}|——", line) for line in lines)
    assert lines == [
        "小明：  原样保留", f"小明：{'字' * 320}  ",
        "小雪：第一条", "小雪：第二条",
        "小明：下一句", "小雪：第三条", "小雪：第四条",
    ]
    assert cli_chat.format_replay([], "小雪") == []


def test_read_assistant_name_parses_and_falls_back(tmp_path):
    soul = tmp_path / "SOUL.md"
    assert cli_chat.read_assistant_name(tmp_path) == "TA"
    soul.write_text("<name>  小雪  </name>", encoding="utf-8")
    assert cli_chat.read_assistant_name(tmp_path) == "小雪"
    soul.write_text("<name>\n小雪\nNova\n</name><name>Other</name>", encoding="utf-8")
    assert cli_chat.read_assistant_name(tmp_path) == "小雪\nNova"
    for contents in ("没有名字标签", "<name></name>", "<name> \n </name>"):
        soul.write_text(contents, encoding="utf-8")
        assert cli_chat.read_assistant_name(tmp_path) == "TA"
    soul.write_bytes(b"\xff")
    assert cli_chat.read_assistant_name(tmp_path) == "TA"


def test_read_user_name_parses_and_falls_back(tmp_path):
    profile = tmp_path / "USER.md"
    assert cli_chat.read_user_name(tmp_path) == "你"
    profile.write_text("<name>  小明  </name>", encoding="utf-8")
    assert cli_chat.read_user_name(tmp_path) == "小明"
    for contents in ("没有名字标签", "<name></name>", "<name> \n </name>"):
        profile.write_text(contents, encoding="utf-8")
        assert cli_chat.read_user_name(tmp_path) == "你"
    profile.write_bytes(b"\xff")
    assert cli_chat.read_user_name(tmp_path) == "你"


def test_replay_output_has_no_timestamps_or_banners(make_core):
    core = make_core()
    core.raw_log.append("user", "前一句")
    core.raw_log.append("assistant", "回复|||补一句")
    before = core.raw_log.path.read_bytes()
    out = []

    def exit_after_replay(_):
        assert out == ["小明：前一句", "小雪：回复", "小雪：补一句"]
        return "/exit"

    cli_chat.run_repl(
        core, input_fn=exit_after_replay, output_fn=out.append, replay=20,
        assistant_name="小雪", user_name="小明", base_window=0.0,
    )

    assert all(not re.search(r"——|#|\d{4}-\d{2}-\d{2}", line) for line in out)
    assert out[0].startswith("小明：")
    assert any(line.startswith("小雪：") for line in out)
    assert core.client.calls == core.purify_client.calls == 0
    assert core.raw_log.path.read_bytes() == before


def test_live_multiline_bubble_keeps_name_on_every_line(make_core):
    core = make_core(replies=("上半句\n下半句",))
    lines = iter(["hi", "/exit"])
    out = []

    cli_chat.run_repl(
        core, input_fn=lambda _: next(lines), output_fn=out.append,
        assistant_name="小雪", user_name="小明", base_window=0.0,
    )

    assert "小雪：上半句" in out and "小雪：下半句" in out
    assert "下半句" not in out


def test_live_assistant_bubbles_carry_name(make_core):
    core = make_core(replies=("甲|||乙",))
    lines = iter(["hi", "/exit"])
    out = []

    cli_chat.run_repl(
        core, input_fn=lambda _: next(lines), output_fn=out.append,
        assistant_name="小雪", user_name="小明", base_window=0.0,
    )

    assert "小雪：甲" in out and "小雪：乙" in out
    assert "甲" not in out and "乙" not in out


def test_user_line_echoed_only_when_prompt_is_suppressed(make_core):
    for name, inputs, expected_count in (
        ("suppressed", ["", "hi", "/exit"], 1),
        ("visible", ["hi", "/exit"], 0),
    ):
        lines = iter(inputs)
        out = []
        prompts = []

        def read(prompt):
            prompts.append(prompt)
            return next(lines)

        cli_chat.run_repl(
            make_core(name), input_fn=read, output_fn=out.append,
            assistant_name="小雪", user_name="小明", base_window=0.0,
        )

        assert prompts[0] == "小明："
        if expected_count:
            assert prompts[1] == ""
        assert out.count("小明：hi") == expected_count


def test_suppressed_prompt_echo_clears_previous_line(make_core, monkeypatch):
    core = make_core()
    core.client = FakeClient(["回复"])
    lines = iter(["", "还行", "/exit"])
    captured = io.StringIO()

    with monkeypatch.context() as patch:
        patch.setattr(cli_chat.sys, "stdout", captured)
        cli_chat.set_interactive(True)
        try:
            cli_chat.run_repl(
                core, input_fn=lambda _: next(lines), output_fn=lambda _: None, user_name="小明", base_window=0.0,
            )
        finally:
            cli_chat.set_interactive(False)

    assert captured.getvalue().count("小明：还行") == 1
    assert "\033[1A\r\033[2K" in captured.getvalue()


def test_slash_command_output_has_no_speaker_prefix(make_core):
    core = make_core()
    lines = iter(["", "/stats", "/exit"])
    out = []

    cli_chat.run_repl(
        core, input_fn=lambda _: next(lines), output_fn=out.append,
        assistant_name="小雪", user_name="小明", base_window=0.0,
    )

    assert len(out) == 1 and out[0].startswith("window_tokens:")
    assert not any(line.startswith(("小雪：", "小明：")) for line in out)


def test_format_history_empty_and_truncation():
    assert cli_chat.format_history([], "Asia/Shanghai") == "（还没有对话记录）"
    message = RawMessage(1, _clock(), "user", "字\n" + "字" * 398, ("photo.png",))
    header, text = cli_chat.format_history([message], "Asia/Shanghai").splitlines()
    assert "[媒体 1 个]" in header
    assert text.strip().startswith("字 ⏎ 字")
    assert text.strip().endswith("…")
    assert len(text.strip()) == 301


def test_stats_output_fields(make_core):
    core = make_core()
    core.raw_log.append("user", "a previous conversation")
    core.raw_log.append("assistant", "old reply")
    core.store.set_active_cursor(2)
    core.raw_log.append("user", "still active")
    core.store.insert("测试记忆", FakeEmbedder(8).embed(["测试记忆"])[0])
    tokens = estimate_tokens(
        "still active", token_estimator=core.config.window.token_estimator,
        tiktoken_encoding=core.config.window.tiktoken_encoding,
    )
    expected = {
        "window_tokens": tokens, "active_cursor_id": 2, "memory_count": 1,
        "memories_event": 1, "memories_glossary": 0, "fallback_active": 0,
    }
    assert core.stats() == expected
    assert all(type(v) is int for v in core.stats().values())
    lines = iter(["/stats", "/quit"])
    output = []
    cli_chat.run_repl(core, input_fn=lambda _: next(lines), output_fn=output.append, base_window=0.0)
    assert output == [
        f"window_tokens: {tokens}\nactive_cursor_id: 2\nmemory_count: 1\n"
        "memories_event: 1; memories_glossary: 0\n"
        "fallback_active: 0"
    ]


@pytest.mark.parametrize(
    ("channels", "event_count", "glossary_count"),
    [
        pytest.param(("event", "glossary", "event", "glossary", "legacy"), 3, 2, id="mixed"),
        pytest.param(("event", "event", "event"), 3, 0, id="event-only"),
    ],
)
def test_stats_memory_channel_distribution(make_core, channels, event_count, glossary_count):
    core = make_core()
    texts = [f"fixture memory {index}" for index in range(len(channels))]
    for text, vector, channel in zip(texts, FakeEmbedder(8).embed(texts), channels, strict=True):
        core.store.insert(text, vector, channel=channel)

    assert core.stats() == {
        "window_tokens": 0, "active_cursor_id": 0, "memory_count": len(channels),
        "memories_event": event_count, "memories_glossary": glossary_count, "fallback_active": 0,
    }


def test_repl_handles_empty_ctrl_c_eof(make_core):
    core = make_core()
    output = []
    lines = iter(["", "   ", "  一句完整对话  "])

    def read_then_eof(_):
        try:
            return next(lines)
        except StopIteration as exc:
            raise EOFError from exc

    cli_chat.run_repl(core, input_fn=read_then_eof, output_fn=output.append, base_window=0.0)
    assert "TA：ok" in output and "TA：fine" in output
    before = _read_jsonl(core.raw_log)
    assert [m["text"] for m in before] == ["  一句完整对话  ", "ok|||fine"]

    def interrupt(_):
        raise KeyboardInterrupt

    cli_chat.run_repl(core, input_fn=interrupt, output_fn=output.append, base_window=0.0)
    assert _read_jsonl(core.raw_log) == before
    assert core.client.calls == 1


class _BlockingFirstChat(FakeClient):
    def __init__(self, replies):
        super().__init__(replies)
        self.started = threading.Event()
        self.release = threading.Event()
        self.thread = None

    def chat(self, *, system_instruction, history, user_text):
        reply = super().chat(system_instruction=system_instruction, history=history, user_text=user_text)
        if self.calls == 1:
            self.thread = threading.current_thread()
            self.started.set()
            if not self.release.wait(timeout=5):
                raise LLMError("timed out waiting to release the first chat")
        return reply


def test_empty_input_does_not_reprint_prompt(make_core):
    core = make_core()
    client = core.client = _BlockingFirstChat(("回复",))
    prompts = []
    seq = iter(["", "", "hi", "/stats", "/exit"])

    def fake_input(prompt):
        prompts.append(prompt)
        text = next(seq)
        if text == "/stats":
            try:
                assert client.started.wait(timeout=5), "chat did not start"
            finally:
                client.release.set()
        return text

    # /stats drains the turn so the final read observes an idle worker.
    cli_chat.run_repl(core, input_fn=fake_input, output_fn=lambda _: None, base_window=0.0)
    assert prompts == ["你：", "", "", "", "你："]


def test_prompt_suppressed_while_worker_is_busy(make_core):
    core = make_core()
    client = core.client = _BlockingFirstChat(("回复",))
    prompts = []
    seq = iter(["第一条", "/exit"])

    def fake_input(prompt):
        prompts.append(prompt)
        if len(prompts) == 2:
            try:
                assert client.started.wait(timeout=5), "chat did not start"
            finally:
                client.release.set()
        return next(seq)

    cli_chat.run_repl(core, input_fn=fake_input, output_fn=lambda _: None, base_window=0.0)
    assert prompts == ["你：", ""]
    assert client.calls == 1


def test_no_prompt_redraw_when_prompt_is_suppressed(make_core, monkeypatch):
    core = make_core()
    client = core.client = _BlockingFirstChat(("回复",))
    prompts, writes = [], []
    seq = iter(["第一条", "/exit"])
    emitted = threading.Event()

    class RecordingStdout(io.StringIO):
        def write(self, block):
            writes.append(block)
            count = super().write(block)
            if "TA：回复" in block:
                emitted.set()
            return count

    captured = RecordingStdout()

    def fake_input(prompt):
        prompts.append(prompt)
        if len(prompts) == 2:
            try:
                assert client.started.wait(timeout=5), "chat did not start"
            finally:
                client.release.set()
            assert emitted.wait(timeout=5), "worker did not emit while input was pending"
        return next(seq)

    with monkeypatch.context() as patch:
        patch.setattr(cli_chat.sys, "stdout", captured)
        cli_chat.set_interactive(True)
        try:
            cli_chat.run_repl(core, input_fn=fake_input, output_fn=lambda _: None, base_window=0.0)
        finally:
            cli_chat.set_interactive(False)

    assert prompts == ["你：", ""]
    reply, = [block for block in writes if "TA：回复" in block]
    assert "你：" not in reply
    assert captured.getvalue().count("TA：回复") == 1


def test_sequential_submissions_keep_one_turn_each(make_core):
    replies = ["回复1", "回复2", "回复3"]
    core = make_core(replies=replies)
    messages = ["第一条", "第二条", "第三条"]
    inputs = iter([*messages, "/exit"])
    replied = threading.Event()
    output = []
    sent = False

    def read(_):
        nonlocal sent
        if sent:
            assert replied.wait(timeout=5), "previous reply was not emitted"
            replied.clear()
        sent = True
        return next(inputs)

    def emit(message):
        output.append(message)
        if message.startswith("TA：回复"):
            replied.set()

    cli_chat.run_repl(core, input_fn=read, output_fn=emit, base_window=0.0)

    assert core.client.calls == 3
    assert [user_text.rsplit("\n", 1)[-1] for _, _, user_text in core.client.call_log] == messages
    assert [line for line in output if line.startswith("TA：")] == [f"TA：{reply}" for reply in replies]
    log = core.raw_log.read_all()
    assert [m.role for m in log] == ["user", "assistant"] * 3
    assert [m.msg_id for m in log] == [1, 2, 3, 4, 5, 6]


def test_exit_waits_for_in_flight_turn(make_core):
    core = make_core()
    client = core.client = _BlockingFirstChat(("回复",))
    lines = iter(["第一条", "/exit"])
    exit_read = threading.Event()
    returned = threading.Event()
    output = []

    def read(_):
        text = next(lines)
        if text == "/exit":
            if client.started.wait(timeout=5):
                exit_read.set()
        return text

    def run():
        cli_chat.run_repl(core, input_fn=read, output_fn=output.append, base_window=0.0)
        returned.set()

    repl = threading.Thread(target=run, daemon=True)
    repl.start()
    try:
        assert exit_read.wait(timeout=5), "/exit was not read during the first chat"
        assert not returned.wait(timeout=0.1), "REPL returned with a chat still in flight"
    finally:
        client.release.set()
        repl.join(timeout=5)

    assert not repl.is_alive() and returned.is_set()
    assert client.thread is not None and not client.thread.is_alive()
    assert client.calls == 1
    assert "TA：回复" in output
    assert [(m.role, m.text) for m in core.raw_log.read_all()] == [("user", "第一条"), ("assistant", "回复")]


def test_worker_survives_single_turn_error(make_core):
    core = make_core(replies=("ok",))  # The second chat raises LLMError when FakeClient runs out of replies.
    lines = iter(["a", "b", "/exit"])
    output = []
    replied = threading.Event()

    def read(_):
        text = next(lines)
        if text == "b":
            assert replied.wait(timeout=5), "first reply was not emitted"
        return text

    def emit(message):
        output.append(message)
        if message == "TA：ok":
            replied.set()

    cli_chat.run_repl(core, input_fn=read, output_fn=emit, base_window=0.0)

    assert core.client.calls == 2
    assert "TA：ok" in output
    assert any(line.startswith("错误：") and "fake responses exhausted" in line for line in output)
    assert [(m.role, m.text) for m in core.raw_log.read_all()] == [("user", "a"), ("assistant", "ok"), ("user", "b")]


def test_module_level_handle_turn_requires_configure(make_core):
    configure(None)
    with pytest.raises(CoreError, match="not configured"):
        handle_turn("hello")
    core = make_core()
    try:
        configure(core)
        assert handle_turn("hi", ["a.png"]) == ["ok", "fine"]
        assert _read_jsonl(core.raw_log)[0]["media_refs"] == ["a.png"]
    finally:
        configure(None)


def test_d13_no_duplicate_estimate_tokens(repo_root):
    definitions = []
    for path in (repo_root / "app").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "estimate_tokens":
                definitions.append(path.name)
    assert definitions == ["memory_pager.py"]


def test_prompt_preview_does_not_write_log(make_core):
    core = make_core(replies=("first", "second"))
    initial = core.prompt_preview()
    assert core.raw_log.read_all() == []
    core.handle_turn("hello & goodbye")
    core.handle_turn("next <message>")
    before = _read_jsonl(core.raw_log)
    last = core.prompt_preview()
    assert _read_jsonl(core.raw_log) == before
    system_instruction, history, user_text = core.client.call_log[-1]
    assert last == {
        "system_instruction": system_instruction,
        "history": list(history),
        "user_text": user_text,
        "tags": ["soul", "user_profile", "recalled_memories", "turn_context"],
    }
    assert initial["system_instruction"] == system_instruction
    assert last["user_text"].endswith("next &lt;message&gt;")
    assert core.client.calls == 2 and core.purify_client.calls == 0


@pytest.mark.parametrize(("protocol", "client_type"), [
    ("google", GeminiClient),
    ("openai", OpenAICompatClient),
])
def test_build_core_wires_real_clients(tmp_path, example_yaml_path, monkeypatch, protocol, client_type):
    profiles = tmp_path / "profiles"
    _write_profiles(profiles)
    cfg = yaml.safe_load(example_yaml_path.read_text(encoding="utf-8"))
    cfg["purify_backend"]["kind"] = "openai"
    cfg["paths"] = {"memory_dir": str(profiles), "db_path": str(tmp_path / "episodic.db")}
    cfg["api_keys"].update(gemini="unused-test-key", glm="unused-test-key")
    cfg["models"].update(main_chat="test-main", fast_worker_a="test-purify")
    if protocol == "openai":
        cfg["models"]["main_chat_protocol"] = protocol
        cfg["endpoints"]["gemini"] = "http://fake"
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(cfg), encoding="utf-8")

    def blocked(*args, **kwargs):
        pytest.fail("FastEmbed must not be constructed with an injected embedder")

    monkeypatch.setattr(cli_chat, "FastEmbedEmbedder", blocked)
    core = cli_chat.build_core(path, embedder=FakeEmbedder(8))
    with core.store:
        assert isinstance(core.client, client_type)
        if protocol == "openai":
            assert core.client.base_url == "http://fake"
            assert core.client.disable_thinking_kwargs is True
        assert isinstance(core.purify_client, OpenAICompatClient)
        assert core.purify_client.disable_thinking_kwargs is True
        assert core.pager._client is core.purify_client
        assert core.client.model == "test-main"
        assert core.purify_client.model == "test-purify"
        assert core.raw_log.read_all() == []


@pytest.fixture
def fallback_config_path(tmp_path, example_yaml_path, monkeypatch):
    profiles = tmp_path / "profiles"
    _write_profiles(profiles)
    cfg = yaml.safe_load(example_yaml_path.read_text(encoding="utf-8"))
    cfg["purify_backend"]["kind"] = "openai"
    cfg["paths"] = {"memory_dir": str(profiles), "db_path": str(tmp_path / "episodic.db")}
    cfg["api_keys"].update(gemini="unused-test-key", glm="unused-test-key")
    path = tmp_path / "config.yaml"

    def blocked(*args, **kwargs):
        pytest.fail("Building the core must not initialize an SDK, call a model or load FastEmbed")

    monkeypatch.setattr("google.genai.Client", blocked)
    monkeypatch.setattr("openai.OpenAI", blocked)
    monkeypatch.setattr(GeminiClient, "chat", blocked)
    monkeypatch.setattr(OpenAICompatClient, "chat", blocked)
    monkeypatch.setattr(cli_chat, "FastEmbedEmbedder", blocked)

    def write(**overrides):
        cfg["fallback"].update(_FALLBACK_SLOT | overrides)
        path.write_text(yaml.safe_dump(cfg), encoding="utf-8")
        return path

    return write


@pytest.mark.parametrize(("protocol", "enabled", "client_type", "endpoint_attr"), [
    ("openai", True, OpenAICompatClient, "base_url"), ("google", True, GeminiClient, "endpoint"),
    ("openai", False, type(None), None),
])
def test_build_core_wires_fallback_client(fallback_config_path, caplog, protocol, enabled, client_type, endpoint_attr):
    path = fallback_config_path(protocol=protocol, enabled=enabled)
    core = cli_chat.build_core(path, embedder=FakeEmbedder(8))
    with core.store:
        client = core.fallback_client
        assert isinstance(client, client_type)
        if enabled:
            cfg = core.config.fallback
            assert (client.model, getattr(client, endpoint_attr), client.api_key) == (cfg.model, cfg.endpoint, cfg.api_key)
            if isinstance(client, OpenAICompatClient):
                assert client.provider == "fallback"
                assert client.disable_thinking_kwargs is True and client.thinking_effort is None
        assert not [record for record in caplog.records if record.levelno >= logging.WARNING]


@pytest.mark.parametrize("missing", ["model", "api_key", "endpoint"])
def test_fallback_incomplete_slot_keeps_primary_with_one_warning(fallback_config_path, caplog, missing):
    core = cli_chat.build_core(fallback_config_path(**{missing: ""}), embedder=FakeEmbedder(8))
    with core.store:
        assert core.fallback_client is None
        error = LLMError("primary failed")
        core.client = primary = _ScriptedChat(error, error, error)
        for turn in range(3):
            with pytest.raises(LLMError) as caught:
                core.handle_turn(f"turn {turn}")
            assert caught.value is error
        assert len(primary.call_log) == 3
        assert core.stats()["fallback_active"] == 0
        [notice] = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert f"fallback.{missing}" in notice.getMessage()
        assert _FALLBACK_SLOT["api_key"] not in notice.getMessage()


@pytest.mark.parametrize("enabled", [True, False])
def test_build_core_wires_turn_diagnostics(tmp_path, example_yaml_path, caplog, monkeypatch, enabled):
    profiles = tmp_path / "profiles"
    _write_profiles(profiles)
    cfg = yaml.safe_load(example_yaml_path.read_text(encoding="utf-8"))
    cfg["purify_backend"]["kind"] = "openai"
    cfg["paths"] = {"memory_dir": str(profiles), "db_path": str(tmp_path / "episodic.db")}
    cfg["api_keys"].update(gemini="unused-test-key", glm="unused-test-key")
    cfg["models"].update(main_chat="test-main", fast_worker_a="test-purify")
    cfg["logging"]["turn_diagnostics"] = enabled
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(cfg), encoding="utf-8")

    def blocked(*args, **kwargs):
        pytest.fail("Building context must not call a model")

    monkeypatch.setattr(GeminiClient, "chat", blocked)
    monkeypatch.setattr(OpenAICompatClient, "chat", blocked)
    caplog.set_level(logging.INFO, logger="app.context_builder")
    core = cli_chat.build_core(path, embedder=FakeEmbedder(8))
    with core.store:
        assert core.context_builder._turn_diagnostics is enabled
        for turn in (1, 2):
            ctx = core.context_builder.build(f"offline query {turn}")
            records = [r for r in caplog.records if r.name == "app.context_builder" and r.levelno == logging.INFO]
            assert len(records) == (turn if enabled else 0)
            if enabled:
                assert json.loads(records[-1].getMessage()) == {
                    "window_first": None, "window_last": None, "window_count": 0,
                    "cursor": ctx.cursor, "recalled_ids": list(ctx.recalled_ids), "gap_seconds": None,
                    "recalled_channels": {"recent": 0, "far": 0, "decision": 0, "neighbor": 0, "glossary": 0},
                    "session_summary_count": 0,
                    "recall_hit": False, "decision_hit": False, "glossary_fts_count": 0,
                }


def _turn_usage_records(caplog):
    return [
        json.loads(record.getMessage())
        for record in caplog.records
        if record.name == "app.core" and record.levelno == logging.INFO
        and record.getMessage().startswith('{"event": "turn_usage"')
    ]


def _enable_turn_diagnostics(core):
    core.config = replace(
        core.config, logging=replace(core.config.logging, turn_diagnostics=True),
    )


@pytest.mark.parametrize(("web_search", "media", "expected_rich_items"), [
    pytest.param(False, None, 0, id="plain-turn"),
    pytest.param(True, ["fixture.png", "fixture.wav"], 2, id="rich-turn-with-web-search"),
])
def test_turn_usage_logs_elapsed_rich_web_and_b6_observation(
    make_core, caplog, web_search, media, expected_rich_items,
):
    ticks = iter((100.0, 100.1254))
    core = make_core(
        replies=("<bubble>可见回复</bubble>",), thinking_effort="low",
        monotonic=lambda: next(ticks),
    )
    _enable_turn_diagnostics(core)
    core.config = replace(
        core.config,
        models=replace(core.config.models, main_chat_web_search=web_search),
    )
    core.client.last_reasoning_seen = True
    caplog.set_level(logging.INFO, logger="app.core")

    assert core.handle_turn("hi", media=media) == ["可见回复"]

    [usage] = _turn_usage_records(caplog)
    assert usage["event"] == "turn_usage"
    assert usage["elapsed_ms"] == 125
    assert usage["rich_items"] == expected_rich_items
    assert usage["web_search"] is web_search
    assert usage["b6_l1_tagged"] == 1
    assert usage["b6_l1_fallback"] == 0
    assert usage["b6_reasoning_seen"] is True
    assert usage["b6_think_truncated"] == 0
    assert usage["b6_retried"] is False
    assert usage["host_turn"] is False
    for key in ("elapsed_ms", "rich_items", "b6_l1_tagged", "b6_l1_fallback", "b6_think_truncated"):
        assert type(usage[key]) is int
    for key in ("web_search", "b6_reasoning_seen", "b6_retried", "host_turn"):
        assert type(usage[key]) is bool
    assert usage["elapsed_ms"] >= 0


@pytest.mark.parametrize(("raw_reply", "expected_bubbles", "tagged", "fallback", "truncated"), [
    pytest.param("无标签 ||| 回退", ["无标签", "回退"], 0, 1, 0, id="legacy-fallback"),
    pytest.param("<bubble>甲</bubble><bubble>乙</bubble>", ["甲", "乙"], 1, 0, 0, id="tagged"),
    pytest.param(
        "推理</think>残余</think><bubble>可见</bubble>", ["可见"], 1, 0, 2,
        id="think-truncated-twice",
    ),
])
def test_turn_usage_logs_b6_l1_and_l3_counts(
    make_core, caplog, raw_reply, expected_bubbles, tagged, fallback, truncated,
):
    core = make_core(replies=(raw_reply,), thinking_effort="low", monotonic=lambda: 0.0)
    _enable_turn_diagnostics(core)
    caplog.set_level(logging.INFO, logger="app.core")

    assert core.handle_turn("hi") == expected_bubbles

    [usage] = _turn_usage_records(caplog)
    assert (usage["b6_l1_tagged"], usage["b6_l1_fallback"]) == (tagged, fallback)
    assert usage["b6_think_truncated"] == truncated
    assert usage["b6_reasoning_seen"] is False
    assert usage["b6_retried"] is False


def test_turn_usage_logs_one_host_entry_and_marks_regular_turn(make_core, caplog):
    core = make_core(
        replies=("<bubble>宿主回复</bubble>", "<bubble>普通回复</bubble>"),
        thinking_effort="low", monotonic=lambda: 1.0,
    )
    _enable_turn_diagnostics(core)
    caplog.set_level(logging.INFO, logger="app.core")
    request = HostTurnRequest(brief="主动问候")

    ctx, reply = core._generate_host_turn(request)
    core._commit_host_turn(ctx, reply, scene=request.scene)
    assert core.handle_turn("普通输入") == ["普通回复"]

    host_usage, ordinary_usage = _turn_usage_records(caplog)
    assert host_usage["host_turn"] is True
    assert ordinary_usage["host_turn"] is False
    assert host_usage["rich_items"] == ordinary_usage["rich_items"] == 0
    assert host_usage["b6_l1_tagged"] == ordinary_usage["b6_l1_tagged"] == 1


def test_prepare_last_msg_id_matches_log_truncated_at_that_id(make_core):
    filtered = make_core("filtered")
    for index, role in enumerate(("user", "assistant", "user", "assistant", "user"), start=1):
        filtered.raw_log.append(role, f"message {index}")
    unfiltered = filtered.prepare("q")
    assert unfiltered is not None and unfiltered.window_msg_ids == (1, 2, 3, 4, 5)

    for last_msg_id, roles in ((0, ()), (3, ("user", "assistant", "user")), (4, ("user", "assistant", "user", "assistant"))):
        physical = make_core(f"physical-{last_msg_id}")
        for index, role in enumerate(roles, start=1):
            physical.raw_log.append(role, f"message {index}")
        expected = physical.prepare("q")
        assert expected is not None
        assert filtered.prepare("q", last_msg_id=last_msg_id) == expected
        assert expected.window_msg_ids == tuple(range(1, len(roles) + 1))

    assert filtered.prepare("q", last_msg_id=None) == unfiltered
    assert filtered.prepare("q", last_msg_id=99) == unfiltered
    assert filtered.client.calls == physical.client.calls == 0


def test_prepare_last_msg_id_keeps_cancel_check_first(make_core):
    core = make_core()
    core.raw_log.append("user", "m1")
    cancel = threading.Event()
    cancel.set()
    assert core.prepare("q", cancel=cancel, last_msg_id=1) is None
    assert core.prepare("q", cancel=cancel, last_msg_id=None) is None
    assert core.client.calls == 0
    assert [(m.role, m.text) for m in core.raw_log.read_all()] == [("user", "m1")]


def test_prepare_last_msg_id_is_keyword_only():
    signature = inspect.signature(CompanionCore.prepare)
    assert "last_msg_id: int | None = None" in str(signature)
    parameter = signature.parameters["last_msg_id"]
    assert parameter.kind is inspect.Parameter.KEYWORD_ONLY
    assert parameter.default is None
    assert list(signature.parameters) == ["self", "joined_query", "mark_accessed", "cancel", "last_msg_id"]
    assert str(inspect.signature(handle_turn)) == "(text: str, media: list | None = None) -> list[str]"


def test_prepare_only_forwards_nonempty_injected_blocks(make_core, monkeypatch):
    core = make_core()
    message = core.ingest_user("latest <user> & input")
    build = core.context_builder.build
    forwarded = []

    def record_build(text, **kwargs):
        forwarded.append(kwargs)
        return build(text, **kwargs)

    monkeypatch.setattr(core.context_builder, "build", record_build)
    assert core.injected_blocks == ()
    baseline = core.prepare("retrieval query", last_msg_id=message.msg_id)
    blocks = core.injected_blocks = ("a & <mod>",)
    injected = core.prepare("retrieval query", last_msg_id=message.msg_id)
    assert core.injected_blocks == ()
    empty = core.prepare("retrieval query", last_msg_id=message.msg_id)
    kwargs = {"mark_accessed": False, "last_msg_id": message.msg_id}
    assert forwarded == [kwargs, kwargs | {"injected_blocks": blocks}, kwargs]
    assert baseline is not None and injected is not None and empty == baseline
    assert injected.user_text.endswith(
        "</turn_context>\n<injected_blocks>\na &amp; &lt;mod&gt;\n</injected_blocks>\n"
        "latest &lt;user&gt; &amp; input"
    )
    assert injected.system_instruction.encode("utf-8") == baseline.system_instruction.encode("utf-8")
    assert core.raw_log.read_all() == [message]
    assert core.client.calls == 0


def test_prepare_drops_injected_blocks_when_cancelled(make_core):
    core = make_core()
    cancel = threading.Event()
    cancel.set()
    core.injected_blocks = ("cancelled block",)
    assert core.prepare("q", cancel=cancel) is None
    assert core.injected_blocks == ()
    assert "<injected_blocks>" not in core.prepare("next").user_text


def test_pending_injected_blocks_do_not_affect_preview_or_handle_turn(make_core):
    core = make_core()
    core.injected_blocks = ("reserved for prepare",)
    assert "<injected_blocks>" not in core.prompt_preview()["user_text"]
    assert core.handle_turn("direct") == ["ok", "fine"]
    assert "<injected_blocks>" not in core.client.call_log[0][2]
    assert "<injected_blocks>" not in core.prompt_preview()["user_text"]
    assert core.injected_blocks == ("reserved for prepare",)


def test_prepare_default_matches_synchronous_turn_with_hooks_uninvoked(make_core):
    def forbidden(_turn):
        pytest.fail("Only a TurnCoordinator may invoke turn hooks")

    direct = make_core("direct-default", gate=forbidden, inject=forbidden, clock=_clock)
    phased = make_core("phased-default", clock=_clock)
    assert direct.gate is direct.inject is forbidden
    assert phased.gate is phased.inject is None

    text = "default & <input>"
    assert direct.handle_turn(text, ["fixture.png"]) == ["ok", "fine"]
    message = phased.ingest_user(text, ["fixture.png"])
    ctx = phased.prepare(text, last_msg_id=message.msg_id)
    assert ctx is not None
    phased.commit(ctx, phased.generate(ctx))
    assert phased.raw_log.path.read_bytes() == direct.raw_log.path.read_bytes()
    assert phased.client.call_log == direct.client.call_log
    assert phased.stats() == direct.stats()


_RICH_IMAGE_REQUEST = ({"kind": "image", "data": b"\x89PNGfake", "mime": "image/png"},)


def test_rich_support_preserves_core_interface_signatures(make_core):
    core = make_core()
    turn_signature = inspect.signature(core.handle_turn)
    assert str(turn_signature) == "(text: str, media: list | None = None) -> list[str]"
    assert inspect.signature(handle_turn) == turn_signature

    prepare_params = inspect.signature(type(core).prepare).parameters
    assert list(prepare_params) == ["self", "joined_query", "mark_accessed", "cancel", "last_msg_id"]
    assert prepare_params["self"].kind is inspect.Parameter.POSITIONAL_OR_KEYWORD
    assert prepare_params["joined_query"].kind is inspect.Parameter.POSITIONAL_OR_KEYWORD
    for param in ("mark_accessed", "cancel", "last_msg_id"):
        assert prepare_params[param].kind is inspect.Parameter.KEYWORD_ONLY


def test_core_negotiates_capabilities_each_time(make_core):
    from app.capabilities import MEDIA_IN_AUDIO, MEDIA_IN_IMAGE

    image_caps = frozenset({MEDIA_IN_IMAGE})
    core = make_core()
    disabled = core.config
    assert not disabled.media.enabled
    assert core.client.capabilities == core.capabilities() == frozenset()
    core.client = FakeClient(("main",), capabilities=image_caps | {MEDIA_IN_AUDIO})
    assert core.capabilities() == frozenset()
    core.config = replace(
        disabled,
        media=replace(disabled.media, enabled=True, input=("image",)),
        models=replace(disabled.models, main_chat_input=("image",)),
    )
    assert core.fallback_client is None
    assert core.capabilities() == image_caps

    # A present fallback participates even when its capabilities are empty.
    core.fallback_client = FakeClient(("fallback",))
    assert core.capabilities() == frozenset()
    core.fallback_client = SimpleNamespace(chat=lambda **_: "fallback")
    assert core.capabilities() == frozenset()
    core.fallback_client = FakeClient(("fallback",), capabilities=image_caps)
    assert core.capabilities() == image_caps

    core.client._capabilities = frozenset({MEDIA_IN_AUDIO})
    assert core.capabilities() == frozenset()
    core.client._capabilities = image_caps
    assert core.capabilities() == image_caps
    core.client = SimpleNamespace(chat=lambda **_: "main")
    assert core.capabilities() == frozenset()


def test_c1_main_input_capabilities_are_lazy_and_main_only_with_real_core(make_core):
    from app.capabilities import MEDIA_IN_AUDIO, MEDIA_IN_IMAGE

    image_caps = frozenset({MEDIA_IN_IMAGE})
    both = frozenset({MEDIA_IN_IMAGE, MEDIA_IN_AUDIO})
    core = make_core()
    disabled = core.config

    # Closed config: short-circuits before touching the client attribute.
    class NoTouch:
        @property
        def capabilities(self):
            raise AssertionError("A closed config must not touch client capabilities")

        def chat(self, **_):
            return "main"

    core.client = NoTouch()
    assert core.main_input_capabilities() == frozenset()
    enabled = replace(
        disabled,
        media=replace(disabled.media, enabled=True, input=("image", "audio")),
        models=replace(disabled.models, main_chat_input=("image", "audio")),
    )
    core.config = enabled
    assert core.fallback_client is None
    with pytest.raises(AssertionError):
        core.main_input_capabilities()  # Enabled config does consult the main client.

    core.client = FakeClient(("main",), capabilities=both)
    assert core.main_input_capabilities() == both
    # A fallback that lacks the capability must not close the main-model input gate...
    core.fallback_client = FakeClient(("fallback",))
    assert core.main_input_capabilities() == both
    # ...while the ModHost-facing intersection still drops it.
    assert core.capabilities() == frozenset()
    # Reverse: a capable fallback never grants input the main model lacks.
    core.client = FakeClient(("main",))
    core.fallback_client = FakeClient(("fallback",), capabilities=both)
    assert core.main_input_capabilities() == frozenset()
    assert core.capabilities() == frozenset()
    # Recomputed every call; no caching of a stale answer.
    core.client = FakeClient(("main",), capabilities=image_caps)
    assert core.main_input_capabilities() == image_caps
    core.client._capabilities = frozenset()
    assert core.main_input_capabilities() == frozenset()
    assert core.client.calls == core.fallback_client.calls == 0


def test_c1_main_input_capabilities_do_not_change_fallback_plain_text_stripping(make_core):
    fallback = FakeClient(("fallback", "fallback"))
    core = make_core(fallback_client=fallback)
    _enable_fallback(core)
    # v0.2 baseline: an empty raw_log yields no history rows; preset one turn so the plain
    # text path's history is observable (same fixture style as the rich-request tests).
    core.raw_log.append("user", "earlier question")
    core.raw_log.append("assistant", "earlier reply")
    core.config = replace(
        core.config,
        media=replace(core.config.media, enabled=True, input=("image",)),
        models=replace(core.config.models, main_chat_input=("image",)),
    )
    core.client = FakeClient(("main",), capabilities=frozenset({"media.in.image"}))
    # Main model may take images, fallback may not: input gate open, ModHost intersection closed.
    assert core.main_input_capabilities() == frozenset({"media.in.image"})
    assert core.capabilities() == frozenset()

    core.fallback_active = 1
    ctx = _prepare_rich_turn(core)
    assert core.generate(ctx) == "fallback"
    assert core.client.calls == 0 and not core.client.rich_calls and not fallback.rich_calls
    _assert_stripped_request(fallback.call_log[0], ctx)
    # The synchronous text path is untouched: handle_turn ignores the pending rich request and
    # sends the plain prompt as-is (no notice, no media) while fallback is active.
    assert core.handle_turn("plain text") == ["fallback"]
    system_instruction, history, user_text = fallback.call_log[1]
    assert user_text.endswith("plain text") and "[图片未能查看]" not in user_text
    assert "data:" not in user_text and "base64," not in user_text
    assert system_instruction == "<soul>\n静态角色\n</soul>\n<user_profile>\n静态档案\n</user_profile>"
    assert [row["role"] for row in history] == ["user", "assistant"]
    assert history[0]["text"].endswith("earlier question")  # user row keeps its v0.2 time anchor
    assert _strip_history_item(history[0]) == {"role": "user", "text": "earlier question"}
    assert history[1] == {"role": "assistant", "text": "earlier reply"}
    assert core.client.calls == 0 and not fallback.rich_calls and not core.client.rich_calls


def _prepare_rich_turn(core):
    ctx = core.prepare("inspect this image")
    assert ctx is not None
    core._rich_request = _RICH_IMAGE_REQUEST
    return ctx


def test_generate_without_rich_media_keeps_text_path(make_core):
    baseline = make_core("legacy")
    assert baseline._rich_request == ()
    assert baseline.handle_turn("text only") == ["ok", "fine"]
    baseline_reply = _read_jsonl(baseline.raw_log)[-1]["text"]
    for name in ("untouched-default", "explicit-empty"):
        core = make_core(name)
        if name == "explicit-empty":
            core._rich_request = ()
        ctx = core.prepare("text only")
        assert ctx is not None
        assert core.generate(ctx) == baseline_reply
        assert core.client.call_log == baseline.client.call_log
        assert not core.client.rich_calls


def test_generate_with_media_only_calls_chat_rich(make_core):
    core = make_core()
    core.raw_log.append("user", "previous question")
    core.raw_log.append("assistant", "previous reply")
    ctx = _prepare_rich_turn(core)
    before = _read_jsonl(core.raw_log)
    assert core.generate(ctx) == "ok|||fine"
    assert core.client.rich_calls == [(
        ctx.system_instruction, tuple(ctx.history), _RICH_IMAGE_REQUEST, ctx.user_text,
    )]
    assert not core.client.call_log
    assert core._rich_request is _RICH_IMAGE_REQUEST
    assert _read_jsonl(core.raw_log) == before


@pytest.mark.parametrize("method", [None, "not callable"])
def test_generate_with_media_rejects_clients_without_rich_support(make_core, method):
    core = make_core()
    plain = _ScriptedChat("wrong path")
    if method is not None:
        plain.chat_rich = method
    core.client = plain
    with pytest.raises(CoreError, match="^client does not support rich requests$"):
        core.generate(_prepare_rich_turn(core))
    assert plain.call_log == []


def test_generate_with_media_checks_cancel_before_call(make_core):
    core = make_core()
    ctx = _prepare_rich_turn(core)
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(CoreError, match="^turn cancelled$"):
        core.generate(ctx, cancel=cancel)
    assert core.client.calls == 0


def _assert_stripped_request(call, ctx):
    from app.capabilities import MEDIA_STRIPPED_NOTICE

    system_instruction, history, user_text = call
    assert (system_instruction, history) == (ctx.system_instruction, tuple(ctx.history))
    assert user_text == MEDIA_STRIPPED_NOTICE + "\n" + ctx.user_text
    assert "data:" not in user_text and "base64," not in user_text


def test_generate_with_active_fallback_only_sends_stripped_text(make_core):
    fallback = FakeClient(("fallback",))
    core = make_core(fallback_client=fallback)
    _enable_fallback(core)
    core.fallback_active = 1
    ctx = _prepare_rich_turn(core)
    assert core.generate(ctx) == "fallback"
    assert core.client.calls == 0 and not core.client.call_log and not core.client.rich_calls
    assert not fallback.rich_calls
    [call] = fallback.call_log
    _assert_stripped_request(call, ctx)


@pytest.mark.parametrize("limit", [1, 2])
def test_generate_with_media_switches_at_fallback_failure_threshold(make_core, caplog, limit):
    # Use a plain chat-only fallback to ensure rich support is not required there.
    fallback = _ScriptedChat("fallback", "still fallback")
    core = make_core(fallback_client=fallback, monotonic=lambda: 0.0)
    _enable_fallback(core, max_consecutive_failures=limit)
    error = LLMError("primary failed")
    rich_attempts, notifications = [], []

    def fail_rich(**request):
        rich_attempts.append(request)
        raise error

    core.client.chat_rich = fail_rich
    core.on_fallback = lambda: notifications.append(core.fallback_active)
    ctx = _prepare_rich_turn(core)
    if limit == 2:
        with pytest.raises(CoreError, match="^primary failed$") as caught:
            core.generate(ctx)
        assert caught.value.__cause__ is error
        assert core.fallback_active == 0
        assert not fallback.call_log and not caplog.records and not notifications

    assert core.generate(ctx) == "fallback"
    assert core.fallback_active == 1
    assert core.generate(ctx) == "still fallback"
    assert len(rich_attempts) == limit
    assert all(request == dict(
        system_instruction=ctx.system_instruction, history=ctx.history,
        user_text=ctx.user_text, media=_RICH_IMAGE_REQUEST,
    ) for request in rich_attempts)
    assert not core.client.call_log
    assert len(fallback.call_log) == 2
    for call in fallback.call_log:
        _assert_stripped_request(call, ctx)
    assert notifications == [1]
    assert [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING] == [
        "Main chat switched to fallback model",
    ]


@pytest.mark.parametrize(("elapsed", "switched"), [(60.0, False), (60.5, True)])
def test_generate_with_media_preserves_fallback_timeout_and_resets_streak(make_core, elapsed, switched):
    ticks = iter((100.0, 100.0 + elapsed))
    fallback = FakeClient(("fallback",))
    core = make_core(replies=("primary",), fallback_client=fallback, monotonic=lambda: next(ticks))
    _enable_fallback(core, timeout_seconds=60, max_consecutive_failures=2)
    core._consecutive_main_failures = 1
    ctx = _prepare_rich_turn(core)
    assert core.generate(ctx) == ("fallback" if switched else "primary")
    assert len(core.client.rich_calls) == 1
    assert core._consecutive_main_failures == 0
    assert core.fallback_active == int(switched)
    assert fallback.calls == int(switched)
    if switched:
        _assert_stripped_request(fallback.call_log[0], ctx)


def test_handle_turn_ignores_pending_rich_request(make_core):
    core = make_core()
    core._rich_request = _RICH_IMAGE_REQUEST
    assert core.handle_turn("direct", media=["fixture.png"]) == ["ok", "fine"]
    assert len(core.client.call_log) == 1 and not core.client.rich_calls
    assert core._rich_request is _RICH_IMAGE_REQUEST
    assert [row["media_refs"] for row in _read_jsonl(core.raw_log)] == [["fixture.png"], []]


# ---------- B6：护栏随 Thinking 联动（方案 A） ----------


def test_b6_none_effort_keeps_legacy_bytes_even_with_debug_switches_on(make_core, caplog):
    def unexpected_clock():
        pytest.fail("Disabled turn diagnostics must not read the monotonic clock")

    raw = "草稿<bubble>你好</bubble>"
    core = make_core(replies=(raw,), thinking_effort="none", monotonic=unexpected_clock)
    core.config = replace(core.config, output=replace(core.config.output, bubble_whitelist=True, meta_guard=True))
    core.pager = SimpleNamespace(evict=lambda: None)
    caplog.set_level(logging.INFO, logger="app.core")

    assert core.config.logging.turn_diagnostics is False
    assert core._guarded is False
    assert core.handle_turn("hi") == [raw]
    assert _read_jsonl(core.raw_log)[-1]["text"] == raw
    assert "<output_contract>" not in core.context_builder.system_instruction
    assert _turn_usage_records(caplog) == []


def test_b6_guarded_mode_enforces_guard_even_when_switches_are_off(make_core):
    core = make_core(replies=("草稿<bubble>你好</bubble>",), thinking_effort="low")
    core.config = replace(core.config, output=replace(core.config.output, bubble_whitelist=False, meta_guard=False))
    core.pager = SimpleNamespace(evict=lambda: None)

    assert core._guarded is True
    assert core.handle_turn("hi") == ["你好"]
    assert _read_jsonl(core.raw_log)[-1]["text"] == "你好"
    assert "<output_contract>" in core.context_builder.system_instruction


def test_b6_guarded_retry_once_keeps_one_user_row_and_fallback_state(make_core, caplog):
    core = make_core(
        replies=("<bubble>turn_context 内部核查</bubble>", "<bubble>干净的回复</bubble>"),
        thinking_effort="low",
    )
    _enable_turn_diagnostics(core)
    core.pager = SimpleNamespace(evict=lambda: None)
    caplog.set_level(logging.INFO, logger="app.core")

    assert core.handle_turn("hi") == ["干净的回复"]
    rows = _read_jsonl(core.raw_log)
    assert [row["role"] for row in rows] == ["user", "assistant"]
    assert rows[-1]["text"] == "干净的回复"
    assert core.client.calls == 2
    assert core._consecutive_main_failures == 0 and core.fallback_active == 0
    [usage] = _turn_usage_records(caplog)
    assert usage["b6_retried"] is True
    assert usage["b6_l1_tagged"] == 2
    assert usage["b6_l1_fallback"] == 0


def test_b6_guarded_polluted_twice_stores_nothing(make_core, caplog):
    core = make_core(
        replies=("<bubble>生成回复 草稿</bubble>", "<bubble>让我看看历史</bubble>"),
        thinking_effort="low",
    )
    core.pager = SimpleNamespace(evict=lambda: None)

    with pytest.raises(CoreError):
        core.handle_turn("hi")
    assert [row["role"] for row in _read_jsonl(core.raw_log)] == ["user"]
    assert core.client.calls == 2
    assert any(record.levelno >= logging.ERROR for record in caplog.records)


def test_b6_commit_guards_direct_commit(make_core):
    core = make_core(replies=("unused",), thinking_effort="low")
    ctx = core.prepare("hi")
    assert ctx is not None
    assert core.commit(ctx, "草稿<bubble>你好</bubble>") == "你好"
    assert _read_jsonl(core.raw_log)[-1]["text"] == "你好"
