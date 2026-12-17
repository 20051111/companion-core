"""CC-11: /match test administrator hit preview through a real ModHost and both adapters."""

import json
import logging
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock

import pytest

from app import cli_chat, mod_host
from app.adapters import qq_gateway
from app.config import AsyncWorkerCfg, ModHostCfg
from app.rule_matcher import RuleHit, RuleMatcher


_QUERY = "今天天气怎么样，书架上那本呢"
_ARGUMENT = f"test  {_QUERY}"


def _config(*, enabled=True):
    return SimpleNamespace(
        mod_host=ModHostCfg(enabled=enabled), async_worker=AsyncWorkerCfg(enabled=False)
    )


def _host(root, *, enabled=True):
    return mod_host.ModHost(root, _config(enabled=enabled))


@pytest.fixture
def declare(tmp_path, monkeypatch):
    modules = {}
    directory = tmp_path / ModHostCfg(enabled=True).config_dir
    directory.mkdir(parents=True)
    monkeypatch.setattr(mod_host, "_import_mod", lambda root, decl: modules[decl.name])

    def add(name, *, rules=(), enabled=True):
        module = ModuleType(f"mods.{name}")
        module.handles = []
        module.registrations = []
        module.calls = []

        def bind_rules(handle):
            module.handles.append(handle)
            for rule_id, options in rules:
                module.registrations.append((rule_id, handle.register(rule_id, **options)))

        def recorder(label):
            def hook(*args, **kwargs):
                module.calls.append(label)
                return ()

            return hook

        module.bind_rules = bind_rules
        module.on_turn_start = recorder("on_turn_start")
        module.on_turn_end = recorder("on_turn_end")
        module.dynamic_blocks = recorder("dynamic_blocks")
        module.poll_outbound = recorder("poll_outbound")
        modules[name] = module
        path = directory / f"{name}.yaml"
        path.write_text(
            f"enabled: {str(enabled).lower()}\nmodule: mods.{name}\n", encoding="utf-8"
        )
        module.declaration = path
        return module

    return add


@pytest.fixture
def spy(monkeypatch):
    """Record every engine entry point so a preview can be told apart from a turn scan."""
    calls = []
    preview = RuleMatcher.preview
    scan_turn = RuleMatcher.scan_turn

    def recording_preview(self, text):
        result = preview(self, text)
        calls.append(("preview", text, result))
        return result

    def recording_scan(self, text):
        result = scan_turn(self, text)
        calls.append(("scan_turn", text, result))
        return result

    monkeypatch.setattr(RuleMatcher, "preview", recording_preview)
    monkeypatch.setattr(RuleMatcher, "scan_turn", recording_scan)
    return calls


def _kinds(calls):
    return [kind for kind, _, _ in calls]


def _texts(calls, kind):
    return [text for recorded, text, _ in calls if recorded == kind]


def _hits(calls):
    return [hit for kind, _, result in calls if kind == "preview" for hit in result]


def _assert_idle(modules):
    for module in modules:
        assert module.calls == []


def test_admin_preview_reports_owner_rule_and_fragment_for_every_mod(tmp_path, declare, spy):
    alpha = declare("alpha", rules=(("weather", {"keywords": ("天气",), "carry_turns": 2}),))
    beta = declare("beta", rules=(("shelf", {"regexes": (r"书[架单]",), "carry_turns": 0}),))
    host = _host(tmp_path)
    assert [ok for _, ok in alpha.registrations] == [True]
    assert [ok for _, ok in beta.registrations] == [True]

    reply = host.dispatch_mod_command("/match", _ARGUMENT, is_admin=True)

    assert isinstance(reply, str) and reply.strip()
    for token in ("alpha", "beta", "weather", "shelf", "天气", "书架"):
        assert token in reply
    assert set(_kinds(spy)) == {"preview"}
    assert all(isinstance(text, str) and _QUERY in text for text in _texts(spy, "preview"))
    assert {(hit.owner, hit.rule_id, hit.fragment) for hit in _hits(spy)} == {
        ("alpha", "weather", "天气"),
        ("beta", "shelf", "书架"),
    }
    _assert_idle((alpha, beta))


