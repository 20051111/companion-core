"""Offline tests of the Windows REPL line editor; no real console or key reads."""

import inspect
import io
import logging
import os
import threading
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml

from app import cli_chat
from app.config import AsyncWorkerCfg
from app.core import CoreError
from app.embedder import FakeEmbedder
from app.llm import ChatClient, FakeClient, GeminiClient, OpenAICompatClient
from app.mod_host import BackendRegistry
from app.rawlog import RawLogError
from app.store import StoreError
from tests.test_core import _BlockingFirstChat, make_core  # noqa: F401

CLEAR = "\r\033[2K"
UP_CLEAR = "\033[1A" + CLEAR
PROMPT = "你："


def _wait(event):
    assert event.wait(timeout=5), "expected event did not arrive"


def _unexpected(*args):
    pytest.fail(f"unexpected call: {args!r}")


class _RecordingStdout(io.StringIO):
    def __init__(self):
        super().__init__()
        self.blocks = []

    def write(self, block):
        self.blocks.append(block)
        return super().write(block)


@pytest.fixture
def terminal(monkeypatch):
    monkeypatch.setenv("COMPANION_RAW_INPUT", "1")
    monkeypatch.setattr(cli_chat, "_interactive", True)
    monkeypatch.setattr(cli_chat.sys, "stdin", SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr(cli_chat, "msvcrt", SimpleNamespace(getwch=_unexpected, kbhit=_unexpected))
    monkeypatch.setattr(cli_chat._console, "get_mode", lambda: None)
    stream = _RecordingStdout()
    writes, output = [], []

    def width(cols):
        monkeypatch.setattr(cli_chat.shutil, "get_terminal_size", lambda: os.terminal_size((cols, 24)))

    def write(block):
        writes.append(block)
        stream.write(block)

    def run(core, keys, **kwargs):
        keys = iter(keys)
        options = dict(
            read_key=lambda: next(keys), poll_key=lambda: True, write_fn=write,
            output_fn=output.append, base_window=0.0,
        )
        with monkeypatch.context() as patch:
            patch.setattr(cli_chat.sys, "stdout", stream)
            cli_chat.run_repl(core, **(options | kwargs))

    width(80)
    return SimpleNamespace(run=run, writes=writes, output=output, stream=stream, write=write, width=width)


def test_multiline_reply_and_submission_are_separate_atomic_blocks(make_core, terminal):
    core = make_core(replies=("甲|||乙\n丙",))
    replied = threading.Event()
    submit = CLEAR + "你：hi\n"
    reply = CLEAR + "TA：甲\nTA：乙\nTA：丙\n" + PROMPT

    def write(block):
        terminal.write(block)
        if "TA：" in block:
            replied.set()

    def keys():
        yield from "hi\r"
        _wait(replied)
        yield from "/exit\r"

    terminal.run(core, keys(), write_fn=write)
    assert [block for block in terminal.writes if "TA：" in block] == [reply]
    assert terminal.writes.count(submit) == 1
    assert terminal.writes.index(reply) == terminal.writes.index(submit) + 1
    assert reply.count(CLEAR) == 1
    assert submit.endswith("\n") and not submit.endswith("\n\n")
    assert "\n\n" not in "".join(terminal.writes)
    lines = reply.removeprefix(CLEAR).split("\n")
    assert lines[-1] == PROMPT and all(line.startswith("TA：") for line in lines[:-1])
    assert terminal.output == []


@pytest.mark.parametrize("draft", ["我还", "下一句"])
def test_reply_preserves_draft_then_submission_hides_prompt(make_core, terminal, monkeypatch, draft):
    core = make_core()
    client = core.client = _BlockingFirstChat(("回复", "第二次回复"))
    first_reply = threading.Event()
    second_reply = threading.Event()
    release_second = threading.Event()
    chat = client.chat

    def gated_chat(**kwargs):
        if client.calls == 1 and not release_second.wait(timeout=5):
            raise CoreError("timed out waiting to release the second chat")
        return chat(**kwargs)

    monkeypatch.setattr(client, "chat", gated_chat)
    first_submit = CLEAR + "你：hi\n"
    completed = draft + ("在" if draft == "我还" else "")
    second_submit = CLEAR + f"你：{completed}\n"

    def write(block):
        terminal.write(block)
        if "TA：回复\n" in block:
            first_reply.set()
        elif "TA：第二次回复\n" in block:
            second_reply.set()

    def keys():
        yield from "hi\r"
        _wait(client.started)
        yield from draft
        assert terminal.writes[-(len(draft) + 1):] == [first_submit, *draft]
        client.release.set()
        _wait(first_reply)
        assert terminal.writes[-1] == CLEAR + "TA：回复\n" + PROMPT + draft
        if completed != draft:
            yield "在"
        yield "\r"
        yield "x"
        assert terminal.writes[-2:] == [second_submit, "x"]
        release_second.set()
        _wait(second_reply)
        yield "\b"
        yield from "/exit\r"

    try:
        terminal.run(core, keys(), write_fn=write)
    finally:
        client.release.set()
    assert core.client.call_log[1][2].endswith(completed)
    assert "\n\n" not in "".join(terminal.writes)


def test_second_submission_before_first_reply_also_has_no_blank_line(make_core, terminal):
    core = make_core()
    client = core.client = _BlockingFirstChat(("回复", "再次回复"))
    replied = threading.Event()

    def write(block):
        terminal.write(block)
        if "TA：回复\n" in block:
            replied.set()

    def keys():
        yield from "hi\r"
        _wait(client.started)
        yield from "再一句\r"
        assert terminal.writes[-1] == CLEAR + "你：再一句\n"
        client.release.set()
        _wait(replied)

    try:
        terminal.run(core, keys(), write_fn=write)
    finally:
        client.release.set()
    submit = terminal.writes.index(CLEAR + "你：再一句\n")
    assert terminal.writes[submit + 1] == CLEAR + "TA：回复\n" + PROMPT
    assert "\n\n" not in "".join(terminal.writes)


@pytest.mark.parametrize("fallback", ["no_tty", "no_msvcrt", "custom_input"])
def test_fallback_does_not_use_key_or_block_hooks(make_core, terminal, monkeypatch, fallback):
    core = make_core(replies=("ok",))
    prompts = []
    lines = iter(["hi", "/exit"])

    def read(prompt):
        prompts.append(prompt)
        return next(lines)

    if fallback == "no_tty":
        monkeypatch.setattr(cli_chat.sys.stdin, "isatty", lambda: False)
    elif fallback == "no_msvcrt":
        monkeypatch.setattr(cli_chat, "msvcrt", None)

    if fallback != "custom_input":
        # Stand in for the default input so the identity check doesn't mask
        # the TTY / msvcrt condition that this case is testing.
        monkeypatch.setattr(cli_chat, "input", read, raising=False)
    else:
        assert cli_chat._should_take_over(input) is True
    terminal.run(core, (), input_fn=read, read_key=_unexpected, poll_key=_unexpected, write_fn=_unexpected)
    assert prompts[0] == PROMPT
    assert terminal.writes == []
    assert terminal.stream.getvalue().count("TA：ok") == 1
    assert terminal.output == []


@pytest.fixture
def default_terminal(terminal, monkeypatch):
    monkeypatch.delenv("COMPANION_RAW_INPUT", raising=False)
    return terminal


def test_default_path_without_env_uses_input_and_submits(make_core, default_terminal, monkeypatch):
    core = make_core(replies=("ok",))
    lines = iter(["hi", "/exit"])
    prompts, modes = [], []

    def read(prompt):
        prompts.append(prompt)
        return next(lines)

    # Make every original takeover condition true, so only the env gate prevents it.
    monkeypatch.setattr(cli_chat, "input", read, raising=False)
    monkeypatch.setattr(cli_chat._console, "set_mode", modes.append)
    default_terminal.run(
        core, (), input_fn=read, read_key=_unexpected, poll_key=_unexpected, write_fn=_unexpected,
    )

    assert len(prompts) == 2 and prompts[0] == PROMPT
    assert modes == []
    assert [(m.role, m.text) for m in core.raw_log.read_all()] == [("user", "hi"), ("assistant", "ok")]


def test_default_path_multiline_reply_is_single_atomic_write(make_core, default_terminal):
    lines = iter(["hi", "/exit"])
    default_terminal.run(make_core(replies=("甲|||乙\n丙",)), (), input_fn=lambda _: next(lines))

    replies = [block for block in default_terminal.stream.blocks if "TA：" in block]
    assert replies == [CLEAR + "TA：甲\nTA：乙\nTA：丙\n"]
    reply = replies[0]
    assert reply.count(CLEAR) == 1 and "\n\n" not in reply
    assert all(line.startswith("TA：") for line in reply.removeprefix(CLEAR).splitlines())
    assert default_terminal.output == []


def test_default_path_submission_clears_echo_without_extra_newline(make_core, default_terminal):
    lines = iter(["hi", "/exit"])
    default_terminal.run(make_core(replies=("ok",)), (), input_fn=lambda _: next(lines))

    writes = default_terminal.stream.blocks
    submit = UP_CLEAR + CLEAR + "你：hi\n"
    reply = CLEAR + "TA：ok\n"
    assert [block for block in writes if "你：hi" in block] == [submit]
    assert writes.index(reply) == writes.index(submit) + 1
    assert "\n\n" not in "".join(writes)


@pytest.mark.parametrize("text", ["a" * 6, "a" * 7])
def test_default_path_wrapped_echo_is_cleared_by_visual_rows(make_core, default_terminal, text):
    default_terminal.width(10)
    lines = iter([text, "/exit"])
    default_terminal.run(make_core(replies=("ok",)), (), input_fn=lambda _: next(lines))

    echo = PROMPT + text
    assert [block for block in default_terminal.stream.blocks if echo + "\n" in block] == [
        UP_CLEAR + cli_chat._clear_input_line(echo) + echo + "\n",
    ]


def test_default_path_slash_output_is_single_block_without_prefix(make_core, default_terminal):
    lines = iter(["/stats", "/exit"])
    default_terminal.run(make_core(), (), input_fn=lambda _: next(lines))

    assert default_terminal.stream.blocks == [
        CLEAR + "window_tokens: 0\nactive_cursor_id: 0\nmemory_count: 0\n"
        "memories_event: 0; memories_glossary: 0\n"
        "fallback_active: 0\n"
    ]
    assert default_terminal.output == []


def test_default_path_slash_after_async_reply_clears_enter_blank_line(make_core, default_terminal, monkeypatch):
    core = make_core()
    client = core.client = _BlockingFirstChat(("第一句|||第二句",))
    replied = threading.Event()
    original_write = default_terminal.stream.write

    def tracking_write(block):
        result = original_write(block)
        if "TA：第一句" in block:
            replied.set()
        return result

    monkeypatch.setattr(default_terminal.stream, "write", tracking_write)
    seq = iter(["hi", "/stats", "/stats", "/exit"])
    calls = 0

    def read(_prompt):
        nonlocal calls
        calls += 1
        text = next(seq)
        if calls == 2:
            # Simulate typing /stats before reply arrives, then pressing Enter after reply prints.
            _wait(client.started)
            client.release.set()
            _wait(replied)
        return text

    try:
        default_terminal.run(core, (), input_fn=read)
    finally:
        client.release.set()

    stats_blocks = [block for block in default_terminal.stream.blocks if "window_tokens:" in block]
    assert len(stats_blocks) == 2
    assert stats_blocks[0].startswith(UP_CLEAR)
    assert stats_blocks[1].startswith(CLEAR) and not stats_blocks[1].startswith(UP_CLEAR)


def test_default_path_long_message_after_async_reply_clears_only_one_row(make_core, default_terminal, monkeypatch):
    default_terminal.width(10)
    core = make_core()
    client = core.client = _BlockingFirstChat(("第一句|||第二句", "收到"))
    replied = threading.Event()
    original_write = default_terminal.stream.write

    def tracking_write(block):
        result = original_write(block)
        if "TA：第一句" in block:
            replied.set()
        return result

    monkeypatch.setattr(default_terminal.stream, "write", tracking_write)
    long_text = "a" * 25
    seq = iter(["hi", long_text, "/exit"])
    calls = 0

    def read(_prompt):
        nonlocal calls
        calls += 1
        text = next(seq)
        if calls == 2:
            _wait(client.started)
            client.release.set()
            _wait(replied)
        return text

    try:
        default_terminal.run(core, (), input_fn=read)
    finally:
        client.release.set()

    long_submits = [block for block in default_terminal.stream.blocks if f"你：{long_text}\n" in block]
    assert long_submits == [UP_CLEAR + f"你：{long_text}\n"]


def test_default_path_slash_before_reply_does_not_erase_barrier_reply(make_core, default_terminal, monkeypatch):
    core = make_core()
    client = core.client = _BlockingFirstChat(("回复",))
    original_barrier = cli_chat.TurnCoordinator.barrier

    def releasing_barrier(coordinator, **kwargs):
        client.release.set()
        return original_barrier(coordinator, **kwargs)

    monkeypatch.setattr(cli_chat.TurnCoordinator, "barrier", releasing_barrier)
    seq = iter(["hi", "/stats", "/exit"])
    calls = 0

    def read(_prompt):
        nonlocal calls
        calls += 1
        text = next(seq)
        if calls == 2:
            _wait(client.started)
        return text

    try:
        default_terminal.run(core, (), input_fn=read)
    finally:
        client.release.set()

    blocks = default_terminal.stream.blocks
    reply_index = next(i for i, block in enumerate(blocks) if "TA：回复\n" in block)
    stats_index = next(i for i, block in enumerate(blocks) if "window_tokens:" in block)
    assert stats_index > reply_index
    assert blocks[stats_index].startswith(CLEAR) and not blocks[stats_index].startswith(UP_CLEAR)


@pytest.mark.parametrize("interactive", [True, False])
@pytest.mark.parametrize("command", ["hi", "/stats"])
def test_default_path_multiline_errors_follow_reply_delivery(
    make_core, default_terminal, monkeypatch, interactive, command,
):
    core = make_core()
    lines = iter([command, "/exit"])

    def fail(*args, **kwargs):
        raise CoreError("第一行\n第二行")

    monkeypatch.setattr(core, "stats" if command == "/stats" else "generate", fail)
    monkeypatch.setattr(cli_chat, "_interactive", interactive)
    default_terminal.run(core, (), input_fn=lambda _: next(lines))

    if interactive:
        errors = [block for block in default_terminal.stream.blocks if "错误：" in block]
        assert errors == [CLEAR + "错误：第一行\n第二行\n"]
        assert default_terminal.output == []
    else:
        assert default_terminal.stream.blocks == []
        assert default_terminal.output == ["错误：第一行", "第二行"]


def test_only_submission_block_writes_newline_on_enter(make_core, terminal):
    core = make_core()
    client = core.client = _BlockingFirstChat(("回复",))

    def keys():
        yield from "hi\r"
        _wait(client.started)
        assert terminal.stream.getvalue() == PROMPT + "hi" + CLEAR + "你：hi\n"
        assert terminal.stream.getvalue().count("\n") == 1
        assert terminal.writes[-1] == CLEAR + "你：hi\n"
        client.release.set()

    try:
        terminal.run(core, keys())
    finally:
        client.release.set()


def test_backspace_removes_joined_surrogate_as_one_code_point(make_core, terminal):
    core = make_core(replies=("ok",))
    terminal.run(core, "你好\ud83d\ude00\b\r/exit\r")
    assert "😀" in terminal.writes
    assert "\ud83d" not in terminal.writes and "\ude00" not in terminal.writes
    assert CLEAR + "你：你好\n" in terminal.writes
    assert core.client.call_log[0][2].endswith("你好")


@pytest.mark.parametrize("exit_keys", ["/exit\r", "\x03", "\x1a", "\x04"])
def test_exit_or_interrupt_drains_in_flight_turn(make_core, terminal, monkeypatch, exit_keys):
    core = make_core()
    client = core.client = _BlockingFirstChat(("回复",))
    joining, returned = threading.Event(), threading.Event()

    def keys():
        yield from "hi\r"
        _wait(client.started)
        join = client.thread.join

        def observed_join(*args, **kwargs):
            joining.set()
            return join(*args, **kwargs)

        monkeypatch.setattr(client.thread, "join", observed_join)
        yield from exit_keys

    def run():
        terminal.run(core, keys())
        returned.set()

    repl = threading.Thread(target=run, daemon=True)
    repl.start()
    try:
        _wait(joining)
        assert not returned.is_set()
        if len(exit_keys) == 1:
            assert terminal.writes[-1] == CLEAR + "\n"
    finally:
        client.release.set()
        repl.join(timeout=5)

    assert returned.is_set() and not client.thread.is_alive()
    assert client.calls == 1
    assert CLEAR + "TA：回复\n" + PROMPT in terminal.writes
    assert [(m.role, m.text) for m in core.raw_log.read_all()] == [("user", "hi"), ("assistant", "回复")]


def test_extended_keys_tab_and_escape_are_ignored(make_core, terminal):
    core = make_core(replies=("ok", "ok"))
    terminal.run(core, "\x00H\ta\x1b\r\xe0Kb\r/exit\r")
    assert [message.text for message in core.raw_log.read_all() if message.role == "user"] == ["a", "b"]
    assert CLEAR + "你：a\n" in terminal.writes and CLEAR + "你：b\n" in terminal.writes


def test_polling_waits_before_retrying(make_core, terminal, monkeypatch):
    sleeps, polls, reads = [], [], []
    monkeypatch.setattr(cli_chat.time, "sleep", sleeps.append)

    def poll():
        polls.append(None)
        return len(polls) > 20

    def read():
        reads.append(len(polls))
        return "\x03"

    terminal.run(make_core(), (), poll_key=poll, read_key=read)
    assert reads == [21]
    assert len(sleeps) == 20 and all(0 < delay <= 0.02 for delay in sleeps)


def test_empty_enter_flushes_without_redrawing_prompt(make_core, terminal, monkeypatch):
    core = make_core(replies=("回复",))
    replied = threading.Event()
    flush = cli_chat.TurnCoordinator.flush
    flush_calls = []

    def observed_flush(coordinator):
        flush_calls.append(terminal.writes[-1])
        return flush(coordinator)

    def write(block):
        terminal.write(block)
        if "TA：回复" in block:
            replied.set()

    def keys():
        yield from "hi\r\r"
        _wait(replied)
        yield from "/exit\r"

    monkeypatch.setattr(cli_chat.TurnCoordinator, "flush", observed_flush)
    terminal.run(core, keys(), write_fn=write, base_window=3600.0)
    assert flush_calls == [CLEAR + "\n"]
    empty = terminal.writes.index(CLEAR + "\n")
    assert terminal.writes[empty + 1] == CLEAR + "TA：回复\n" + PROMPT


def test_slash_command_barrier_precedes_stats_output(make_core, terminal, monkeypatch):
    events = []
    barrier = cli_chat.TurnCoordinator.barrier

    def observed_barrier(coordinator):
        events.append("barrier")
        return barrier(coordinator)

    def write(block):
        terminal.write(block)
        if "window_tokens:" in block:
            events.append("stats")

    monkeypatch.setattr(cli_chat.TurnCoordinator, "barrier", observed_barrier)
    terminal.run(make_core(), "/stats\r/exit\r", write_fn=write)
    assert events == ["barrier", "stats"]
    assert (
        CLEAR + "window_tokens: 0\nactive_cursor_id: 0\nmemory_count: 0\n"
        "memories_event: 0; memories_glossary: 0\n"
        "fallback_active: 0\n" + PROMPT
    ) in terminal.writes


@pytest.mark.parametrize("original_mode", [0x1F7, None])
def test_console_restores_original_mode_when_available(make_core, terminal, monkeypatch, original_mode):
    modes = []
    monkeypatch.setattr(cli_chat._console, "get_mode", lambda: original_mode)
    monkeypatch.setattr(cli_chat._console, "set_mode", modes.append)
    terminal.run(make_core(), "/exit\r")
    assert modes == ([] if original_mode is None else [original_mode & ~0x0001, original_mode])


def test_defaults_to_stdout_block_writer_not_output_fn(make_core, terminal):
    core = make_core(replies=("甲|||乙\n丙",))
    terminal.run(core, "hi\r", write_fn=None)
    assert terminal.output == [] and terminal.writes == []
    assert CLEAR + "TA：甲\nTA：乙\nTA：丙\n" + PROMPT in terminal.stream.getvalue()


@pytest.mark.parametrize(("draft", "rows"), [("a" * 12, 2), ("a" * 31, 4), ("中文" * 3, 2)])
def test_reply_clears_all_wrapped_rows_of_hidden_prompt_draft(make_core, terminal, draft, rows):
    terminal.width(10)
    core = make_core()
    client = core.client = _BlockingFirstChat(("回复",))
    replied = threading.Event()

    def write(block):
        terminal.write(block)
        if "TA：回复" in block:
            replied.set()

    def keys():
        yield from "hi\r"
        _wait(client.started)
        yield from draft
        client.release.set()
        _wait(replied)

    try:
        terminal.run(core, keys(), write_fn=write)
    finally:
        client.release.set()
    assert [block for block in terminal.writes if "TA：回复" in block] == [
        CLEAR + UP_CLEAR * (rows - 1) + "TA：回复\n" + PROMPT + draft,
    ]


@pytest.mark.parametrize(("draft", "rows"), [("a" * 6, 1), ("a" * 7, 2), ("a" * 6 + "\u0301\u200d", 1)])
def test_visible_prompt_counts_in_wrapped_submission(make_core, terminal, monkeypatch, draft, rows):
    terminal.width(10)
    core = make_core(replies=("回复", "再回"))
    replied = threading.Event()
    submit = cli_chat.TurnCoordinator.submit

    def submit_with_fast_reply(coordinator, text):
        submit(coordinator, text)
        if text == "hi":
            # No post-submit state change may hide this already-drawn prompt.
            _wait(replied)

    def write(block):
        terminal.write(block)
        if "TA：回复" in block:
            replied.set()

    monkeypatch.setattr(cli_chat.TurnCoordinator, "submit", submit_with_fast_reply)
    terminal.run(core, "hi\r" + draft + "\r", write_fn=write)
    assert CLEAR + UP_CLEAR * (rows - 1) + f"你：{draft}\n" in terminal.writes


@pytest.mark.parametrize("bad_columns", [0, -1, "invalid", None])
def test_unusable_terminal_width_defaults_to_80(terminal, monkeypatch, bad_columns):
    def size():
        if bad_columns is None:
            raise OSError("console size not available")
        return SimpleNamespace(columns=bad_columns)

    monkeypatch.setattr(cli_chat.shutil, "get_terminal_size", size)
    assert cli_chat._clear_input_line("a" * 80) == CLEAR
    assert cli_chat._clear_input_line("a" * 81) == CLEAR + UP_CLEAR


@pytest.mark.parametrize("isatty", [True, False])
@pytest.mark.parametrize("has_msvcrt", [True, False])
@pytest.mark.parametrize("default_input", [True, False])
@pytest.mark.parametrize("interactive", [True, False])
@pytest.mark.parametrize("raw_env", ["1", "0", None])
def test_takeover_requires_all_five_conditions(monkeypatch, isatty, has_msvcrt, default_input, interactive, raw_env):
    if raw_env is None:
        monkeypatch.delenv("COMPANION_RAW_INPUT", raising=False)
    else:
        monkeypatch.setenv("COMPANION_RAW_INPUT", raw_env)
    monkeypatch.setattr(cli_chat, "_interactive", interactive)
    monkeypatch.setattr(cli_chat, "msvcrt", SimpleNamespace() if has_msvcrt else None)
    monkeypatch.setattr(cli_chat.sys, "stdin", SimpleNamespace(isatty=lambda: isatty))
    read = input if default_input else lambda _: ""
    assert cli_chat._should_take_over(read) is (
        raw_env == "1" and isatty and has_msvcrt and default_input and interactive
    )


def test_failed_write_exits_and_restores_mode(make_core, terminal, monkeypatch):
    modes = []
    monkeypatch.setattr(cli_chat._console, "get_mode", lambda: 1)
    monkeypatch.setattr(cli_chat._console, "set_mode", modes.append)

    def write(_):
        raise OSError("output closed")

    terminal.run(make_core(), (), write_fn=write, read_key=_unexpected, poll_key=_unexpected)
    assert modes == [0, 1]


def test_failed_ingestion_still_replaces_input_and_writes_newline(make_core, terminal, monkeypatch):
    core = make_core()

    def fail_ingestion(*args):
        raise CoreError("无法记录")

    monkeypatch.setattr(core, "ingest_user", fail_ingestion)
    terminal.run(core, "hi\r/exit\r")
    submit = terminal.writes.index(CLEAR + "你：hi\n")
    assert terminal.writes[submit + 1] == CLEAR + "错误：无法记录\n" + PROMPT
    assert core.client.calls == 0


def test_repl_prompt_after_committed_turn_shows_last_user_text(make_core):
    core = make_core()
    lines = iter(["你好", "/prompt", "/exit"])
    output = []
    before = core.raw_log.path.read_bytes() if core.raw_log.path.exists() else b""
    cli_chat.run_repl(core, input_fn=lambda _: next(lines), output_fn=output.append, base_window=0.0)
    after_turn = core.raw_log.path.read_bytes()
    [prompt_block] = [line for line in output if line.startswith("tags: ")]
    user_text_section = prompt_block.split("user_text:\n", 1)[1]
    assert user_text_section.splitlines()[-1] == "你好"
    assert core.raw_log.path.read_bytes() == after_turn  # /prompt is read-only.
    assert before != after_turn and core.client.calls == 1 and core.purify_client.calls == 0
    assert [(m.role, m.text) for m in core.raw_log.read_all()] == [("user", "你好"), ("assistant", "ok|||fine")]


def _run_purify_command(core, default_terminal, monkeypatch, drain, command="/purify"):
    monkeypatch.setattr(core.pager, "drain_pending", drain)
    lines = iter([command, "/exit"])
    default_terminal.run(core, (), input_fn=lambda _: next(lines))
    [block] = default_terminal.stream.blocks
    return block.removeprefix(CLEAR).removesuffix("\n")


def test_purify_command_drains_pending_and_reports_result(make_core, default_terminal, monkeypatch):
    core = make_core()
    calls = []

    def drain():
        calls.append("drain")
        return (2, 0)

    result = _run_purify_command(core, default_terminal, monkeypatch, drain)
    assert result == "purify: 已补齐 2 条归档记忆"
    assert calls == ["drain"]
    assert core.client.calls == core.purify_client.calls == 0


def test_purify_command_with_pending_failures_reports_both_counts(make_core, default_terminal, monkeypatch):
    result = _run_purify_command(make_core(), default_terminal, monkeypatch, lambda: (1, 3))
    assert result == "purify: 已补齐 1 条归档记忆；仍有 3 条失败，已继续缓存"


def test_purify_command_with_nothing_pending_reports_noop(make_core, default_terminal, monkeypatch):
    result = _run_purify_command(make_core(), default_terminal, monkeypatch, lambda: (0, 0))
    assert result == cli_chat.format_purify((0, 0))


def test_purify_command_ignores_arguments(make_core, default_terminal, monkeypatch):
    result = _run_purify_command(make_core(), default_terminal, monkeypatch, lambda: (4, 0), "/purify extra")
    assert result == cli_chat.format_purify((4, 0))
    assert "用法" not in result


def test_purify_command_does_not_call_model_and_is_registered_inline(make_core, default_terminal, monkeypatch):
    core = make_core()
    assert "/purify" not in cli_chat.build_default_registry(lambda _: "")
    result = _run_purify_command(core, default_terminal, monkeypatch, lambda: (3, 0))
    assert result == cli_chat.format_purify((3, 0))
    assert core.client.calls == core.purify_client.calls == 0


def test_format_purify_branches():
    assert cli_chat.format_purify((0, 0)) == "purify: 没有待补的记忆"
    assert cli_chat.format_purify((2, 0)) == "purify: 已补齐 2 条归档记忆"
    assert cli_chat.format_purify((1, 3)) == "purify: 已补齐 1 条归档记忆；仍有 3 条失败，已继续缓存"


def _start_test_drain_timer(monkeypatch, periodic_drain):
    threads = []

    def record_thread(**kwargs):
        thread = threading.Thread(**kwargs)
        threads.append(thread)
        return thread

    monkeypatch.setattr(cli_chat, "threading", SimpleNamespace(Event=threading.Event, Thread=record_thread))
    monkeypatch.setattr(cli_chat, "PURIFY_DRAIN_INTERVAL_SECONDS", 0.01)
    stop = cli_chat._start_purify_drain_timer(SimpleNamespace(periodic_drain=periodic_drain))
    [thread] = threads
    return stop, thread


def test_drain_timer_loop_calls_periodic_drain_and_stops(monkeypatch):
    ticked_twice = threading.Event()
    calls = []

    def drain():
        calls.append("tick")
        if len(calls) == 2:
            ticked_twice.set()

    stop, thread = _start_test_drain_timer(monkeypatch, drain)
    try:
        assert thread.name == "purify-drain" and thread.daemon
        _wait(ticked_twice)
    finally:
        stop.set()
        thread.join(timeout=2)

    assert not thread.is_alive()
    count = len(calls)
    threading.Event().wait(0.05)
    assert len(calls) == count


def test_drain_timer_swallows_periodic_drain_errors(monkeypatch, caplog):
    retried = threading.Event()
    calls = []

    def drain():
        calls.append("tick")
        if len(calls) == 1:
            raise RuntimeError("test drain failure")
        retried.set()

    stop, thread = _start_test_drain_timer(monkeypatch, drain)
    try:
        _wait(retried)
        assert thread.is_alive()
    finally:
        stop.set()
        thread.join(timeout=2)

    assert not thread.is_alive()
    assert (cli_chat.__name__, cli_chat.logging.WARNING, "后台提纯补齐失败：test drain failure") in caplog.record_tuples


def _run_digest_command(core, default_terminal, command):
    lines = iter([command, "/exit"])
    default_terminal.run(core, (), input_fn=lambda _: next(lines))
    [block] = default_terminal.stream.blocks
    return block.removeprefix(CLEAR).removesuffix("\n")


def test_digest_command_with_no_summaries_does_not_generate(make_core, default_terminal, monkeypatch):
    core = make_core()
    monkeypatch.setattr(cli_chat, "run_session_digest", _unexpected)

    assert _run_digest_command(core, default_terminal, "/digest") == "（还没有近况摘要）"
    assert core.client.calls == 0 == core.purify_client.calls
    assert "/digest" not in cli_chat.build_default_registry(lambda _: "")


def test_digest_now_with_too_few_turns_does_not_write_summary(make_core, default_terminal, monkeypatch):
    core = make_core()
    monkeypatch.delenv("COMPANION_SESSION_DIGEST", raising=False)
    path = cli_chat.Path(core.config.paths.memory_dir) / "session_summaries.jsonl"

    assert _run_digest_command(core, default_terminal, "/digest now").splitlines() == [
        "近况摘要未生成：user 消息不足 3 条",
        "（还没有近况摘要）",
    ]
    assert not path.exists()


def test_digest_now_reports_generated_summary(make_core, default_terminal, monkeypatch):
    core = make_core()
    calls = []

    def generate(actual_core):
        assert actual_core is core
        calls.append(actual_core)
        path = cli_chat.Path(actual_core.config.paths.memory_dir) / "session_summaries.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as target:
            target.write(
                '{"ts":1,"text":"测试近况","first_msg_id":1,"last_msg_id":6,'
                '"user_turns":3,"model":"fake-model"}\n'
            )
        return "ok"

    monkeypatch.setattr(cli_chat, "run_session_digest", generate)
    assert _run_digest_command(core, default_terminal, "/digest now").splitlines() == [
        "已生成近况摘要：",
        "- [1970-01-01 08:00] 测试近况",
    ]
    assert calls == [core]
    assert core.client.calls == 0 == core.purify_client.calls


def test_digest_with_invalid_argument_reports_usage(make_core, default_terminal):
    assert _run_digest_command(make_core(), default_terminal, "/digest bad") == "用法：/digest [now]"


@pytest.fixture
def mod_config_path(tmp_path, example_yaml_path, monkeypatch):
    cfg = yaml.safe_load(example_yaml_path.read_text(encoding="utf-8"))
    profiles = tmp_path / "profiles"
    profiles.mkdir()
    (profiles / "SOUL.md").write_text("静态角色", encoding="utf-8")
    (profiles / "USER.md").write_text("静态档案", encoding="utf-8")
    cfg["paths"] = {"memory_dir": str(profiles), "db_path": str(tmp_path / "episodic.db")}
    cfg["purify_backend"]["kind"] = "openai"
    cfg["api_keys"].update(gemini="unused-test-key", glm="unused-test-key")
    path = tmp_path / "config.yaml"

    def blocked(*args, **kwargs):
        pytest.fail("Core assembly must not initialize an SDK, call a model or load FastEmbed")

    monkeypatch.setattr("google.genai.Client", blocked)
    monkeypatch.setattr("openai.OpenAI", blocked)
    monkeypatch.setattr(GeminiClient, "chat", blocked)
    monkeypatch.setattr(OpenAICompatClient, "chat", blocked)
    monkeypatch.setattr(cli_chat, "FastEmbedEmbedder", blocked)

    def write(**mod_host):
        cfg.pop("mod_host", None)
        if mod_host:
            cfg["mod_host"] = dict(mod_host)
        # The loader resolves a relative ``mod_host.config_dir`` against the real project root,
        # so a real (non-example) declaration on the machine would leak into these offline tests.
        # Always pin an absolute, tmp-isolated directory -- for the no-argument case as well.
        cfg.setdefault("mod_host", {})["config_dir"] = str(tmp_path / "config" / "mods")
        path.write_text(yaml.safe_dump(cfg), encoding="utf-8")
        return path

    return write


def test_mod_config_path_isolates_declarations_from_simulated_project_root(
    mod_config_path, tmp_path, monkeypatch, caplog,
):
    """Even with a real declaration present under a simulated project root, none is read."""
    from pathlib import Path

    from app import mod_host as mod_host_module

    fake_root = tmp_path / "fake_project"
    real_declarations = fake_root / "config" / "mods"
    real_declarations.mkdir(parents=True)
    (fake_root / "ARCHITECTURE.md").write_text("stub", encoding="utf-8")
    (fake_root / "config.example.yaml").write_text("stub", encoding="utf-8")
    (real_declarations / "leak.yaml").write_text(
        yaml.safe_dump({"enabled": True, "module": "mods.leak"}), encoding="utf-8",
    )
    monkeypatch.setattr("app.config.find_repo_root", lambda *args, **kwargs: fake_root)

    inspected = []
    original_declaration = mod_host_module._declaration

    def spy(name, path):
        inspected.append(Path(path).resolve())
        return original_declaration(name, path)

    monkeypatch.setattr(mod_host_module, "_declaration", spy)

    isolated_dir = tmp_path / "config" / "mods"
    path = mod_config_path(enabled=True)
    core = cli_chat.build_core(path, embedder=FakeEmbedder(8))
    with core.store:
        assert Path(core.config.mod_host.config_dir) == isolated_dir
        assert core.mod_host.mods() == {}
        assert inspected == []
        assert not [record for record in caplog.records if "leak" in record.getMessage()]

    # Control: the spy really observes declaration reads, and the simulated file is a valid one.
    cfg = yaml.safe_load(path.read_text(encoding="utf-8"))
    cfg["mod_host"]["config_dir"] = str(real_declarations)
    control_path = tmp_path / "control.yaml"
    control_path.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    inspected.clear()
    control = cli_chat.build_core(control_path, embedder=FakeEmbedder(8))
    with control.store:
        assert [item.name for item in inspected] == ["leak.yaml"]


def test_build_core_disabled_mod_host_passes_no_hooks(mod_config_path, monkeypatch, caplog):
    core = cli_chat.build_core(mod_config_path(), embedder=FakeEmbedder(8))
    with core.store:
        assert core.config.mod_host.enabled is False
        assert core.gate is core.inject is core.mod_host is core.lifecycle is None
        assert isinstance(core.client, GeminiClient)
        assert core.raw_log.read_all() == []
        reads = Mock(side_effect=AssertionError("disabled host touched the inbox or log"))
        monkeypatch.setattr(core.store, "get_state", reads)
        monkeypatch.setattr(core.store, "set_state", reads)
        monkeypatch.setattr(core.raw_log, "read_all", reads)
        cli_chat.run_repl(core, input_fn=lambda _: "/exit")
        reads.assert_not_called()
        assert not [record for record in caplog.records if record.levelno >= logging.WARNING]


@pytest.mark.parametrize(("gate_enabled", "inject_enabled"), [(True, False), (False, False), (False, True)])
def test_build_core_enabled_host_passes_only_enabled_hooks(
    mod_config_path, gate_enabled, inject_enabled,
):
    path = mod_config_path(enabled=True, gate_enabled=gate_enabled, inject_enabled=inject_enabled)
    core = cli_chat.build_core(path, embedder=FakeEmbedder(8))
    with core.store:
        host = core.mod_host
        assert host is not None and core.lifecycle is not None
        assert core.gate == (host.gate_decision if gate_enabled else None)
        assert core.inject == (host.collect_dynamic_blocks if inject_enabled else None)
        assert host.view is not None and host.view.active_window() == ()


@pytest.mark.parametrize(("backend", "fail", "level"), [
    ("", False, None), ("ghost", False, logging.WARNING),
    ("custom", False, None), ("custom", True, logging.ERROR),
])
def test_build_core_backend_leaf(mod_config_path, monkeypatch, caplog, backend, fail, level):
    path = mod_config_path(enabled=True, backend=backend)
    custom_client = FakeClient(["x"])
    factory = Mock(return_value=custom_client, side_effect=RuntimeError("factory failure") if fail else None)
    if backend == "custom":
        class FakeHost(cli_chat.ModHost):
            def __init__(self, repo_root, config, *, view=None):
                assert repo_root == path.parent
                super().__init__(repo_root, config, view=view)
                assert self.backend_registry.register("custom", factory)

        monkeypatch.setattr(cli_chat, "ModHost", FakeHost)

    core = cli_chat.build_core(path, embedder=FakeEmbedder(8))
    with core.store:
        assert isinstance(core.mod_host.backend_registry, BackendRegistry)
        if backend == "custom":
            factory.assert_called_once_with(config=core.config)
            assert factory.call_args.kwargs["config"] is core.config
        else:
            factory.assert_not_called()
        if backend == "custom" and not fail:
            assert core.client is custom_client
        else:
            assert isinstance(core.client, GeminiClient)
        records = [record for record in caplog.records if record.levelno >= logging.WARNING]
        if level is None:
            assert records == []
        else:
            record, = records
            assert record.levelno == level
            assert ("not registered" if level == logging.WARNING else "failed to construct client") in record.getMessage()
            if fail:
                assert record.exc_info[1] is factory.side_effect


def test_run_repl_passes_hooks_to_coordinator(mod_config_path, monkeypatch):
    path = mod_config_path(enabled=True, gate_enabled=True, inject_enabled=True)
    core = cli_chat.build_core(path, embedder=FakeEmbedder(8))
    coordinator = SimpleNamespace(is_busy=lambda: False, submit=Mock(), barrier=Mock(), close=Mock(), flush=Mock())
    build_coordinator = Mock(return_value=coordinator)
    monkeypatch.setattr(cli_chat, "TurnCoordinator", build_coordinator)
    with core.store:
        cli_chat.run_repl(core, input_fn=lambda _: "/exit")
    build_coordinator.assert_called_once()
    assert build_coordinator.call_args.args == (core,)
    kwargs = build_coordinator.call_args.kwargs
    assert kwargs["gate"] is core.gate
    assert kwargs["inject"] is core.inject
    assert kwargs["host"] is core.mod_host
    assert kwargs["lifecycle"] is core.lifecycle
    coordinator.close.assert_called_once_with()
    coordinator.submit.assert_not_called()


def test_core_view_binding_and_read_failures(mod_config_path, monkeypatch, caplog):
    view = cli_chat._CoreView()
    assert (view.active_window(), view.last_recalled(), view.system_state("key")) == ((), (), None)
    core = cli_chat.build_core(mod_config_path(), embedder=FakeEmbedder(8))
    with core.store:
        view.bind(core)
        core.raw_log.append("user", "first")
        core.raw_log.append("user", "second")
        core.store.set_active_cursor(1)
        core.store.set_state("key", "value")
        core._last_prompt = SimpleNamespace(recalled_ids=("memory-id",))
        assert view.active_window() == (core.raw_log.read_all()[1],)
        assert view.last_recalled() == ("memory-id",)
        assert view.system_state("key") == "value"

        monkeypatch.setattr(core.raw_log, "active_window", Mock(side_effect=RawLogError("private log")))
        monkeypatch.setattr(core.store, "get_state", Mock(side_effect=StoreError("private state")))
        assert (view.active_window(), view.system_state("key")) == ((), None)
        assert [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING] == [
            "mod_host: active window unavailable", "mod_host: system state unavailable",
        ]


@pytest.fixture
def cli_main_core(tmp_path, monkeypatch):
    core = SimpleNamespace(
        store=nullcontext(), pager=object(), mod_host=None, lifecycle=Mock(),
        config=SimpleNamespace(logging=None, paths=SimpleNamespace(memory_dir=tmp_path), async_worker=AsyncWorkerCfg()),
    )
    monkeypatch.setattr(cli_chat, "build_core", lambda: core)
    monkeypatch.setattr(cli_chat, "_configure_logging", lambda _: None)
    monkeypatch.setattr(cli_chat, "set_interactive", lambda _: None)
    monkeypatch.setattr(cli_chat, "_start_purify_drain_timer", lambda _: SimpleNamespace(set=Mock()))
    monkeypatch.setattr(cli_chat, "start_idle_digest", lambda _: SimpleNamespace(set=Mock()))
    monkeypatch.setattr(cli_chat, "find_repo_root", lambda: tmp_path)
    monkeypatch.setattr(cli_chat, "build_snapshot_service", lambda *_: None)
    return core


@pytest.mark.parametrize("repl_fails", [False, True])
def test_main_dispatchs_process_lifecycle_and_worker(cli_main_core, monkeypatch, repl_fails):
    core = cli_main_core
    calls = []
    core.mod_host = SimpleNamespace(call_hook=calls.append)
    core.lifecycle = cli_chat._CoreLifecycle(core.mod_host)

    def worker(actual_core, *, is_busy):
        assert actual_core is core and is_busy() is False
        return SimpleNamespace(start=lambda: calls.append("start"), stop=lambda: calls.append("stop"))

    def repl(actual_core, **kwargs):
        assert actual_core is core and calls == ["on_process_start", "start"]
        if repl_fails:
            raise CoreError("test REPL failure")

    monkeypatch.setattr(cli_chat, "AsyncWorker", worker)
    monkeypatch.setattr(cli_chat, "run_repl", repl)
    assert cli_chat.main() == int(repl_fails)
    assert calls == ["on_process_start", "start", "stop", "on_session_end", "on_process_stop"]


def test_main_without_mod_host_skips_lifecycle_and_disabled_worker_thread(cli_main_core, monkeypatch, caplog):
    repl = Mock()
    thread = Mock(side_effect=AssertionError("disabled worker attempted to create a thread"))
    monkeypatch.setattr(cli_chat, "run_repl", repl)
    monkeypatch.setattr(cli_chat.threading, "Thread", thread)
    assert cli_chat.main() == 0
    repl.assert_called_once()
    cli_main_core.lifecycle.assert_not_called()
    thread.assert_not_called()
    assert not [record for record in caplog.records if record.levelno >= logging.WARNING]


def test_chat_client_chat_signature_unchanged():
    params = inspect.signature(ChatClient.chat).parameters
    assert list(params) == ["self", "system_instruction", "history", "user_text"]
    assert all(params[name].kind is inspect.Parameter.KEYWORD_ONLY for name in list(params)[1:])


def test_build_core_disabled_host_ignores_enabled_switches(mod_config_path, caplog):
    path = mod_config_path(enabled=False, gate_enabled=True, inject_enabled=True)
    core = cli_chat.build_core(path, embedder=FakeEmbedder(8))
    with core.store:
        assert core.config.mod_host.enabled is False
        assert core.gate is None and core.inject is None
        assert core.mod_host is None and core.lifecycle is None
        assert isinstance(core.client, GeminiClient)
        assert not [record for record in caplog.records if record.levelno >= logging.WARNING]


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("gate_enabled", [False, True])
@pytest.mark.parametrize("inject_enabled", [False, True])
def test_build_core_enabled_switches_with_disabled_subswitches(
    mod_config_path, enabled, gate_enabled, inject_enabled,
):
    path = mod_config_path(enabled=enabled, gate_enabled=gate_enabled, inject_enabled=inject_enabled)
    core = cli_chat.build_core(path, embedder=FakeEmbedder(8))
    expected_gate = enabled and gate_enabled
    expected_inject = enabled and inject_enabled
    with core.store:
        assert (core.gate is None) == (not expected_gate)
        assert (core.inject is None) == (not expected_inject)
        assert (core.mod_host is None) == (not enabled)


@pytest.fixture
def _media_config_path(mod_config_path):
    def write(*, media=None, models=None, fallback=None, **mod_host):
        path = mod_config_path(**mod_host)
        cfg = yaml.safe_load(path.read_text(encoding="utf-8"))
        cfg.pop("media", None)
        if media is not None:
            cfg["media"] = media
        if models is not None:
            cfg["models"].update(models)
            if models.get("main_chat_protocol") == "openai":
                cfg["endpoints"]["gemini"] = "https://main.invalid/v1"
        if fallback is not None:
            cfg["fallback"].update(fallback)
        if mod_host:
            # The config loader resolves relative mod paths against the project root.
            cfg["mod_host"]["config_dir"] = str(path.parent / "config" / "mods")
        path.write_text(yaml.safe_dump(cfg), encoding="utf-8")
        return path

    return write


@pytest.fixture
def _write_cli_test_mod(tmp_path, monkeypatch):
    import sys

    def is_mod(name):
        return name == "mods" or name.startswith("mods.")

    for name in tuple(sys.modules):
        if is_mod(name):
            monkeypatch.delitem(sys.modules, name)

    def write(*, source="", **extra):
        declaration = tmp_path / "config" / "mods" / "x.yaml"
        declaration.parent.mkdir(parents=True)
        declaration.write_text(yaml.safe_dump({"enabled": True, "module": "mods.x", **extra}), encoding="utf-8")
        module = tmp_path / "mods" / "x" / "__init__.py"
        module.parent.mkdir(parents=True)
        module.write_text(source, encoding="utf-8")

    yield write

    for name in tuple(sys.modules):
        if is_mod(name):
            del sys.modules[name]


@pytest.mark.parametrize(("protocol", "client_type"), [("google", GeminiClient), ("openai", OpenAICompatClient)])
@pytest.mark.parametrize("host_enabled", [False, True])
def test_build_core_c0_defaults_to_no_capabilities(_media_config_path, caplog, protocol, client_type, host_enabled):
    switches = {"enabled": True} if host_enabled else {}
    path = _media_config_path(models={"main_chat_protocol": protocol}, **switches)
    core = cli_chat.build_core(path, embedder=FakeEmbedder(8))
    with core.store:
        assert not core.config.media.enabled
        assert isinstance(core.client, client_type)
        assert core.client.capabilities == core.capabilities() == frozenset()
        host = core.mod_host
        if host_enabled:
            assert host is not None and host.capabilities() == frozenset()
            assert host.has("media.in.image") is False
        else:
            assert host is None
        assert not [record for record in caplog.records if record.levelno >= logging.WARNING]


@pytest.mark.parametrize(("protocol", "client_type"), [("google", GeminiClient), ("openai", OpenAICompatClient)])
def test_build_core_c0_injects_image_capability(_media_config_path, protocol, client_type):
    path = _media_config_path(
        enabled=True, media={"enabled": True, "input": ["image"]},
        models={"main_chat_protocol": protocol, "main_chat_input": ["image", "audio"]},
    )
    core = cli_chat.build_core(path, embedder=FakeEmbedder(8))
    with core.store:
        expected = frozenset({"media.in.image"})
        assert isinstance(core.client, client_type)
        assert core.client.capabilities == core.capabilities() == core.mod_host.capabilities() == expected
        assert core.mod_host.has("media.in.image") is True
        assert core.mod_host.has("media.in.audio") is False


def test_build_core_c0_intersects_media_and_model_inputs(_media_config_path):
    path = _media_config_path(
        media={"enabled": True, "input": ["audio"]}, models={"main_chat_input": ["image"]},
    )
    core = cli_chat.build_core(path, embedder=FakeEmbedder(8))
    with core.store:
        assert core.client.capabilities == core.capabilities() == frozenset()


def test_build_core_c0_intersects_capabilities_with_fallback(_media_config_path):
    path = _media_config_path(
        enabled=True, media={"enabled": True, "input": ["image"]}, models={"main_chat_input": ["image"]},
        fallback={
            "enabled": True, "model": "unused-fallback-model", "api_key": "unused-test-key",
            "endpoint": "https://fallback.invalid/v1",
        },
    )
    core = cli_chat.build_core(path, embedder=FakeEmbedder(8))
    with core.store:
        assert isinstance(core.fallback_client, OpenAICompatClient)
        assert core.fallback_client.capabilities == frozenset()
        assert core.client.capabilities == frozenset({"media.in.image"})
        assert core.capabilities() == core.mod_host.capabilities() == frozenset()


@pytest.mark.parametrize("factory_fails", [False, True])
def test_build_core_c0_preserves_legacy_backend_factory(_media_config_path, monkeypatch, factory_fails):
    class LegacyClient:
        def chat(self, *, system_instruction, history, user_text):
            return "x"

    legacy = LegacyClient()
    factory = Mock(return_value=legacy, side_effect=RuntimeError("factory failure") if factory_fails else None)

    class HostWithBackend(cli_chat.ModHost):
        def __init__(self, repo_root, config, *, view=None):
            super().__init__(repo_root, config, view=view)
            assert self.backend_registry.register("custom", factory)

    monkeypatch.setattr(cli_chat, "ModHost", HostWithBackend)
    path = _media_config_path(
        enabled=True, backend="custom", media={"enabled": True, "input": ["image"]},
        models={"main_chat_input": ["image"]},
    )
    core = cli_chat.build_core(path, embedder=FakeEmbedder(8))
    with core.store:
        factory.assert_called_once_with(config=core.config)
        if factory_fails:
            assert isinstance(core.client, GeminiClient)
            expected = frozenset({"media.in.image"})
            assert core.client.capabilities == expected
        else:
            assert core.client is legacy
            expected = frozenset()
        assert core.capabilities() == core.mod_host.capabilities() == expected


@pytest.mark.parametrize("media_enabled", [False, True])
def test_build_core_c0_mod_requires_negotiated_capability(_media_config_path, _write_cli_test_mod, caplog, media_enabled):
    _write_cli_test_mod(requires=["media.in.image"])
    path = _media_config_path(
        enabled=True, media={"enabled": media_enabled, "input": ["image"]}, models={"main_chat_input": ["image"]},
    )
    core = cli_chat.build_core(path, embedder=FakeEmbedder(8))
    with core.store:
        host = core.mod_host
        assert host is not None and ("x" in host.mods()) is media_enabled
        warnings = [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]
        assert warnings and all("media.in.image" in msg and "for x rejected" in msg for msg in warnings)
        assert not [record for record in caplog.records if record.levelno >= logging.ERROR]


def test_build_core_c0_reload_leaves_mod_without_requires_unchanged(
    _media_config_path, _write_cli_test_mod, monkeypatch, caplog,
):
    import sys

    _write_cli_test_mod(source="IMPORT_TOKEN = object()\n")
    initial = []

    class ObservedHost(cli_chat.ModHost):
        def __init__(self, repo_root, config, *, view=None):
            super().__init__(repo_root, config, view=view)
            module = sys.modules["mods.x"]
            initial.append((dict(self.mods()), module, module.IMPORT_TOKEN))

    monkeypatch.setattr(cli_chat, "ModHost", ObservedHost)
    core = cli_chat.build_core(_media_config_path(enabled=True), embedder=FakeEmbedder(8))
    with core.store:
        (before, module, token), = initial
        assert set(before) == {"x"} and core.mod_host.mods() == before
        assert sys.modules["mods.x"] is module and module.IMPORT_TOKEN is token
        assert core.mod_host.capabilities() == frozenset()
        assert not [record for record in caplog.records if record.levelno >= logging.WARNING]


def test_build_core_c0_capability_wiring_structure():
    import ast

    params = inspect.signature(cli_chat._default_client_factory).parameters
    assert params["capabilities"].kind is inspect.Parameter.KEYWORD_ONLY
    calls = [node for node in ast.walk(ast.parse(inspect.getsource(cli_chat.build_core))) if isinstance(node, ast.Call)]
    constructor, = (call for call in calls if isinstance(call.func, ast.Name) and call.func.id == "CompanionCore")
    injection, = (
        call for call in calls if isinstance(call.func, ast.Attribute) and call.func.attr == "set_capabilities"
    )
    assert constructor.lineno < injection.lineno


@pytest.mark.parametrize(("name", "baseline_sha256"), [
    # C4' (Stage 4) deliberately re-baselines run_repl: the outbound-media dispatch wiring
    # (optional on_outbound_media keyword, forwarded only in the enabled state) is an intended
    # contract change, not a deleted assertion. main is still the 7324135 baseline.
    ("run_repl", "3b9880c427f32ba438626d8de3df5f95270f0aa0e00cc1401921657307a25f8e"),
    # v0.3.1 re-baselines main: --config support + skipping duplicate background timers when
    # async_worker.enabled=True.
    ("main", "cf5936ff187aa32ccaaf88f3edf6416e15c315a2235419523ab6c58b8f646b0f"),
])
def test_cli_c0_repl_and_main_source_matches_baseline(name, baseline_sha256):
    import ast
    import hashlib

    # SHA-256 of the AST-extracted function source; run_repl was re-baselined by C4' Stage 4
    # (outbound media dispatch wiring) while main remains the 7324135 baseline.
    source = inspect.getsource(cli_chat)
    node, = (node for node in ast.parse(source).body if isinstance(node, ast.FunctionDef) and node.name == name)
    assert hashlib.sha256(ast.get_source_segment(source, node).encode("utf-8")).hexdigest() == baseline_sha256


def test_cli_c4_run_repl_forwards_outbound_media_only_when_enabled():
    import ast

    # Structural companion to the hash baseline above, so the contract change cannot degrade
    # into a self-referential hash: the pre-existing TurnCoordinator keywords must survive and
    # on_outbound_media may only be forwarded through a gate that is off in the closed state.
    source = inspect.getsource(cli_chat)
    node, = (n for n in ast.parse(source).body if isinstance(n, ast.FunctionDef) and n.name == "run_repl")
    calls = [
        call for call in ast.walk(node)
        if isinstance(call, ast.Call) and isinstance(call.func, ast.Name) and call.func.id == "TurnCoordinator"
    ]
    (call,) = calls
    assert len(call.args) == 1  # core stays the only positional argument.
    keywords = {kw.arg for kw in call.keywords}
    assert {
        "base_window", "on_user_message", "on_reply", "on_error", "gate", "inject", "host", "lifecycle",
    } <= keywords
    assert None in keywords  # exactly one **outbound_kwargs expansion.

    (forwarded,) = (kw.value for kw in call.keywords if kw.arg is None)
    assert isinstance(forwarded, ast.Name) and forwarded.id == "outbound_kwargs"

    (kwargs_assign,) = [
        stmt for stmt in ast.walk(node)
        if isinstance(stmt, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == "outbound_kwargs" for target in stmt.targets)
    ]
    mapping = kwargs_assign.value
    # The gate is the outer expression: `outbound_kwargs = {"on_outbound_media": outbound_media}
    # if outbound_media is not None else {}`. The keyword exists only when a callback was resolved;
    # in the closed state the empty dict forwards nothing extra.
    assert isinstance(mapping, ast.IfExp)
    assert isinstance(mapping.test, ast.Compare)
    assert isinstance(mapping.test.left, ast.Name) and mapping.test.left.id == "outbound_media"
    assert len(mapping.test.ops) == 1 and isinstance(mapping.test.ops[0], ast.IsNot)
    (comparator,) = mapping.test.comparators
    assert isinstance(comparator, ast.Constant) and comparator.value is None
    body = mapping.body
    assert isinstance(body, ast.Dict) and len(body.keys) == 1
    (key,) = body.keys
    assert isinstance(key, ast.Constant) and key.value == "on_outbound_media"
    assert isinstance(body.values[0], ast.Name) and body.values[0].id == "outbound_media"
    orelse = mapping.orelse
    # Closed state: an empty dict, so no additional keyword is ever forwarded.
    assert isinstance(orelse, ast.Dict) and len(orelse.keys) == 0

    (guard,) = [
        branch for branch in ast.walk(node)
        if isinstance(branch, ast.If)
        and any(
            isinstance(stmt, ast.Assign)
            and any(isinstance(target, ast.Name) and target.id == "outbound_media" for target in stmt.targets)
            for stmt in branch.body
        )
    ]
    assert isinstance(guard.test, ast.BoolOp) and isinstance(guard.test.op, ast.And)
    referenced = {
        sub.attr for sub in ast.walk(guard.test) if isinstance(sub, ast.Attribute)
    } | {
        sub.value for sub in ast.walk(guard.test)
        if isinstance(sub, ast.Constant) and isinstance(sub.value, str)
    }
    assert {"config", "media", "enabled", "media_library"} <= referenced

    defaults = [
        stmt for stmt in node.body
        if isinstance(stmt, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == "outbound_media" for target in stmt.targets)
    ]
    assert defaults and isinstance(defaults[0].value, ast.Constant) and defaults[0].value.value is None


# ------------------------------------------------- inbound / outbound media direction switches


def test_build_core_media_default_direction_switches_match_current_behaviour(_media_config_path):
    path = _media_config_path(
        media={"enabled": True, "input": ["image"]}, models={"main_chat_input": ["image"]},
    )
    core = cli_chat.build_core(path, embedder=FakeEmbedder(8))
    with core.store:
        assert (core.config.media.inbound_enabled, core.config.media.outbound_enabled) == (True, True)
        assert core.client.capabilities == frozenset({"media.in.image"})
        assert core.context_builder._media_placeholder is True
        assert core.media_library is not None


def test_build_core_media_inbound_disabled_closes_direct_read_only(_media_config_path):
    path = _media_config_path(
        media={"enabled": True, "input": ["image"], "inbound_enabled": False},
        models={"main_chat_input": ["image"]},
    )
    core = cli_chat.build_core(path, embedder=FakeEmbedder(8))
    with core.store:
        assert core.config.media.enabled and core.config.media.inbound_enabled is False
        # Inbound closed: no declared input capability and no history placeholder.
        assert core.client.capabilities == core.capabilities() == frozenset()
        assert core.context_builder._media_placeholder is False
        # The library still exists, so the outbound/service side is untouched.
        assert core.media_library is not None

