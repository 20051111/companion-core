"""Offline /reembed coverage using isolated workspaces and the real SQLite store."""

from unittest.mock import Mock

import numpy as np
import pytest

from app import cli_chat, commands, reembed
from app.command_names import BUILTIN_COMMAND_NAMES, RESERVED_COMMAND_NAMES
from tests.test_core import make_core  # noqa: F401


def test_reembed_is_reserved_for_the_host():
    assert "/reembed" in BUILTIN_COMMAND_NAMES
    assert "/reembed" in RESERVED_COMMAND_NAMES
    assert not commands.ModCommandRegistry().register("demo", "/reembed", str)


@pytest.mark.parametrize("build", [commands.build_default_registry, cli_chat.build_default_registry])
def test_reembed_service_is_optional(build):
    snapshot = Mock(return_value="snapshot")
    legacy = build(snapshot)
    assert legacy.names() == ("/snapshot",)
    assert legacy.get("/snapshot").handler("dry") == "snapshot"
    snapshot.assert_called_once_with("dry")

    service = Mock(return_value="preview")
    registry = build(snapshot, reembed_service=service)
    spec = registry.get("/reembed")
    assert spec is not None and spec.admin_only
    assert spec.handler("dry") == "preview"
    service.assert_called_once_with("dry")


def _run(core, *commands):
    lines = iter([*commands, "/exit"])
    output = []
    cli_chat.run_repl(core, lambda _: next(lines), output.append)
    return "\n".join(output)


def test_reembed_preview_and_rebuild_only_active_workspace(make_core, monkeypatch):
    active = make_core("active")
    other = make_core("other")
    embedder = active.retriever._embedder
    old, expected = embedder.embed(["旧向量", "当前事实"])
    for core in (active, other):
        core.store.insert("当前事实", old)
        core.store.set_state("embedding_model", "previous")

    rebuild = Mock(wraps=reembed.reembed)
    monkeypatch.setattr(cli_chat, "reembed", rebuild)
    embed = Mock(wraps=embedder.embed)
    monkeypatch.setattr(embedder, "embed", embed)

    preview = _run(active, "/reembed dry")
    assert "预览" in preview and "1 条记忆" in preview
    model = reembed.embedding_model(active.config, embedder)
    rebuild.assert_called_once_with(active.store, embedder, model, dry_run=True)
    embed.assert_not_called()
    np.testing.assert_array_equal(active.store.all_memories()[0].embedding, old)
    assert active.store.get_state("embedding_model") == "previous"

    result = _run(active, "/reembed")
    assert "完成" in result and "1 条记忆" in result
    rebuild.assert_called_with(active.store, embedder, model, dry_run=False)
    np.testing.assert_allclose(active.store.all_memories()[0].embedding, expected)
    assert active.store.get_state("embedding_model") == model
    assert active.store.get_state("embedding_dim") == str(expected.size)
    np.testing.assert_array_equal(other.store.all_memories()[0].embedding, old)
    assert other.store.get_state("embedding_model") == "previous"


def test_reembed_invalid_argument_and_model_failure_keep_repl_running(make_core, monkeypatch):
    core = make_core()
    embedder = core.retriever._embedder
    old = embedder.embed(["旧向量"])[0]
    core.store.insert("当前事实", old)
    embed = Mock(side_effect=RuntimeError("模型暂不可用"))
    monkeypatch.setattr(embedder, "embed", embed)

    output = _run(core, "/reembed invalid", "/reembed", "/search")
    assert "用法：/reembed" in output
    assert "失败" in output and "模型暂不可用" in output
    assert "用法：/search" in output
    embed.assert_called_once_with(["当前事实"])
    np.testing.assert_array_equal(core.store.all_memories()[0].embedding, old)


def test_reembed_without_mod_host_is_scoped_to_repl(make_core):
    core = make_core()
    core.mod_host = None
    assert "预览" in _run(core, "/reembed dry")
    assert "/reembed" not in cli_chat.build_default_registry(str)

    def fail_input(prompt):
        assert "/reembed" in cli_chat.build_default_registry(str)
        service = Mock(return_value="override")
        registry = cli_chat.build_default_registry(str, reembed_service=service)
        assert registry.get("/reembed").handler("dry") == "override"
        raise RuntimeError("input failed")

    with pytest.raises(RuntimeError, match="input failed"):
        cli_chat.run_repl(core, fail_input)
    assert "/reembed" not in cli_chat.build_default_registry(str)


def test_nested_repl_restores_outer_reembed_service(make_core, monkeypatch):
    outer = make_core("outer")
    inner = make_core("inner")
    rebuild = Mock(wraps=reembed.reembed)
    monkeypatch.setattr(cli_chat, "reembed", rebuild)

    def outer_input(prompt):
        assert "预览" in _run(inner, "/reembed dry")
        assert rebuild.call_args.args[0] is inner.store

        # A registry captured before entering the inner REPL would mask a leaked binding.
        spec = cli_chat.build_default_registry(str).get("/reembed")
        assert spec is not None
        assert "预览" in spec.handler("dry")
        assert rebuild.call_args.args[0] is outer.store
        return "/exit"

    cli_chat.run_repl(outer, outer_input)
    assert "/reembed" not in cli_chat.build_default_registry(str)