def test_preview_is_stateless_and_never_touches_carry_windows(tmp_path, declare, spy):
    alpha = declare("alpha", rules=(("weather", {"keywords": ("天气",), "carry_turns": 3}),))
    host = _host(tmp_path)
    first = host.dispatch_mod_command("/match", _ARGUMENT, is_admin=True)
    second = host.dispatch_mod_command("/match", _ARGUMENT, is_admin=True)

    assert isinstance(first, str) and isinstance(second, str)
    assert first == second
    assert "scan_turn" not in _kinds(spy)
    assert len(_texts(spy, "preview")) >= 2
    hits = _hits(spy)
    assert hits and all(isinstance(hit, RuleHit) and hit.carried is False for hit in hits)
    assert {hit.fragment for hit in hits} == {"天气"}
    _assert_idle((alpha,))


def test_no_hit_and_missing_argument_answer_without_side_effects(tmp_path, declare, spy):
    alpha = declare("alpha", rules=(("weather", {"keywords": ("天气",), "carry_turns": 1}),))
    host = _host(tmp_path)

    miss = host.dispatch_mod_command("/match", "test 完全无关的一句话", is_admin=True)
    bare = host.dispatch_mod_command("/match", "test", is_admin=True)
    empty = host.dispatch_mod_command("/match", "", is_admin=True)

    for reply in (miss, bare, empty):
        assert isinstance(reply, str) and reply.strip()
    assert "scan_turn" not in _kinds(spy)
    _assert_idle((alpha,))


def test_non_admin_never_reaches_preview_or_mod_callbacks(tmp_path, declare, spy):
    alpha = declare("alpha", rules=(("weather", {"keywords": ("天气",), "carry_turns": 2}),))
    host = _host(tmp_path)

    reply = host.dispatch_mod_command("/match", _ARGUMENT, is_admin=False)

    assert reply is None or (
        isinstance(reply, str) and not any(token in reply for token in ("alpha", "weather", "天气"))
    )
    assert spy == []
    _assert_idle((alpha,))


def test_first_rule_publishes_match_and_last_rule_retracts_it(tmp_path, declare, spy, caplog):
    caplog.set_level(logging.DEBUG)
    alpha = declare("alpha")
    beta = declare("beta")
    host = _host(tmp_path)
    assert host.dispatch_mod_command("/match", _ARGUMENT, is_admin=True) is None
    assert not caplog.records
    assert spy == []

    first, second = alpha.handles[-1], beta.handles[-1]
    assert first.register("weather", keywords=("天气",), carry_turns=2) is True
    assert second.register("shelf", keywords=("书架",)) is True
    reply = host.dispatch_mod_command("/match", _ARGUMENT, is_admin=True)
    assert isinstance(reply, str) and "weather" in reply and "shelf" in reply

    spy.clear()
    assert first.unregister("weather") is True
    remaining = host.dispatch_mod_command("/match", _ARGUMENT, is_admin=True)
    assert isinstance(remaining, str) and "shelf" in remaining
    assert {(hit.owner, hit.rule_id) for hit in _hits(spy)} == {("beta", "shelf")}

    caplog.clear()
    spy.clear()
    assert second.unregister("shelf") is True
    assert host.dispatch_mod_command("/match", _ARGUMENT, is_admin=True) is None
    assert not caplog.records
    assert spy == []
    _assert_idle((alpha, beta))


