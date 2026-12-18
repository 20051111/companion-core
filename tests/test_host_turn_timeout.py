"""Offline host-turn deadlines: no synthetic input, late commit or ordinary-turn timeout."""

import logging
from contextlib import closing
from dataclasses import replace
from threading import Event, current_thread
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml

from app.config import ConfigError, load_config
from app.host_turn import HOST_TURN_FAILED, HOST_TURN_OK
from app.llm import GeminiClient, OpenAICompatClient
from app.session import TurnCoordinator
from tests.test_core import make_core  # noqa: F401


def _configure(core, seconds):
    core.config = replace(core.config, mod_host=replace(
        core.config.mod_host, enabled=True, host_turn_timeout_seconds=seconds,
    ))


def _rows(core):
    return [(row.role, row.text) for row in core.raw_log.read_all()]


def test_host_timeout_template_legacy_and_explicit_config(tmp_path, example_yaml_path):
    raw = yaml.safe_load(example_yaml_path.read_text(encoding="utf-8"))
    assert raw["mod_host"].pop("host_turn_timeout_seconds") == 0.0
    source = tmp_path / "config.yaml"

    def load():
        source.write_text(yaml.safe_dump(raw), encoding="utf-8")
        return load_config(source, repo_root=tmp_path).mod_host.host_turn_timeout_seconds

    assert load() == 0.0
    for seconds in (0, 0.25, 15):
        raw["mod_host"]["host_turn_timeout_seconds"] = seconds
        assert load() == seconds
    for invalid in (-1, True, "15", float("inf"), float("nan")):
        raw["mod_host"]["host_turn_timeout_seconds"] = invalid
        with pytest.raises(ConfigError, match=r"mod_host\.host_turn_timeout_seconds"):
            load()


@pytest.mark.parametrize("timeout", [0.0, 5.0])
def test_host_timeout_preserves_guard_retry_and_single_commit(make_core, timeout):
    core = make_core(thinking_effort="low", replies=(
        "<bubble>让我看看历史</bubble>", "<bubble>该出门了</bubble>",
    ))
    _configure(core, timeout)
    sent = []
    with closing(TurnCoordinator(core, on_reply=sent.append)) as coordinator:
        outcome = coordinator.request_host_turn("proactive", "出门提醒").result(5)
    assert outcome.status == HOST_TURN_OK
    assert sent == ["该出门了"]
    assert _rows(core) == [("assistant", "该出门了")]
    first, retry = core.client.call_log
    assert first == retry
    assert "出门提醒" not in first[0] and "出门提醒" in first[2]


def test_timeout_releases_coordinator_and_discards_late_reply(make_core, caplog):
    core = make_core(thinking_effort="low")
    _configure(core, 0.25)
    marker = "-".join(("private", "host", "sentinel"))
    entered, release, replied = Event(), Event(), Event()
    sent, errors, workers = [], [], []

    def chat(*, system_instruction, history, user_text):
        if marker in user_text:
            workers.append(current_thread())
            entered.set()
            assert release.wait(10)
            return "<bubble>迟到回复</bubble>"
        return "<bubble>正常回复</bubble>"

    def receive(text):
        sent.append(text)
        replied.set()

    core.client.chat = chat
    caplog.set_level(logging.WARNING, logger="app.session")
    with closing(TurnCoordinator(core, base_window=0, on_reply=receive, on_error=errors.append)) as coordinator:
        try:
            receipt = coordinator.request_host_turn("proactive", marker, scene=marker)
            assert entered.wait(3)
            coordinator.submit("普通输入")
            outcome = receipt.result(3)
            assert outcome.status == HOST_TURN_FAILED and not outcome.detail
            assert replied.wait(3), "普通回合不应等待迟到的模型返回"
            assert sent == ["正常回复"]
            assert any("timeout" in record.getMessage() for record in caplog.records)
            assert marker not in caplog.text
            coordinator.barrier()
            core._consecutive_main_failures = 2
        finally:
            release.set()
        workers[0].join(3)
        assert not workers[0].is_alive()
        assert core._consecutive_main_failures == 2
    assert not errors
    assert sent == ["正常回复"]
    assert _rows(core) == [("user", "普通输入"), ("assistant", "正常回复")]


@pytest.mark.parametrize("client_class", [GeminiClient, OpenAICompatClient])
def test_transport_timeout_is_request_local(make_core, client_class):
    core = make_core()
    _configure(core, 10.0)
    create = Mock(return_value=SimpleNamespace(
        text="回复", choices=[SimpleNamespace(message=SimpleNamespace(content="回复"))],
    ))
    sdk = SimpleNamespace(
        models=SimpleNamespace(generate_content=create),
        chat=SimpleNamespace(completions=SimpleNamespace(create=create)),
    )
    sdk.with_options = Mock(return_value=sdk)
    core.client = client_class(
        api_key="-".join(("offline", "fixture")), model="fake", client_factory=lambda **_: sdk,
    )
    with closing(TurnCoordinator(core, on_reply=lambda text: None)) as coordinator:
        assert coordinator.request_host_turn("proactive", "提醒").result(12).status == HOST_TURN_OK
        coordinator.submit("普通输入")
        coordinator.barrier()
    host, ordinary = (call.kwargs for call in create.call_args_list)
    if client_class is GeminiClient:
        assert 0 < host["config"].http_options.timeout <= 10_000
        assert ordinary["config"].http_options is None
    else:
        assert 0 < host["timeout"] <= 10
        assert "timeout" not in ordinary
        sdk.with_options.assert_called_once_with(max_retries=0)
    assert _rows(core) == [("assistant", "回复"), ("user", "普通输入"), ("assistant", "回复")]
