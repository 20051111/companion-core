"""CC-03: exercise both input paths without starting a turn worker or connecting to QQ."""

import json
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app import cli_chat
from app.adapters import qq_gateway


class FakeHost:
    def __init__(self):
        self.calls = []

    def dispatch_mod_command(self, name, argument, *, is_admin):
        self.calls.append((name, argument, is_admin))
        return {"/probe": "执行成功", "/silent": ""}.get(name)


@pytest.fixture
def core(tmp_path, monkeypatch):
    config = SimpleNamespace(
        paths=SimpleNamespace(memory_dir=tmp_path / "profiles"),
        media=SimpleNamespace(enabled=False),
        mod_host=SimpleNamespace(enabled=True),
        qq=SimpleNamespace(admin_user_ids=(1,), allow_private=True, allow_group_ids=(42,), debounce_window=0),
    )
    coordinator = Mock(spec=["is_busy", "submit", "barrier", "close"])
    coordinator.is_busy.return_value = False
    for adapter in (cli_chat, qq_gateway):
        monkeypatch.setattr(adapter, "TurnCoordinator", Mock(return_value=coordinator))
    monkeypatch.setattr(cli_chat, "_interactive", False)
    return SimpleNamespace(config=config, on_fallback=None, mod_host=FakeHost(), turns=coordinator)


def _run(core, channel, lines, *, user_id=1):
    output = []
    if channel == "cli":
        inputs = iter([*lines, "/exit"])
        cli_chat.run_repl(core, input_fn=lambda prompt: next(inputs), output_fn=output.append)
        return output

    gateway = qq_gateway.QQGateway(
        core, core.config, ws_factory=lambda: pytest.fail("unexpected connection"),
        downloader=lambda url: pytest.fail("unexpected download"),
        snapshot_service=SimpleNamespace(is_configured=False),
    )
    gateway._ws = SimpleNamespace(send=output.append)
    for line in lines:
        event = {
            "post_type": "message", "message_type": channel, "user_id": user_id,
            "message": [{"type": "text", "data": {"text": line}}],
        }
        if channel == "group":
            event["group_id"] = 42
        gateway.handle_event(json.dumps(event))

    messages = []
    for raw in output:
        payload = json.loads(raw)
        assert payload["action"] == f"send_{channel}_msg"
        params = payload["params"]
        assert params["group_id"] == 42 if channel == "group" else params["user_id"] == user_id
        messages.append(params["message"])
    return messages


@pytest.mark.parametrize("channel", ["cli", "private", "group"])
def test_admin_dispatch_preserves_arguments_and_builtin_precedence(core, channel):
    argument = '模拟  明天 09:30 /路径 "A B"'
    output = _run(core, channel, [f"/probe {argument}", "/silent", "/search", "/unknown x"])
    assert core.mod_host.calls == [
        ("/probe", argument, True), ("/silent", "", True), ("/unknown", "x", True),
    ]
    assert output == ["执行成功", "用法：/search <关键词>", "未知命令：/unknown"]
    core.turns.submit.assert_not_called()


def test_cli_routes_after_barrier_without_intercepting_snapshot(core):
    events = []
    core.turns.barrier.side_effect = lambda: events.append("barrier")

    def dispatch(name, argument, *, is_admin):
        events.append((name, argument, is_admin))
        return "命中"

    core.mod_host.dispatch_mod_command = dispatch
    snapshot = Mock()
    snapshot.run.return_value = "预览"
    lines = iter(["/match test  甲  乙", "/snapshot /probe", "/snapshot dry", "/quit"])
    cli_chat.run_repl(core, lambda _: next(lines), events.append, snapshot_service=snapshot)
    assert events == [
        "barrier", ("/match", "test  甲  乙", True), "命中",
        "barrier", "用法：/snapshot [dry]", "barrier", "预览",
    ]
    snapshot.run.assert_called_once()
    assert snapshot.run.call_args.args == (True,)
    core.turns.submit.assert_not_called()