def test_reload_disable_and_close_retract_match(tmp_path, declare, spy):
    alpha = declare("alpha")
    host = _host(tmp_path)
    stale = alpha.handles[-1]
    assert stale.register("weather", keywords=("天气",), carry_turns=1) is True
    assert isinstance(host.dispatch_mod_command("/match", _ARGUMENT, is_admin=True), str)

    host.set_capabilities(frozenset({"reload"}))
    assert stale.register("late", keywords=("迟到",)) is False
    assert host.dispatch_mod_command("/match", _ARGUMENT, is_admin=True) is None

    current = alpha.handles[-1]
    assert current is not stale
    assert current.register("weather", keywords=("天气",)) is True
    assert isinstance(host.dispatch_mod_command("/match", _ARGUMENT, is_admin=True), str)

    alpha.declaration.write_text("enabled: false\nmodule: mods.alpha\n", encoding="utf-8")
    host.set_capabilities(frozenset())
    assert not host.mods()
    assert host.dispatch_mod_command("/match", _ARGUMENT, is_admin=True) is None
    assert current.register("late", keywords=("迟到",)) is False

    alpha.declaration.write_text("enabled: true\nmodule: mods.alpha\n", encoding="utf-8")
    host.set_capabilities(frozenset({"again"}))
    revived = alpha.handles[-1]
    assert revived.register("weather", keywords=("天气",)) is True
    assert isinstance(host.dispatch_mod_command("/match", _ARGUMENT, is_admin=True), str)

    host.close()
    assert host.dispatch_mod_command("/match", _ARGUMENT, is_admin=True) is None
    assert revived.register("late", keywords=("迟到",)) is False
    assert "scan_turn" not in _kinds(spy)
    _assert_idle((alpha,))


def test_manual_host_registration_wins_and_duplicate_is_rejected(tmp_path, declare, spy):
    alpha = declare("alpha")
    host = _host(tmp_path)
    manual = Mock(return_value="手工透视")
    rejected = Mock(return_value="错误")
    assert host.register_host_command("/probe", rejected) is False
    assert host.register_host_command("/match", manual, usage="/match test <文本>") is True
    assert host.register_host_command("/match", rejected) is False

    handle = alpha.handles[-1]
    assert handle.register("weather", keywords=("天气",), carry_turns=2) is True
    assert host.dispatch_mod_command("/match", _ARGUMENT, is_admin=True) == "手工透视"
    manual.assert_called_once_with(_ARGUMENT)
    rejected.assert_not_called()
    assert spy == []

    assert host.dispatch_mod_command("/match", _ARGUMENT, is_admin=False) is None
    manual.assert_called_once_with(_ARGUMENT)
    _assert_idle((alpha,))


def test_preview_failure_is_isolated_without_echoing_payload(tmp_path, declare, monkeypatch):
    alpha = declare("alpha", rules=(("weather", {"keywords": ("天气",), "carry_turns": 2}),))
    beta = declare("beta", rules=(("shelf", {"keywords": ("书架",)}),))
    host = _host(tmp_path)
    secret = "sk-" + "q" * 32

    with monkeypatch.context() as patch:
        def failing(self, text):
            raise RuntimeError(secret)

        patch.setattr(RuleMatcher, "preview", failing)
        reply = host.dispatch_mod_command("/match", f"test {secret}", is_admin=True)
        assert reply is None or (isinstance(reply, str) and secret not in reply)
        _assert_idle((alpha, beta))

    recovered = host.dispatch_mod_command("/match", _ARGUMENT, is_admin=True)
    assert isinstance(recovered, str) and "weather" in recovered and "shelf" in recovered
    assert secret not in recovered
    _assert_idle((alpha, beta))


def test_preview_failure_logs_exactly_one_sanitized_record(tmp_path, declare, monkeypatch, caplog):
    """Failure isolation still leaves one diagnosable line: command plus exception type only."""
    caplog.set_level(logging.DEBUG)
    alpha = declare("alpha", rules=(("weather", {"keywords": ("天气",), "carry_turns": 2}),))
    host = _host(tmp_path)
    secret = 'sk-' + 'r' * 32

    def failing(self, text):
        raise RuntimeError(secret)

    monkeypatch.setattr(RuleMatcher, "preview", failing)
    caplog.clear()
    reply = host.dispatch_mod_command("/match", f"test {secret}", is_admin=True)

    assert reply == "规则测试失败，请稍后重试。"
    assert secret not in reply
    errors = [record for record in caplog.records if record.levelno >= logging.ERROR]
    assert len(errors) == 1
    assert errors[0].exc_info is None
    message = errors[0].getMessage()
    assert "RuntimeError" in message and secret not in message
    _assert_idle((alpha,))


@pytest.mark.parametrize("value", [1, 0, "yes", "", None])
def test_non_boolean_admin_never_reaches_preview(tmp_path, declare, spy, value):
    """Authorization is strict: only an exact True unlocks the host extension point."""
    alpha = declare("alpha", rules=(("weather", {"keywords": ("天气",), "carry_turns": 2}),))
    host = _host(tmp_path)

    assert host.dispatch_mod_command("/match", _ARGUMENT, is_admin=value) is None
    assert spy == []
    _assert_idle((alpha,))


@pytest.mark.parametrize("mode", ["disabled", "no-mods", "no-rules"])
def test_idle_match_path_is_invisible_and_silent(tmp_path, declare, mode, spy, caplog):
    caplog.set_level(logging.DEBUG)
    modules = []
    if mode == "no-rules":
        modules.append(declare("alpha"))
    elif mode == "no-mods":
        declare("alpha", enabled=False)
    host = _host(tmp_path, enabled=mode != "disabled")

    for admin in (True, False):
        assert host.dispatch_mod_command("/match", _ARGUMENT, is_admin=admin) is None
    assert spy == []
    assert not caplog.records
    _assert_idle(modules)


def _core(tmp_path, host, monkeypatch):
    config = SimpleNamespace(
        paths=SimpleNamespace(memory_dir=tmp_path / "profiles"),
        media=SimpleNamespace(enabled=False),
        mod_host=SimpleNamespace(enabled=True),
        qq=SimpleNamespace(
            admin_user_ids=(1,), allow_private=True, allow_group_ids=(42,), debounce_window=0
        ),
    )
    coordinator = Mock(spec=["is_busy", "submit", "barrier", "close"])
    coordinator.is_busy.return_value = False
    for adapter in (cli_chat, qq_gateway):
        monkeypatch.setattr(adapter, "TurnCoordinator", Mock(return_value=coordinator))
    monkeypatch.setattr(cli_chat, "_interactive", False)
    calls = []
    dispatch = host.dispatch_mod_command

    def recording(name, argument, *, is_admin):
        calls.append((name, argument, is_admin))
        return dispatch(name, argument, is_admin=is_admin)

    host.dispatch_mod_command = recording
    return SimpleNamespace(
        config=config, on_fallback=None, mod_host=host, turns=coordinator, calls=calls
    )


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
def test_adapters_dispatch_preview_with_preserved_argument(tmp_path, declare, monkeypatch, channel):
    alpha = declare("alpha", rules=(("weather", {"keywords": ("天气",), "carry_turns": 2}),))
    beta = declare("beta", rules=(("shelf", {"keywords": ("书架",)}),))
    host = _host(tmp_path)
    core = _core(tmp_path, host, monkeypatch)
    argument = "test  今天天气  书架"

    output = _run(core, channel, [f"/match {argument}"])
    rendered = "\n".join(output)

    assert core.calls == [("/match", argument, True)]
    for token in ("alpha", "beta", "weather", "shelf"):
        assert token in rendered
    core.turns.submit.assert_not_called()
    _assert_idle((alpha, beta))


def test_qq_non_admin_never_dispatches_or_chats(tmp_path, declare, monkeypatch):
    alpha = declare("alpha", rules=(("weather", {"keywords": ("天气",), "carry_turns": 2}),))
    host = _host(tmp_path)
    core = _core(tmp_path, host, monkeypatch)

    assert _run(core, "private", [f"/match {_ARGUMENT}"], user_id=2) == []
    assert core.calls == []
    core.turns.submit.assert_not_called()
    core.turns.barrier.assert_not_called()
    _assert_idle((alpha,))