def test_cli_main_raw_editor_consumes_silent_command_before_next_line(core, tmp_path, monkeypatch):
    core.store = nullcontext()
    core.config.logging = Mock()
    core.pager = Mock()
    core.history = Mock(return_value=[])
    core.mod_host.call_hook = Mock()
    core.lifecycle = Mock()
    monkeypatch.setattr(cli_chat, "build_core", lambda: core)
    monkeypatch.setattr(cli_chat, "_configure_logging", Mock())
    monkeypatch.setattr(cli_chat, "_start_purify_drain_timer", Mock())
    monkeypatch.setattr(cli_chat, "AsyncWorker", Mock())
    monkeypatch.setattr(cli_chat, "start_idle_digest", Mock(return_value=None))
    monkeypatch.setattr(cli_chat, "find_repo_root", lambda: tmp_path)
    monkeypatch.setattr(cli_chat, "build_snapshot_service", Mock())
    monkeypatch.setenv("COMPANION_RAW_INPUT", "1")
    monkeypatch.setattr(cli_chat, "sys", SimpleNamespace(
        stdin=SimpleNamespace(isatty=lambda: True), stdout=SimpleNamespace(isatty=lambda: True),
    ))
    monkeypatch.setattr(cli_chat._console, "get_mode", lambda: None)
    monkeypatch.setattr(cli_chat.shutil, "get_terminal_size", lambda: SimpleNamespace(columns=80))
    keys = iter("/silent\r/probe 模拟  甲\r/unknown\r/exit\r")
    monkeypatch.setattr(cli_chat, "msvcrt", SimpleNamespace(getwch=keys.__next__, kbhit=lambda: True))
    writes = []
    monkeypatch.setattr(cli_chat, "_write_stdout", writes.append)

    assert cli_chat.main() == 0
    assert core.mod_host.calls == [("/silent", "", True), ("/probe", "模拟  甲", True), ("/unknown", "", True)]
    assert [block for block in writes if block.endswith("\n你：")] == [
        cli_chat._CLEAR_LINE + "执行成功\n你：", cli_chat._CLEAR_LINE + "未知命令：/unknown\n你：",
    ]
    assert core.turns.barrier.call_count == 3
    core.turns.submit.assert_not_called()


@pytest.mark.parametrize("channel", ["cli", "private", "group"])
def test_normal_chat_bypasses_dispatch(core, channel):
    text = "聊聊 /probe 怎么用"
    assert _run(core, channel, [text]) == []
    assert core.mod_host.calls == []
    core.turns.submit.assert_called_once()
    assert core.turns.submit.call_args.args[0] == text
    core.turns.barrier.assert_not_called()


@pytest.mark.parametrize("channel", ["cli", "private", "group"])
@pytest.mark.parametrize("mode", ["disabled", "missing"])
def test_without_host_keeps_legacy_command_handling(core, channel, mode):
    if mode == "disabled":
        core.config.mod_host.enabled = False
        core.mod_host = None  # build_core disconnects the host when hooks are disabled.
    else:
        del core.mod_host
    assert _run(core, channel, ["/probe", "/search"]) == ["未知命令：/probe", "用法：/search <关键词>"]
    core.turns.submit.assert_not_called()


@pytest.mark.parametrize(("channel", "admins", "submit"), [
    ("private", (1,), False),
    ("group", (1,), True),
    ("private", (), True),
    ("group", (), True),
])
def test_qq_nonadmin_slash_text_follows_chat_allowlist(core, channel, admins, submit):
    core.config.qq.admin_user_ids = admins
    text = "/probe 立即执行"
    assert _run(core, channel, [text], user_id=2) == []
    assert core.mod_host.calls == []
    core.turns.barrier.assert_not_called()
    if submit:
        core.turns.submit.assert_called_once_with(text, None, media_note="")
    else:
        core.turns.submit.assert_not_called()
