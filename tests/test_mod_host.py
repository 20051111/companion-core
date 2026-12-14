"""B5.1 contract tests; all runtime files and fixture mods live in tmp_path."""

import builtins
import importlib
import inspect
import logging
import os
import re
import subprocess
import sys
from dataclasses import FrozenInstanceError
from pathlib import Path
from types import MappingProxyType, ModuleType

import pytest
import yaml

from app import mod_host, snapshot
from app.config import load_config
from app.llm import ChatClient


@pytest.fixture
def make_host(tmp_path, example_yaml_path, monkeypatch):
    # Synthetic namespace, independent of any plugins already loaded by the caller.
    for name in tuple(sys.modules):
        if name == "mods" or name.startswith("mods."):
            monkeypatch.delitem(sys.modules, name)
    config_dir = tmp_path / "config/mods"

    def build(enabled=True, view=None, declarations=None, extra_cfg=None):
        config_dir.mkdir(parents=True, exist_ok=True)
        (tmp_path / "mods").mkdir(exist_ok=True)
        for name, declaration in (declarations or {}).items():
            text = declaration if isinstance(declaration, str) else yaml.safe_dump(declaration)
            filename = name if name.lower().endswith(".yaml") else name + ".yaml"
            (config_dir / filename).write_text(text, encoding="utf-8")
        raw = yaml.safe_load(example_yaml_path.read_text(encoding="utf-8"))
        raw["mod_host"].update(enabled=enabled, **(extra_cfg or {}))
        (tmp_path / "config.yaml").write_text(yaml.safe_dump(raw), encoding="utf-8")
        cfg = load_config("config.yaml", repo_root=tmp_path)
        return mod_host.ModHost(tmp_path, cfg, view=view)

    yield build
    for name in tuple(sys.modules):
        if name == "mods" or name.startswith("mods."):
            del sys.modules[name]


def _source(tmp_path, filename="x/__init__.py", text=""):
    path = tmp_path / "mods" / filename
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _records(caplog, level):
    return [record for record in caplog.records if record.name == "app.mod_host" and record.levelno == level]


def _symlink(link, target, *, directory=True, monkeypatch):
    try:
        os.symlink(target, link, target_is_directory=directory)
        return
    except OSError:
        pass
    if os.name == "nt" and directory:
        try:
            result = subprocess.run(["cmd.exe", "/c", "mklink", "/J", str(link), str(target)], capture_output=True)
        except OSError:
            pass
        else:
            if result.returncode == 0:
                return
    if directory:
        from shutil import copytree

        # Keep fixtures visible if the host fails to reject the simulated link.
        copytree(target, link)
    else:
        link.write_bytes(b"fake-link")
    original = mod_host._linked
    monkeypatch.setattr(mod_host, "_linked", lambda path: Path(path) == link or original(path))


_ENABLED = {"enabled": True, "module": "mods.x"}


def test_S1_disabled_host_does_not_read_or_import(make_host, tmp_path, caplog, capsys, monkeypatch):
    # S10 ①: removing the global guard makes this test fail.
    _source(tmp_path, text="raise RuntimeError('must not import')")
    calls = []
    original, iterate = builtins.__import__, Path.iterdir

    def track(name, *args, **kwargs):
        if name == "app.core" or name.startswith("mods."):
            calls.append(name)
        return original(name, *args, **kwargs)

    def spy_import(name, *args, **kwargs):
        calls.append(name)
        raise AssertionError("must not import")

    def spy_directory(path):
        if path == tmp_path / "config/mods":
            calls.append(path)
        return iterate(path)

    monkeypatch.setattr(builtins, "__import__", track)
    monkeypatch.setattr(importlib, "import_module", spy_import)
    monkeypatch.setattr(Path, "iterdir", spy_directory)
    host = make_host(enabled=False, declarations={"x": _ENABLED})
    assert isinstance(host.mods(), MappingProxyType) and host.mods() == {}
    assert not calls and not caplog.records and capsys.readouterr() == ("", "")
    assert host.active_window() == host.last_recalled() == ()
    assert host.system_state("k") is None and host.view is None
    assert host.backend_registry.names() == ()


def test_S1_disabled_host_ignores_injected_view(make_host, caplog, monkeypatch):
    view = FakeView()

    def unexpected_call(*args):
        pytest.fail("disabled host must not call the injected view")

    for method in ("active_window", "last_recalled", "system_state"):
        monkeypatch.setattr(view, method, unexpected_call)

    host = make_host(enabled=False, view=view)
    assert host.view is view
    assert host.active_window() == ()
    assert host.last_recalled() == ()
    assert host.system_state("k") is None
    assert not caplog.records


@pytest.mark.parametrize("kind", ["missing", "empty", "example", "file", "link"])
def test_S2_empty_environments(make_host, tmp_path, caplog, kind, monkeypatch):
    if kind == "file":
        (tmp_path / "plain").touch()
    elif kind == "link":
        (tmp_path / "target").mkdir()
        (tmp_path / "target/x.yaml").write_text("not a mapping", encoding="utf-8")
        _symlink(tmp_path / "alias", tmp_path / "target", monkeypatch=monkeypatch)
    cfg_dir = {"missing": "missing", "file": "plain", "link": str(tmp_path / "alias")}.get(kind, "config/mods")
    declarations = {"x.Example.YAML": "invalid: ["} if kind == "example" else None
    assert make_host(declarations=declarations, extra_cfg={"config_dir": cfg_dir}).mods() == {}
    assert not caplog.records


def test_S3_valid_and_disabled(make_host, tmp_path, caplog):
    _source(tmp_path)
    _source(tmp_path, "off/__init__.py", "raise RuntimeError('must not import')")
    host = make_host(declarations={
        "x.YAML": {**_ENABLED, "snapshot_exclude": ["../as-declared"]},
        "off": {"module": "mods.off", "enabled": False},
        "default_off": {"module": "mods.default_off"},
    })
    assert host.mods() == {"x": mod_host.ModDeclaration("x", "mods.x", ("../as-declared",))}
    assert "mods.x" in sys.modules and "mods.off" not in sys.modules
    assert not caplog.records
    with pytest.raises(TypeError):
        host.mods()["other"] = host.mods()["x"]


@pytest.mark.parametrize("raw", [
    {**_ENABLED, "foo": 1}, {**_ENABLED, "enabled": "yes"}, {**_ENABLED, "snapshot_exclude": "a"},
    {**_ENABLED, "snapshot_exclude": [1]}, {**_ENABLED, "snapshot_exclude": [""]},
    "- a", {"enabled": True}, {**_ENABLED, "module": ""}, {**_ENABLED, "module": "mods..x"}, "enabled: [",
])
def test_S3_bad_declaration_warns_once(make_host, caplog, raw):
    assert make_host(declarations={"x": raw}).mods() == {}
    records = _records(caplog, logging.WARNING)
    assert len(records) == 1 and "for x rejected" in records[0].getMessage()


def test_S3_bad_declarations_do_not_block_good_one(make_host, tmp_path, caplog):
    _source(tmp_path)
    assert tuple(make_host(declarations={"a": "- a", "b": "enabled: [", "x": _ENABLED}).mods()) == ("x",)
    assert len(_records(caplog, logging.WARNING)) == 2


@pytest.mark.parametrize("module", ["C:/evil", "/etc", "mods/../y", "mods\\x", "mods.x.missing", "mods.y", "mods.x.class"])
def test_S4_invalid_module_is_not_imported(make_host, tmp_path, caplog, monkeypatch, module):
    _source(tmp_path, text="raise RuntimeError('must not import')")
    _source(tmp_path, "y/__init__.py", "raise RuntimeError('must not import')")
    monkeypatch.setattr(importlib, "import_module", lambda _: pytest.fail("must not import"))
    assert make_host(declarations={"x": {**_ENABLED, "module": module}}).mods() == {}
    assert len(_records(caplog, logging.WARNING)) == 1


def test_S4_linked_package_is_not_imported(make_host, tmp_path, caplog, monkeypatch):
    evil = tmp_path / "evil_pkg"
    evil.mkdir()
    (evil / "__init__.py").write_text("raise RuntimeError('must not import')", encoding="utf-8")
    (tmp_path / "mods").mkdir()
    _symlink(tmp_path / "mods/y", evil, monkeypatch=monkeypatch)
    monkeypatch.setattr(importlib, "import_module", lambda _: pytest.fail("must not import"))
    assert make_host(declarations={"y": {**_ENABLED, "module": "mods.y"}}).mods() == {}
    assert len(_records(caplog, logging.WARNING)) == 1


def test_S4_foreign_cached_package_is_rejected(make_host, tmp_path, caplog, monkeypatch):
    _source(tmp_path)
    monkeypatch.setitem(sys.modules, "mods", ModuleType("mods"))
    assert make_host(declarations={"x": _ENABLED}).mods() == {}
    assert len(_records(caplog, logging.WARNING)) == 1


@pytest.mark.parametrize("code", ["import does_not_exist_xyz", "raise ValueError('private')", "raise RuntimeError('private')"])
def test_S4_import_failure(make_host, tmp_path, caplog, code):
    _source(tmp_path, text=code)
    assert make_host(declarations={"x": _ENABLED}).mods() == {}
    assert len(_records(caplog, logging.WARNING)) == 1 and "private" not in caplog.text


def test_S4_imports_nested_source_from_repo_not_search_path(make_host, tmp_path, monkeypatch):
    _source(tmp_path, "x/sub/plugin.py", "LOCAL = True")
    foreign = tmp_path / "elsewhere"
    _source(foreign, "__init__.py", "raise RuntimeError('wrong package')")
    monkeypatch.syspath_prepend(str(foreign))
    assert "x" in make_host(declarations={"x": {**_ENABLED, "module": "mods.x.sub.plugin"}}).mods()
    assert sys.modules["mods.x.sub.plugin"].LOCAL
    assert not list((tmp_path / "mods").rglob("__pycache__"))


class FakeView:
    window = ("window",)
    recalled = ("memory",)
    state = MappingProxyType({"k": MappingProxyType({"answer": 42})})

    def active_window(self):
        return self.window

    def last_recalled(self):
        return self.recalled

    def system_state(self, key):
        return self.state.get(key)


def test_S5_view_and_public_surface(make_host):
    view = FakeView()
    host = make_host(view=view)
    assert host.view is view and host.active_window() is view.window and host.last_recalled() is view.recalled
    assert host.system_state("k") is view.state["k"]
    with pytest.raises(AttributeError):
        host.view = None
    with pytest.raises(FrozenInstanceError):
        mod_host.ModDeclaration("x", "mods.x").name = "y"
    public = {name for name, _ in inspect.getmembers(mod_host.ModHost, inspect.isfunction) if not name.startswith("_")}
    assert {name for name in public if re.match(r"(write|save|update|delete|set_|remove|put_|append)", name)} == {"write_mod_file", "set_capabilities"}


@pytest.fixture
def loaded(make_host, tmp_path):
    _source(tmp_path)
    host = make_host(declarations={"x": _ENABLED})
    assert "x" in host.mods()
    return host


def test_S6_storage_paths_read_and_atomic_replace(loaded, tmp_path, caplog):
    assert loaded.mod_config_path("x") == tmp_path / "config/mods/x.yaml"
    assert loaded.mod_data_dir("x") == tmp_path / "modsdata/x"
    assert loaded.read_mod_file("x", "missing.md") is None and not caplog.records
    assert loaded.write_mod_file("x", "sub\\notes.md", "你好")
    target = tmp_path / "modsdata/x/sub/notes.md"
    assert target.read_bytes() == "你好".encode()
    assert loaded.write_mod_file("x", "sub/notes.md", b"new")
    assert loaded.read_mod_file("x", "sub/notes.md") == b"new"
    assert list(target.parent.iterdir()) == [target]


def test_S6_read_distinguishes_directory_empty_file_and_missing_file(loaded, caplog):
    data_dir = loaded.mod_data_dir("x")
    data_dir.mkdir(parents=True)
    (data_dir / "sub").mkdir()
    assert loaded.read_mod_file("x", "sub") is None
    assert not caplog.records

    assert loaded.write_mod_file("x", "e.md", "") is True
    assert loaded.read_mod_file("x", "e.md") == b""
    assert loaded.read_mod_file("x", "nope.md") is None
    assert not caplog.records


def test_S6_write_failure_with_file_as_parent_is_recoverable(loaded, caplog):
    data_dir = loaded.mod_data_dir("x")
    data_dir.mkdir(parents=True)
    blocker = data_dir / "blocker.md"
    blocker.write_text("", encoding="utf-8")

    assert loaded.write_mod_file("x", "blocker.md/sub.md", "x") is False
    assert blocker.read_text(encoding="utf-8") == ""
    assert loaded.write_mod_file("x", "ok.md", "ok") is True
    assert len(_records(caplog, logging.ERROR)) == 1


@pytest.mark.parametrize("name, relative", [
    ("ghost", "x.md"), ("../memory", "x.md"), ("x", "../../memory/x.md"),
    ("x", "../other/x.md"), ("x", "C:/evil/x.md"), ("x", "/abs.md"), ("x", "a//x.md"),
    ("x", "a/./x.md"), ("x", "a\\..\\x.md"), ("x", "file.md:stream.txt"),
])
def test_S6_rejects_invalid_storage_paths(loaded, tmp_path, caplog, name, relative):
    assert not loaded.write_mod_file(name, relative, b"x")
    assert len(_records(caplog, logging.ERROR)) == 1
    assert not (tmp_path / "modsdata").exists() and not (tmp_path / "memory").exists()


@pytest.mark.parametrize("relative", ["x.py", "x.exe", "x.jpg", "no_extension"])
def test_S6_rejects_extensions(loaded, caplog, relative):
    assert not loaded.write_mod_file("x", relative, "data")
    assert len(_records(caplog, logging.ERROR)) == 1
    assert not loaded.mod_data_dir("x").exists()


@pytest.mark.parametrize("secret", ["sk-abc123", "AIzaSyA123", "Bearer abc", "ghp_abc", "github_pat_x", "base64,AAAA", "api_key=ABCDEFGHIJKLMNOPQRSTUVWXYZ0123"])
@pytest.mark.parametrize("in_path", [False, True])
def test_S6_rejects_secrets_without_logging_them(loaded, caplog, secret, in_path):
    # S10 ②: disabling the content/path credential check makes these cases fail.
    relative = secret + ".md" if in_path else "notes.md"
    assert not loaded.write_mod_file("x", relative, "plain" if in_path else secret)
    assert len(_records(caplog, logging.ERROR)) == 1 and secret not in caplog.text
    assert not loaded.mod_data_dir("x").exists()


@pytest.mark.parametrize("part", ["root", "mod", "parent", "file"])
def test_S6_rejects_storage_links(loaded, tmp_path, caplog, part, monkeypatch):
    memory = tmp_path / "memory"
    memory.mkdir()
    protected = memory / "protected.md"
    protected.write_bytes(b"original")
    data = loaded.mod_data_dir("x")
    link, target, relative = {
        "root": (data.parent, memory, "x.md"),
        "mod": (data, memory, "x.md"),
        "parent": (data / "link", memory, "link/x.md"),
        "file": (data / "x.md", protected, "x.md"),
    }[part]
    link.parent.mkdir(parents=True, exist_ok=True)
    _symlink(link, target, directory=part != "file", monkeypatch=monkeypatch)
    assert not loaded.write_mod_file("x", relative, "new")
    assert loaded.read_mod_file("x", relative) is None
    assert len(_records(caplog, logging.ERROR)) == len(_records(caplog, logging.WARNING)) == 1
    assert list(memory.iterdir()) == [protected] and protected.read_bytes() == b"original"


@pytest.mark.parametrize("data_dir", ["memory", "data", ".", "../outside"])
def test_S6_cannot_configure_protected_data_root(make_host, tmp_path, caplog, data_dir):
    _source(tmp_path)
    host = make_host(declarations={"x": _ENABLED}, extra_cfg={"data_dir": data_dir})
    assert not host.write_mod_file("x", "x.md", "no")
    assert len(_records(caplog, logging.ERROR)) == 1


def test_S6_size_and_binary_rules(loaded, caplog):
    exact = b"x" * mod_host._MAX_BYTES
    oversized = exact + b"x"
    assert loaded.write_mod_file("x", "exact.md", exact)
    assert loaded.read_mod_file("x", "exact.md") == exact
    assert not loaded.write_mod_file("x", "oversized.md", oversized)
    path = loaded.mod_data_dir("x") / "oversized.md"
    assert not path.exists()
    path.write_bytes(oversized)
    assert loaded.read_mod_file("x", "oversized.md") is None
    assert len(_records(caplog, logging.ERROR)) == len(_records(caplog, logging.WARNING)) == 1
    assert loaded.write_mod_file("x", "ids.txt", "a" * 64)
    assert loaded.write_mod_file("x", "db.sqlite", b"sk-abc\0\xff")


def test_S6_snapshot_constants_match():
    assert mod_host._MAX_BYTES == snapshot._MAX_BYTES
    assert mod_host._ALLOWED_SUFFIXES == snapshot._ALLOWED_SUFFIXES
    assert mod_host._SECRET.pattern == snapshot._SECRET.pattern
    assert mod_host._SECRET.flags == snapshot._SECRET.flags


class CallbackError(Exception):
    pass


@pytest.mark.parametrize("error", [ValueError, KeyError, CallbackError])
@pytest.mark.parametrize("default", [None, "fallback"])
def test_S7_call_isolates_exceptions(caplog, error, default):
    # S10 ③: swallowing instead of logging/defaulting makes this test fail.
    def boom():
        raise error("callback failed")

    assert mod_host.call("x", boom, default=default) == default
    records = _records(caplog, logging.ERROR)
    assert len(records) == 1 and records[0].exc_info is not None
    assert error.__name__ in records[0].getMessage() and "callback failed" in records[0].getMessage()


def test_S7_call_masks_secret_in_message_and_formatted_traceback(caplog):
    def boom():
        raise ValueError("sk-abc123")

    assert mod_host.call("x", boom) is None
    records = _records(caplog, logging.ERROR)
    assert len(records) == 1 and records[0].exc_info is not None
    assert "***" in records[0].getMessage() and "sk-abc123" not in caplog.text


@pytest.mark.parametrize("error", [KeyboardInterrupt, SystemExit, GeneratorExit])
def test_S7_call_does_not_swallow_base_exception(caplog, error):
    def boom():
        raise error

    with pytest.raises(error):
        mod_host.call("x", boom)
    assert not caplog.records and mod_host.call("x", str.upper, "ok") == "OK"
    assert not caplog.records


def test_S8_backend_registry(make_host, caplog):
    registry = make_host().backend_registry
    assert registry.register("a", str) and registry.get("a") is str
    assert registry.register("a.b", int) and registry.names() == ("a", "a.b")
    assert not registry.register("a", float)
    assert len(_records(caplog, logging.WARNING)) == 1
    assert registry.get("a") is str and registry.get("zz") is None
    for name, factory in [("", str), ("a-b", str), ("a..b", str), ("b", 42)]:
        caplog.clear()
        assert not registry.register(name, factory) and len(_records(caplog, logging.WARNING)) == 1
    assert registry.names() == ("a", "a.b")
    params = inspect.signature(ChatClient.chat).parameters
    assert list(params) == ["self", "system_instruction", "history", "user_text"]
    assert all(param.kind == param.KEYWORD_ONLY for param in list(params.values())[1:])


def test_mod_host_source_discipline(repo_root):
    source = (repo_root / "app/mod_host.py").read_text(encoding="utf-8").lower()
    for forbidden in ("print(", "threading", "subprocess", "multiprocessing", "basicconfig", "loguru", "structlog",
                      "bge-m3", "baai", "cl100k_base", "35k", "minimax-m4", "hydrogen", "gemini-", "glm-5"):
        assert forbidden not in source


@pytest.fixture
def hook_host(make_host, tmp_path):
    def build(x, y=None, **flags):
        _source(tmp_path, text=x)
        declarations = {"x": _ENABLED}
        if y is not None:
            _source(tmp_path, "y/__init__.py", text=y)
            declarations["y"] = {"enabled": True, "module": "mods.y"}
        return make_host(declarations=declarations, extra_cfg=flags)

    return build


@pytest.fixture
def turn_info():
    return mod_host.TurnInfo((1, 2), "hello", 42)


def test_b52_S1_disabled_hooks_do_not_look_up_callbacks(make_host, turn_info, monkeypatch, caplog):
    class UnexpectedLookup:
        def __getattr__(self, name):
            pytest.fail(f"disabled host looked up {name}")

    host = make_host(enabled=False, extra_cfg={"gate_enabled": True, "inject_enabled": True})
    monkeypatch.setitem(host._modules, "x", UnexpectedLookup())
    assert host.call_hook("on_turn_start", turn_info) == ()
    assert host.collect_dynamic_blocks(turn_info) == ()
    assert host.gate_decision(turn_info) is True
    assert host.collect_outbound() == ()
    assert host.scheduled_jobs() == ()
    assert host.capabilities() == frozenset()
    assert host.has("x") is False
    assert not caplog.records


def test_b52_S2_dispatch_skips_missing_and_noncallable_hooks(hook_host, turn_info, monkeypatch, caplog):
    host = hook_host(
        "calls = []\ndef on_turn_start(turn):\n    calls.append(turn)\n    return 0\n",
        "on_turn_end = 'not callable'\n",
    )
    x, y = sys.modules["mods.x"], sys.modules["mods.y"]
    assert host.call_hook("on_turn_start", turn_info, default="fallback") == (0,)
    assert not hasattr(y, "on_turn_start")
    assert x.calls == [turn_info]
    assert host.call_hook("on_turn_end", turn_info, default="fallback") == ()
    monkeypatch.setattr(y, "on_turn_start", lambda turn: None, raising=False)
    assert host.call_hook("on_turn_start", turn_info, default="fallback") == (0,)
    assert not caplog.records


@pytest.mark.parametrize("default", [None, "fallback"])
def test_b52_S2_callback_failure_does_not_prevent_next_mod(hook_host, turn_info, caplog, default):
    host = hook_host(
        "def on_turn_start(turn):\n    raise ValueError('fixture error')\n",
        "calls = []\ndef on_turn_start(turn):\n    calls.append(turn)\n    return 'next'\n",
    )
    assert host.call_hook("on_turn_start", turn_info, default=default) == (
        ("next",) if default is None else (default, "next")
    )
    assert sys.modules["mods.y"].calls == [turn_info]
    records = _records(caplog, logging.ERROR)
    assert len(records) == 1 and records[0].exc_info is not None
    assert "mods.x.on_turn_start" in records[0].getMessage()


def test_b52_S3_dynamic_injection_disabled(hook_host, turn_info, caplog):
    host = hook_host("def dynamic_blocks(turn):\n    raise AssertionError('unexpected call')\n")
    assert host.collect_dynamic_blocks(turn_info) == ()
    assert not caplog.records


def test_b52_S3_dynamic_blocks_keep_plain_text_and_enforce_global_limits(hook_host, turn_info, caplog):
    long_block = "长" * (mod_host.MAX_DYNAMIC_BLOCK_CHARS + 1)
    host = hook_host(
        f"def dynamic_blocks(turn): return ('  <raw>&  ', '  \\t', {long_block!r})\n",
        "def dynamic_blocks(turn): return ('three', 'four', 'excess')\n",
        inject_enabled=True,
    )
    blocks = host.collect_dynamic_blocks(turn_info)
    assert blocks == ("  <raw>&  ", long_block[:mod_host.MAX_DYNAMIC_BLOCK_CHARS], "three", "four")
    assert len(blocks) == mod_host.MAX_DYNAMIC_BLOCKS
    assert not caplog.records


@pytest.mark.parametrize("expression", ["['list']", "('valid element', 42)"])
def test_b52_S3_invalid_dynamic_result_discarded_as_a_unit(hook_host, turn_info, caplog, expression):
    host = hook_host(
        f"def dynamic_blocks(turn): return {expression}\n",
        "def dynamic_blocks(turn): return ('other mod',)\n",
        inject_enabled=True,
    )
    assert host.collect_dynamic_blocks(turn_info) == ("other mod",)
    assert [record.getMessage() for record in _records(caplog, logging.WARNING)] == [
        "mod_host: dynamic_blocks must return a tuple of strings",
    ]


def test_b52_S4_lifecycle_hooks_and_mod_source_discipline(hook_host, turn_info, repo_root, tmp_path):
    host = hook_host(
        "def on_turn_start(turn): return turn.msg_ids\n"
        "def on_turn_end(turn): return turn.text\n"
        "def on_session_end(): return 'session ended'\n"
        "def on_process_start(): return 'process started'\n"
        "def on_process_stop(): return 'process stopped'\n",
        "",
    )
    assert host.call_hook("on_turn_start", turn_info) == (turn_info.msg_ids,)
    assert host.call_hook("on_turn_end", turn_info) == (turn_info.text,)
    assert host.call_hook("on_session_end") == ("session ended",)
    assert host.call_hook("on_process_start") == ("process started",)
    assert host.call_hook("unknown_lifecycle_hook") == ()
    for root in (repo_root, tmp_path):
        for path in (root / "mods").rglob("*.py"):
            source = path.read_text(encoding="utf-8").lower()
            assert all(name not in source for name in ("threading", "subprocess", "multiprocessing")), path


def test_b52_S5_collects_valid_outbound_in_mod_order(hook_host, caplog):
    import_message = "from app.mod_host import OutboundMessage\n"
    host = hook_host(
        import_message + "def poll_outbound(): return (OutboundMessage('first'), OutboundMessage('second'))\n",
        import_message + "def poll_outbound(): return (OutboundMessage('third'),)\n",
    )
    assert host.collect_outbound() == tuple(mod_host.OutboundMessage(text) for text in ("first", "second", "third"))
    assert not caplog.records


@pytest.mark.parametrize(("expression", "warning"), [
    ("(OutboundMessage('first'), OutboundMessage('second', ('image.png',)))", "outbound media is reserved"),
    ("[OutboundMessage('first')]", "poll_outbound must return a tuple of OutboundMessage"),
    ("(OutboundMessage('first'), 'bad item')", "poll_outbound must return a tuple of OutboundMessage"),
])
def test_b52_S5_rejects_entire_invalid_outbound_result(hook_host, caplog, expression, warning):
    host = hook_host(
        f"from app.mod_host import OutboundMessage\ndef poll_outbound(): return {expression}\n",
    )
    assert host.collect_outbound() == ()
    assert [record.getMessage() for record in _records(caplog, logging.WARNING)] == [f"mod_host: {warning}"]


@pytest.mark.parametrize("expression", [
    "(0, fn)", "(-1, fn)", "(True, fn)", "('2', fn)", "(float('nan'), fn)",
    "(float('inf'), fn)", "(10**400, fn)", "(2, None)", "[2, fn]", "(2, fn, fn)",
])
def test_b52_S6_invalid_job_does_not_discard_valid_jobs(hook_host, caplog, expression):
    host = hook_host(f"def fn(): pass\ndef scheduled_jobs(): return ((1.5, fn), {expression}, (2, fn))\n")
    fn = sys.modules["mods.x"].fn
    jobs = host.scheduled_jobs()
    assert jobs == ((1.5, fn), (2.0, fn))
    assert all(type(interval) is float for interval, _ in jobs)
    assert [record.getMessage() for record in _records(caplog, logging.WARNING)] == [
        "mod_host: invalid scheduled job rejected",
    ]


def test_b52_S6_rejects_non_tuple_job_result(hook_host, caplog):
    host = hook_host("def fn(): pass\ndef scheduled_jobs(): return [(1.5, fn)]\n")
    assert host.scheduled_jobs() == ()
    assert [record.getMessage() for record in _records(caplog, logging.WARNING)] == [
        "mod_host: invalid scheduled job rejected",
    ]


@pytest.mark.parametrize(("expression", "allowed"), [
    ("GateSignal('sleeping', wake_at=99)", False),
    ("GateSignal('awake')", True),
    ("None", True),
    ("'sleeping'", True),
])
def test_b52_S7_only_a_sleeping_signal_blocks(hook_host, turn_info, caplog, expression, allowed):
    host = hook_host(
        f"from app.mod_host import GateSignal\ndef gate_signal(turn): return {expression}\n",
        "from app.mod_host import GateSignal\ndef gate_signal(turn): return GateSignal('awake')\n",
        gate_enabled=True,
    )
    assert host.gate_decision(turn_info) is allowed
    assert not caplog.records


def test_b52_S7_gate_failure_is_fail_open(hook_host, turn_info, caplog):
    host = hook_host("def gate_signal(turn):\n    raise ValueError('fixture error')\n", gate_enabled=True)
    assert host.gate_decision(turn_info) is True
    records = _records(caplog, logging.ERROR)
    assert len(records) == 1 and records[0].exc_info is not None


def test_b52_S7_gate_disabled_does_not_call_mod(hook_host, turn_info, caplog):
    host = hook_host("def gate_signal(turn):\n    raise AssertionError('unexpected call')\n", gate_enabled=False)
    assert host.gate_decision(turn_info) is True
    assert not caplog.records


def test_b52_S9_capabilities_are_only_reserved(hook_host, repo_root, caplog):
    host = hook_host("def capabilities(): return frozenset({'x'})\ndef has(name): return name == 'x'\n")
    assert host.capabilities() == frozenset()
    host.set_capabilities(frozenset({"media.in.image"}))
    assert host.has("x") is False
    assert host.has("media.in.image") is True
    assert host.capabilities() == frozenset({"media.in.image"})
    public = {name for name, _ in inspect.getmembers(mod_host.ModHost, inspect.isfunction) if not name.startswith("_")}
    assert {name for name in public if re.match(r"(write|save|update|delete|set_|remove|put_|append)", name)} == {"write_mod_file", "set_capabilities"}
    assert not caplog.records


def test_b52_store_generic_state_round_trip_and_cursor_independence(tmp_path):
    from app.store import Store, StoreError

    path = tmp_path / "state.db"
    key = mod_host.PENDING_INBOX_KEY
    with Store(path, categories=("fact",)) as store:
        assert store.get_state(key) is None
        assert store.get_active_cursor() == 0
        store.set_active_cursor(7)
        store.set_state(key, "first")
        assert store.get_state(key) == "first"
        store.set_state(key, "")
        assert store.get_state(key) == ""
        assert store.get_active_cursor() == 7
        store.set_active_cursor(8)
        assert store.get_state(key) == ""
        for invalid_key in ("", 42):
            with pytest.raises(StoreError, match="^state key must be a non-empty string$"):
                store.get_state(invalid_key)
            with pytest.raises(StoreError, match="^state key must be a non-empty string$"):
                store.set_state(invalid_key, "first")
        with pytest.raises(StoreError, match="^state value must be a string$"):
            store.set_state(key, 42)
    with Store(path, categories=("fact",)) as store:
        assert store.get_state(key) == ""
        assert store.get_active_cursor() == 8


def _enabled_guard_names(tree):
    import ast

    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == "ModHost":
            for method in node.body:
                if not isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                if any(
                    isinstance(item, ast.Attribute)
                    and item.attr == "enabled"
                    and isinstance(item.value, ast.Attribute)
                    and item.value.attr == "mod_host"
                    for item in ast.walk(method)
                ):
                    names.add(method.name)
    return names


def test_b52_S1_every_hook_entry_guards_on_enabled(repo_root):
    import ast

    tree = ast.parse((repo_root / "app/mod_host.py").read_text(encoding="utf-8"))
    expected = {
        "call_hook", "collect_dynamic_blocks", "gate_decision", "collect_outbound", "scheduled_jobs",
        "active_window", "last_recalled", "system_state",
    }
    assert expected <= _enabled_guard_names(tree)
    mod_host_class = next(node for node in ast.walk(tree) if isinstance(node, ast.ClassDef) and node.name == "ModHost")
    method_names = {node.name for node in mod_host_class.body if isinstance(node, ast.FunctionDef)}
    assert {"call_hook", "collect_dynamic_blocks", "gate_decision", "collect_outbound", "scheduled_jobs"} <= method_names


def test_b52_S1_removing_any_enabled_guard_is_detected():
    import ast

    guarded = ast.parse("""
class ModHost:
    def gate_decision(self):
        if not self._config.mod_host.enabled:
            return True
""")
    unguarded = ast.parse("""
class ModHost:
    def gate_decision(self):
        if not self._config.mod_host.gate_enabled:
            return True
""")
    assert "gate_decision" in _enabled_guard_names(guarded)
    assert "gate_decision" not in _enabled_guard_names(unguarded)


def _assert_sources(tree, function_name):
    import ast

    function = next(
        node for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == function_name
    )
    return [ast.unparse(node) for node in ast.walk(function) if isinstance(node, ast.Assert)], function


def test_b53_S9_link_cases_still_assert_rejection_and_logs(repo_root):
    """B5.3 mutation gate ④: relaxing the link cases (no "rejected + ERROR/WARNING" checks) must fail."""
    import ast

    tree = ast.parse((repo_root / "tests" / "test_mod_host.py").read_text(encoding="utf-8"))
    for name in ("test_S2_empty_environments", "test_S4_linked_package_is_not_imported", "test_S6_rejects_storage_links"):
        asserts, function = _assert_sources(tree, name)
        joined = "\n".join(asserts)
        if name == "test_S6_rejects_storage_links":
            assert "assert not loaded.write_mod_file('x', relative, 'new')" in joined
            assert "assert loaded.read_mod_file('x', relative) is None" in joined
            assert "_records(caplog, logging.ERROR)" in joined and "_records(caplog, logging.WARNING)" in joined
            assert "protected.read_bytes() == b'original'" in joined
        elif name == "test_S4_linked_package_is_not_imported":
            assert ".mods() == {}" in joined and "_records(caplog, logging.WARNING)) == 1" in joined
        else:
            assert ".mods() == {}" in joined and "not caplog.records" in joined
        # Every link case must still build its link through the helper, never through skip/xfail.
        source = ast.unparse(function)
        assert "_symlink(" in source
        assert "skip" not in source and "xfail" not in source
    # Module level: no skip/xfail call or marker anywhere (AST-level, so this guard's own
    # string literals cannot trip it). Mutation gate 4b: reintroducing a skip must fail here.
    banned = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            banned.add(node.attr)
        elif isinstance(node, ast.Name):
            banned.add(node.id)
    assert not banned & {"skip", "skipif", "xfail", "importorskip"}, banned & {"skip", "skipif", "xfail", "importorskip"}


def test_c0_missing_required_capability_rejects_mod_and_warns_once(make_host, tmp_path, turn_info, caplog):
    _source(tmp_path, text="def on_turn_start(turn): return 'called'\n")
    caplog.set_level(logging.INFO, logger=mod_host.__name__)
    host = make_host(declarations={"x": {**_ENABLED, "requires": ["media.in.image"]}})
    assert "x" not in host.mods()
    assert host.call_hook("on_turn_start", turn_info) == ()
    records = _records(caplog, logging.WARNING)
    assert len(records) == len(caplog.records) == 1
    assert "for x rejected" in records[0].getMessage()
    assert "missing capabilities: media.in.image" in records[0].getMessage()


def test_c0_satisfied_requirement_allows_hook_without_logging(make_host, tmp_path, turn_info, caplog):
    _source(tmp_path, text="def on_turn_start(turn): return 'called'\n")
    caplog.set_level(logging.INFO, logger=mod_host.__name__)
    host = make_host(declarations={"x": {**_ENABLED, "requires": ["media.in.image"]}})
    caplog.clear()
    host.set_capabilities(frozenset({"media.in.image"}))
    assert host.mods()["x"].requires == ("media.in.image",)
    assert host.call_hook("on_turn_start", turn_info) == ("called",)
    assert not caplog.records


def test_c0_missing_optional_capabilities_do_not_block_or_log(make_host, tmp_path, caplog):
    _source(tmp_path)
    caplog.set_level(logging.INFO, logger=mod_host.__name__)
    host = make_host(declarations={"x": {**_ENABLED, "optional": ["media.describe", "custom.optional"]}})
    assert host.mods()["x"].optional == ("media.describe", "custom.optional")
    assert host.has("media.describe") is False
    assert not caplog.records


@pytest.mark.parametrize("fields", [{}, {"requires": []}])
def test_c0_empty_or_omitted_requires_loads_without_logging(make_host, tmp_path, caplog, fields):
    _source(tmp_path)
    caplog.set_level(logging.INFO, logger=mod_host.__name__)
    host = make_host(declarations={"x": {**_ENABLED, **fields}})
    assert host.mods()["x"].requires == host.mods()["x"].optional == ()
    assert not caplog.records


@pytest.mark.parametrize("key", ["requires", "optional"])
@pytest.mark.parametrize("value", ["media.in.image", [""], [" "], [1]])
def test_c0_capability_declarations_must_be_lists_of_nonempty_strings(make_host, tmp_path, caplog, key, value):
    _source(tmp_path)
    host = make_host(declarations={"x": {**_ENABLED, key: value}})
    assert host.mods() == {}
    records = _records(caplog, logging.WARNING)
    assert len(records) == 1 and "for x rejected" in records[0].getMessage()
    assert "missing capabilities" not in records[0].getMessage()


def test_c0_unknown_declaration_key_is_still_rejected(make_host, tmp_path, caplog):
    _source(tmp_path)
    host = make_host(declarations={"x": {**_ENABLED, "requires": ["media.in.image"], "foo": 1}})
    assert host.mods() == {}
    records = _records(caplog, logging.WARNING)
    assert len(records) == 1 and "for x rejected" in records[0].getMessage()
    assert "missing capabilities" not in records[0].getMessage()


def test_c0_host_does_not_consult_mod_capability_functions(hook_host, caplog):
    host = hook_host("def capabilities(): return frozenset({'x'})\ndef has(name): return name == 'x'\n")
    assert "x" in host.mods()
    assert host.capabilities() == frozenset() and host.has("x") is False
    host.set_capabilities(frozenset({"media.in.image"}))
    assert "x" in host.mods()
    assert host.capabilities() == frozenset({"media.in.image"})
    assert host.has("media.in.image") is True and host.has("x") is False
    assert not caplog.records


def test_c0_set_capabilities_reloads_and_imports_previously_rejected_mod(make_host, tmp_path):
    _source(tmp_path)
    host = make_host(declarations={"x": {**_ENABLED, "requires": ["media.in.image"]}})
    assert "x" not in host.mods() and "mods.x" not in sys.modules
    host.set_capabilities(frozenset({"media.in.image"}))
    assert "x" in host.mods() and "mods.x" in sys.modules
    host.set_capabilities(frozenset())
    assert "x" not in host.mods()


def test_c0_requires_checks_before_import(make_host, tmp_path, monkeypatch):
    _source(tmp_path)
    monkeypatch.setattr(mod_host, "_import_mod", lambda *_: pytest.fail("must not import a rejected mod"))
    host = make_host(declarations={"x": {**_ENABLED, "requires": ["media.in.image"]}})
    assert "x" not in host.mods() and "mods.x" not in sys.modules


def test_c0_set_capabilities_does_not_reload_disabled_host(make_host, tmp_path, caplog, monkeypatch):
    _source(tmp_path)
    host = make_host(enabled=False, declarations={"x": _ENABLED})
    original_iterdir = Path.iterdir

    def spy_iterdir(path):
        assert path != tmp_path / "config/mods", "disabled host looked up declarations"
        return original_iterdir(path)

    monkeypatch.setattr(Path, "iterdir", spy_iterdir)
    monkeypatch.setattr(mod_host, "_import_mod", lambda *_: pytest.fail("disabled host must not import mods"))
    caplog.set_level(logging.INFO, logger=mod_host.__name__)
    caplog.clear()
    host.set_capabilities(frozenset({"media.in.image"}))
    assert host.mods() == {} and "mods.x" not in sys.modules
    assert not caplog.records


def test_c0_has_is_false_before_capability_injection(loaded):
    assert loaded.capabilities() == frozenset()
    assert loaded.has("media.in.image") is False and loaded.has("x") is False


@pytest.mark.parametrize("container", [set, list, tuple])
def test_c0_set_capabilities_normalizes_iterable_without_filtering(make_host, tmp_path, container):
    _source(tmp_path)
    host = make_host(declarations={"x": {**_ENABLED, "requires": ["custom.input"]}})
    host.set_capabilities(container(("media.in.image", "custom.input")))
    assert isinstance(host.capabilities(), frozenset)
    assert host.capabilities() == frozenset({"media.in.image", "custom.input"})
    assert host.has("custom.input") is True and "x" in host.mods()


def test_c0_repeated_injection_does_not_reexecute_module(make_host, tmp_path, caplog):
    _source(tmp_path, text="IMPORT_TOKEN = object()\n")
    caplog.set_level(logging.INFO, logger=mod_host.__name__)
    host = make_host(declarations={"x": _ENABLED})
    module = sys.modules["mods.x"]
    token = module.IMPORT_TOKEN
    caps = frozenset({"media.in.image"})
    for _ in range(2):
        host.set_capabilities(caps)
        assert "x" in host.mods() and host.capabilities() == caps
        assert sys.modules["mods.x"] is module and module.IMPORT_TOKEN is token
    assert not caplog.records


@pytest.fixture
def make_bg_host(make_host, tmp_path, monkeypatch):
    original_load = load_config
    monkeypatch.setattr(mod_host, "_last_bg_warning", {})

    def build(*, backend_kind="agy_cli", **kwargs):
        def load_with_background(path, *, repo_root):
            file = repo_root / path
            raw = yaml.safe_load(file.read_text(encoding="utf-8"))
            raw["purify_backend"].update(kind=backend_kind, command="agy", workdir=str(tmp_path / "agy"))
            raw["models"].update(fast_worker_a="fake-model", fast_worker_a_effort="medium")
            file.write_text(yaml.safe_dump(raw), encoding="utf-8")
            return original_load(path, repo_root=repo_root)

        monkeypatch.setattr(sys.modules[__name__], "load_config", load_with_background)
        return make_host(**kwargs)

    return build


def test_hb_background_client_disabled_is_silent_and_does_not_construct(make_host, caplog, monkeypatch):
    class DisabledConfig:
        def __getattr__(self, name):
            pytest.fail(f"disabled host read config: {name}")

    host = make_host(enabled=False)
    config = DisabledConfig()
    config.mod_host = host._config.mod_host
    monkeypatch.setattr(host, "_config", config)
    monkeypatch.setattr(mod_host, "AgyCliClient", lambda **_: pytest.fail("unexpected construction"))
    assert host.background_client("x", json_schema={"type": "object"}, result_key="k") is None
    assert not caplog.records


def test_hb_background_client_builds_fresh_configured_agy_client(make_bg_host, tmp_path):
    host = make_bg_host()
    schema = {"type": "object", "properties": {"ideas": {"type": "array"}}}
    first = host.background_client("x", json_schema=schema, result_key="k", tail="...")
    second = host.background_client("x", json_schema=schema, result_key="k", tail="...")
    assert isinstance(first, mod_host.AgyCliClient) and isinstance(second, mod_host.AgyCliClient)
    assert first is not second
    assert first._json_schema is second._json_schema is schema
    assert first._result_key == "k" and first._tail == "..."
    assert first._command == ("agy",) and first._workdir == tmp_path / "agy"
    assert first.model == "fake-model" and first._effort == "medium"
    assert not first._workdir.exists()


def test_hb_background_client_injects_only_declared_mod_hooks(make_bg_host, tmp_path, monkeypatch):
    hosts_called_for = []
    original = mod_host.ModHost.background_client

    def track_client(host, name, **kwargs):
        hosts_called_for.append(name)
        return original(host, name, **kwargs)

    monkeypatch.setattr(mod_host.ModHost, "background_client", track_client)
    _source(
        tmp_path, "a/__init__.py",
        "BACKGROUND_JSON_SCHEMA = {'type': 'object'}\n"
        "BACKGROUND_RESULT_KEY = 'notes'\nBACKGROUND_TAIL = 'tail'\n"
        "received = []\ndef bind_background_client(client): received.append(client)\n",
    )
    _source(tmp_path, "b/__init__.py", "VALUE = 1\n")
    _source(tmp_path, "c/__init__.py", "received = []\ndef bind_background_client(client): received.append(client)\n")
    host = make_bg_host(declarations={name: {"enabled": True, "module": f"mods.{name}"} for name in "abc"})
    assert set(host.mods()) == {"a", "b", "c"} and hosts_called_for == ["a"]
    (client,) = sys.modules["mods.a"].received
    assert client is not None and client._result_key == "notes" and client._tail == "tail"
    assert not hasattr(sys.modules["mods.b"], "bind_background_client")
    assert sys.modules["mods.c"].received == []


def test_hb_background_client_bind_failure_isolated(make_bg_host, tmp_path, caplog):
    _source(
        tmp_path, "d/__init__.py",
        "BACKGROUND_JSON_SCHEMA = {'type': 'object'}\n"
        "def bind_background_client(client): raise RuntimeError('sk-fixture')\n",
    )
    _source(tmp_path, "e/__init__.py", "VALUE = 'loaded'\n")
    host = make_bg_host(declarations={name: {"enabled": True, "module": f"mods.{name}"} for name in "de"})
    errors = _records(caplog, logging.ERROR)
    assert set(host.mods()) == {"d", "e"} and len(errors) == len(caplog.records) == 1
    assert errors[0].exc_info is not None and "mods.d.bind_background_client" in errors[0].getMessage()
    assert "sk-fixture" not in caplog.text and sys.modules["mods.e"].VALUE == "loaded"


def test_hb_background_client_warns_once_per_reason_in_600_seconds(make_bg_host, caplog, monkeypatch):
    from types import SimpleNamespace

    now = 0
    monkeypatch.setattr(mod_host, "time", SimpleNamespace(time=lambda: now))
    monkeypatch.setattr(mod_host, "AgyCliClient", lambda **_: pytest.fail("unexpected construction"))
    host = make_bg_host(backend_kind="openai")
    assert host.background_client("x", json_schema={}, result_key="k") is None
    now = 599
    assert host.background_client("y", json_schema={}, result_key="k") is None
    assert len(_records(caplog, logging.WARNING)) == 1
    now = 600
    assert host.background_client("y", json_schema={}, result_key="k") is None
    assert [record.getMessage() for record in _records(caplog, logging.WARNING)] == [
        "mod_host: background client unavailable for x (backend)",
        "mod_host: background client unavailable for y (backend)",
    ]


def test_hb_background_client_injects_none_when_unavailable(make_bg_host, tmp_path, caplog):
    _source(
        tmp_path, "f/__init__.py",
        "BACKGROUND_JSON_SCHEMA = {'type': 'object'}\nreceived = []\n"
        "def bind_background_client(client): received.append(client)\n",
    )
    host = make_bg_host(backend_kind="openai", declarations={"f": {"enabled": True, "module": "mods.f"}})
    assert "f" in host.mods() and sys.modules["mods.f"].received == [None]
    assert len(_records(caplog, logging.WARNING)) == 1


@pytest.mark.parametrize("metadata", ["", "BACKGROUND_RESULT_KEY = ' '\nBACKGROUND_TAIL = 42\n"])
def test_hb_background_client_uses_defaults_for_missing_or_invalid_metadata(make_bg_host, tmp_path, metadata):
    _source(
        tmp_path, text=metadata + "BACKGROUND_JSON_SCHEMA = {}\nreceived = []\n"
        "def bind_background_client(client): received.append(client)\n",
    )
    assert "x" in make_bg_host(declarations={"x": _ENABLED}).mods()
    (client,) = sys.modules["mods.x"].received
    assert client._result_key == "ideas" and client._tail == ""


def test_hb_background_client_handles_constructor_error_without_logging_details(make_bg_host, caplog, monkeypatch):
    from app.config import ConfigError

    def broken_client(**kwargs):
        raise ConfigError("private failure details")

    monkeypatch.setattr(mod_host, "AgyCliClient", broken_client)
    host = make_bg_host()
    assert host.background_client("x", json_schema={}, result_key="k") is None
    warnings = _records(caplog, logging.WARNING)
    assert len(warnings) == 1
    assert warnings[0].getMessage() == "mod_host: background client unavailable for x (construct)"
    assert warnings[0].exc_info is None


# --- B11: mod 间协作口（只读状态暴露 + 轻量事件总线） ---


def _channel_host(make_host, tmp_path, sources):
    """Build a host with several mods; sources maps declaration name to module text."""
    for name, text in sources.items():
        _source(tmp_path, f"{name}/__init__.py", text)
    return make_host(declarations={name: {"enabled": True, "module": f"mods.{name}"} for name in sources})


_RECORDER = "events = []\ndef on_event(name, payload): events.append((name, payload))\n"


def test_b11_publish_delivers_to_peers_and_excludes_publisher(make_host, tmp_path, caplog):
    host = _channel_host(make_host, tmp_path, {"a": _RECORDER, "b": _RECORDER, "c": _RECORDER})
    host.publish("b", "mood_changed", {"level": 3})
    assert sys.modules["mods.b"].events == []
    assert sys.modules["mods.a"].events == [("mood_changed", {"level": 3})]
    assert sys.modules["mods.c"].events == [("mood_changed", {"level": 3})]
    assert not caplog.records


def test_b11_subscriber_failure_is_isolated_with_one_error(make_host, tmp_path, caplog):
    host = _channel_host(make_host, tmp_path, {
        "a": "",
        "b": "def on_event(name, payload): raise ValueError('fixture error')\n",
        "c": _RECORDER,
    })
    host.publish("a", "tick", {"n": 1})
    assert sys.modules["mods.c"].events == [("tick", {"n": 1})]
    records = _records(caplog, logging.ERROR)
    assert len(records) == len(caplog.records) == 1
    assert records[0].exc_info is not None and "mods.b.on_event" in records[0].getMessage()


def test_b11_peer_state_returns_isolated_cache_copy(hook_host, caplog):
    host = hook_host("def exposed_state(): return {'mood': {'level': 1}, 'tags': ['a']}\n")
    host.call_hook("on_process_start")
    first = host.peer_state("x")
    assert first == {"mood": {"level": 1}, "tags": ["a"]}
    first["mood"]["level"] = 99
    first["tags"].append("b")
    first["extra"] = True
    assert host.peer_state("x") == {"mood": {"level": 1}, "tags": ["a"]}
    assert host.peer_state("x") is not first
    assert not caplog.records


def test_b11_peer_state_is_empty_for_unloaded_or_undeclared_mods(hook_host, caplog):
    host = hook_host("VALUE = 1\n", "def exposed_state(): return {'a': 1}\n")
    host.call_hook("on_turn_end")
    assert host.peer_state("x") == {}
    assert host.peer_state("ghost") == {}
    assert host.peer_state(None) == {}
    assert host.peer_state("y") == {"a": 1}
    assert not caplog.records


@pytest.mark.parametrize("expression", ["['a']", "'text'", "42", "None", "('a',)"])
def test_b11_invalid_exposed_state_warns_once_and_yields_empty(hook_host, caplog, expression):
    host = hook_host(f"def exposed_state(): return {expression}\n")
    host.call_hook("on_process_start")
    assert host.peer_state("x") == {}
    warnings = _records(caplog, logging.WARNING)
    assert len(warnings) == len(caplog.records) == 1
    assert "exposed_state" in warnings[0].getMessage()


def test_b11_disabled_host_has_no_peer_channel(make_host, tmp_path, turn_info, monkeypatch, caplog):
    class UnexpectedLookup:
        def __getattr__(self, name):
            pytest.fail(f"disabled host looked up {name}")

    _source(tmp_path, text="raise RuntimeError('must not import')\n")
    host = make_host(enabled=False, declarations={"x": _ENABLED})
    monkeypatch.setitem(host._modules, "x", UnexpectedLookup())
    assert host.mods() == {} and "mods.x" not in sys.modules
    assert host.peer_state("x") == {} and host.peer_state("ghost") == {}
    host.publish("x", "tick", {"n": 1})
    host.call_hook("on_turn_end", turn_info)
    host.call_hook("on_process_start")
    assert not caplog.records


def test_b11_bind_peer_none_is_tolerated(hook_host, caplog):
    host = hook_host("received = []\ndef bind_peer(peer): received.append(peer)\n")
    module = sys.modules["mods.x"]
    assert len(module.received) == 1 and isinstance(module.received[0], mod_host.Peer)
    assert module.bind_peer(None) is None
    assert module.received[-1] is None
    host.call_hook("on_process_start")
    assert not caplog.records


@pytest.mark.parametrize("name", ["", " ", "1abc", "not an identifier", "class", "a.b", "a-b", None, 42])
def test_b11_invalid_event_name_is_dropped_with_one_warning(hook_host, caplog, name):
    host = hook_host("", _RECORDER)
    host.publish("x", name, {})
    assert sys.modules["mods.y"].events == []
    warnings = _records(caplog, logging.WARNING)
    assert len(warnings) == len(caplog.records) == 1
    assert "invalid name" in warnings[0].getMessage()


@pytest.mark.parametrize("payload", [None, "text", ["a"], 42, ("a",)])
def test_b11_invalid_payload_is_dropped_with_one_warning(hook_host, caplog, payload):
    host = hook_host("", _RECORDER)
    host.publish("x", "tick", payload)
    assert sys.modules["mods.y"].events == []
    warnings = _records(caplog, logging.WARNING)
    assert len(warnings) == len(caplog.records) == 1
    assert "invalid payload" in warnings[0].getMessage()


def test_b11_host_source_has_no_static_mods_import(repo_root):
    import ast

    tree = ast.parse((repo_root / "app/mod_host.py").read_text(encoding="utf-8"))
    static = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            static.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            static.add(node.module or "")
            static.update(alias.name for alias in node.names)
    assert not any(name == "mods" or name.startswith("mods.") for name in static), static
    assert not any(isinstance(node, ast.Name) and node.id == "mods" for node in ast.walk(tree))
    calls = {ast.unparse(node.func) for node in ast.walk(tree) if isinstance(node, ast.Call)}
    assert "importlib.import_module" in calls
    assert "importlib.util.spec_from_file_location" in calls


def test_b11_state_cache_refresh_points(hook_host, turn_info, caplog):
    host = hook_host(
        "current = {'v': 1}\ndef exposed_state(): return {'v': current['v']}\n",
        "events = []\nreceived = []\n"
        "def bind_peer(peer): received.append(peer)\n"
        "def on_event(name, payload): events.append((name, payload, received[0].peer_state('x')))\n",
    )
    x, y = sys.modules["mods.x"], sys.modules["mods.y"]
    assert host.peer_state("x") == {}
    host.call_hook("on_turn_end", turn_info)
    assert host.peer_state("x") == {"v": 1}
    x.current["v"] = 2
    assert host.peer_state("x") == {"v": 1}
    host.call_hook("on_turn_start", turn_info)
    assert host.peer_state("x") == {"v": 1}
    host.call_hook("on_process_start")
    assert host.peer_state("x") == {"v": 2}
    x.current["v"] = 3
    host.publish("x", "tick", {"n": 1})
    assert host.peer_state("x") == {"v": 3}
    assert y.events == [("tick", {"n": 1}, {"v": 3})]
    assert not caplog.records


def test_b11_exposed_state_failure_keeps_previous_snapshot(hook_host, caplog):
    host = hook_host(
        "fail = False\n"
        "def exposed_state():\n"
        "    if fail:\n"
        "        raise ValueError('fixture error')\n"
        "    return {'v': 1}\n"
    )
    host.call_hook("on_process_start")
    assert host.peer_state("x") == {"v": 1}
    caplog.clear()
    sys.modules["mods.x"].fail = True
    host.call_hook("on_process_start")
    assert host.peer_state("x") == {"v": 1}
    records = _records(caplog, logging.ERROR)
    assert len(records) == len(caplog.records) == 1
    assert records[0].exc_info is not None and "mods.x.exposed_state" in records[0].getMessage()


def test_b11_set_capabilities_invalidates_state_cache(hook_host, caplog):
    host = hook_host("def exposed_state(): return {'v': 1}\n")
    host.call_hook("on_process_start")
    assert host.peer_state("x") == {"v": 1}
    host.set_capabilities(frozenset({"media.in.image"}))
    assert "x" in host.mods() and host.peer_state("x") == {}
    host.call_hook("on_process_start")
    assert host.peer_state("x") == {"v": 1}
    assert not caplog.records


def test_b11_peer_handle_exposes_only_publish_and_peer_state(hook_host, caplog):
    host = hook_host(
        "events = []\nreceived = []\n"
        "def bind_peer(peer): received.append(peer)\n"
        "def on_event(name, payload): events.append(name)\n",
        "events = []\ndef on_event(name, payload): events.append((name, payload))\n"
        "def exposed_state(): return {'ok': True}\n",
    )
    x, y = sys.modules["mods.x"], sys.modules["mods.y"]
    (peer,) = x.received
    assert isinstance(peer, mod_host.Peer)
    assert sorted(name for name in dir(peer) if not name.startswith("_")) == ["peer_state", "publish"]
    host.call_hook("on_process_start")
    assert peer.peer_state("y") == {"ok": True} and peer.peer_state("x") == {}
    peer.publish("ping", {"n": 1})
    assert x.events == [] and y.events == [("ping", {"n": 1})]
    assert not caplog.records


def test_b11_reentrant_same_event_is_dropped_with_one_warning(make_host, tmp_path, caplog):
    host = _channel_host(make_host, tmp_path, {
        "a": "",
        "b": "received = []\ndef bind_peer(peer): received.append(peer)\n"
             "def on_event(name, payload): received[0].publish(name, {'nested': True})\n",
        "c": "events = []\ndef on_event(name, payload): events.append(name)\n",
    })
    host.publish("a", "tick", {})
    assert sys.modules["mods.c"].events == ["tick"]
    warnings = _records(caplog, logging.WARNING)
    assert len(warnings) == len(caplog.records) == 1
    assert "already being delivered" in warnings[0].getMessage()


# --- 宿主只读数据口（bind_view） ---


_BIND_VIEW = "received = []\ndef bind_view(view): received.append(view)\n"


class RecordingView:
    """Mutable view fixture: window/recalled hold mutable elements so copies can be verified."""

    def __init__(self):
        self.calls = []
        self.window = ({"id": 1, "tags": ["a"]}, "plain")
        self.recalled = ([1, 2],)
        self.state = {"k": {"answer": 42}}

    def active_window(self):
        self.calls.append("active_window")
        return self.window

    def last_recalled(self):
        self.calls.append("last_recalled")
        return self.recalled

    def system_state(self, key):
        self.calls.append(("system_state", key))
        return self.state.get(key)


def test_view_handle_forwards_all_three_reads(make_host, tmp_path, caplog):
    view = RecordingView()
    _source(tmp_path, text=_BIND_VIEW)
    host = make_host(view=view, declarations={"x": _ENABLED})
    (handle,) = sys.modules["mods.x"].received
    assert isinstance(handle, mod_host.ReadOnlyViewHandle)
    assert handle.active_window() == host.active_window() == view.window
    assert handle.last_recalled() == host.last_recalled() == view.recalled
    assert handle.system_state("k") == host.system_state("k") == {"answer": 42}
    assert view.calls[:2] == ["active_window", "active_window"]
    assert view.calls.count("last_recalled") == 2
    assert view.calls.count(("system_state", "k")) == 2
    assert not caplog.records


def test_view_handle_exposes_only_three_read_methods(make_host, tmp_path, caplog):
    _source(tmp_path, text=_BIND_VIEW)
    make_host(view=RecordingView(), declarations={"x": _ENABLED})
    (handle,) = sys.modules["mods.x"].received
    assert type(handle) is mod_host.ReadOnlyViewHandle
    assert not isinstance(handle, (mod_host.ModHost, mod_host.Peer))
    assert handle.__slots__ == ("_host",)
    assert sorted(name for name in dir(handle) if not name.startswith("_")) == [
        "active_window", "last_recalled", "system_state",
    ]
    for forbidden in ("mods", "call_hook", "write_mod_file", "read_mod_file", "mod_data_dir",
                      "mod_config_path", "publish", "peer_state", "background_client",
                      "set_capabilities", "capabilities", "has", "call", "view", "backend_registry"):
        assert not hasattr(handle, forbidden)
    with pytest.raises(AttributeError):
        handle.write_mod_file("x", "notes.md", b"x")
    assert not caplog.records


def test_view_handle_returns_immutable_copies(make_host, tmp_path, caplog):
    view = RecordingView()
    _source(tmp_path, text=_BIND_VIEW)
    host = make_host(view=view, declarations={"x": _ENABLED})
    (handle,) = sys.modules["mods.x"].received

    window = handle.active_window()
    assert isinstance(window, tuple) and window is not view.window
    with pytest.raises(TypeError):
        window[0] = "replaced"
    window[0]["id"] = 99
    window[0]["tags"].append("mutated")
    assert host.active_window() == ({"id": 1, "tags": ["a"]}, "plain")
    assert view.window == ({"id": 1, "tags": ["a"]}, "plain")

    recalled = handle.last_recalled()
    assert isinstance(recalled, tuple) and recalled is not view.recalled
    with pytest.raises(TypeError):
        recalled[0] = "replaced"
    recalled[0].append(3)
    assert host.last_recalled() == ([1, 2],) and view.recalled == ([1, 2],)
    assert not caplog.records


def test_view_handle_isolates_view_failures(make_host, tmp_path, caplog):
    class BoomView:
        def active_window(self):
            raise ValueError("fixture error")

        def last_recalled(self):
            raise ValueError("fixture error")

        def system_state(self, key):
            raise ValueError("fixture error")

    _source(tmp_path, text=_BIND_VIEW)
    make_host(view=BoomView(), declarations={"x": _ENABLED})
    (handle,) = sys.modules["mods.x"].received
    for read, expected in (
        (handle.active_window, ()),
        (handle.last_recalled, ()),
        (lambda: handle.system_state("k"), None),
    ):
        caplog.clear()
        assert read() == expected
        records = _records(caplog, logging.ERROR)
        assert len(records) == len(caplog.records) == 1
        assert records[0].exc_info is not None


@pytest.mark.parametrize("key", [None, 42, ("k",), b"k", ["k"], 1.5])
def test_view_handle_rejects_non_string_state_keys(make_host, tmp_path, caplog, monkeypatch, key):
    view = RecordingView()
    monkeypatch.setattr(view, "system_state", lambda value: pytest.fail("non-str key reached the view"))
    _source(tmp_path, text=_BIND_VIEW)
    make_host(view=view, declarations={"x": _ENABLED})
    (handle,) = sys.modules["mods.x"].received
    assert handle.system_state(key) is None
    assert view.calls == []
    assert not caplog.records


def test_view_handle_not_injected_when_host_disabled(make_host, tmp_path, caplog, monkeypatch):
    view = RecordingView()
    for method in ("active_window", "last_recalled", "system_state"):
        monkeypatch.setattr(view, method, lambda *args: pytest.fail("disabled host must not call the view"))
    _source(tmp_path, text=_BIND_VIEW)
    host = make_host(enabled=False, view=view, declarations={"x": _ENABLED})
    assert host.mods() == {} and "mods.x" not in sys.modules
    assert host.view is view
    assert host.active_window() == host.last_recalled() == ()
    assert host.system_state("k") is None
    assert not caplog.records


def test_view_handle_none_is_tolerated(make_host, tmp_path, caplog):
    _source(tmp_path, text=_BIND_VIEW)
    host = make_host(view=None, declarations={"x": _ENABLED})
    module = sys.modules["mods.x"]
    assert "x" in host.mods() and module.received == [None]
    assert module.bind_view(None) is None
    assert host.active_window() == host.last_recalled() == ()
    assert host.system_state("k") is None
    assert not caplog.records


def test_view_bind_failure_is_isolated_and_missing_declaration_is_ignored(make_host, tmp_path, caplog):
    _source(tmp_path, "a/__init__.py", "def bind_view(view): raise ValueError('fixture error')\n")
    _source(tmp_path, "b/__init__.py", "VALUE = 'loaded'\n")
    _source(tmp_path, "c/__init__.py", _BIND_VIEW)
    host = make_host(
        view=RecordingView(),
        declarations={name: {"enabled": True, "module": f"mods.{name}"} for name in "abc"},
    )
    errors = _records(caplog, logging.ERROR)
    assert set(host.mods()) == {"a", "b", "c"}
    assert len(errors) == len(caplog.records) == 1
    assert errors[0].exc_info is not None and "mods.a.bind_view" in errors[0].getMessage()
    assert not hasattr(sys.modules["mods.b"], "bind_view") and sys.modules["mods.b"].VALUE == "loaded"
    assert callable(sys.modules["mods.a"].bind_view)
    assert len(sys.modules["mods.c"].received) == 1


def test_view_handle_source_discipline(repo_root):
    import ast

    tree = ast.parse((repo_root / "app/mod_host.py").read_text(encoding="utf-8"))
    static = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            static.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            static.add(node.module or "")
            static.update(alias.name for alias in node.names)
    assert not any(name == "mods" or name.startswith("mods.") for name in static), static

    handle = next(
        node for node in ast.walk(tree)
        if isinstance(node, ast.ClassDef) and node.name == "ReadOnlyViewHandle"
    )
    assert handle.bases == []
    methods = {
        node.name for node in handle.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    public = {name for name in methods if not name.startswith("_")}
    assert public == {"active_window", "last_recalled", "system_state"}
    assert not any(
        re.match(r"(write|save|update|delete|set_|remove|put_|append|publish)", name) for name in public
    )
    for name in public:
        body = next(
            node for node in handle.body
            if isinstance(node, ast.FunctionDef) and node.name == name
        )
        assert "mod_host.view" in ast.unparse(body)
    rendered = ast.unparse(handle)
    for forbidden in ("write_mod_file", "read_mod_file", "publish", "peer_state", "call_hook",
                      "mod_data_dir", "mod_config_path", "set_capabilities", "background_client"):
        assert forbidden not in rendered


def test_c1_unchanged_capabilities_do_not_reload(make_host, tmp_path, caplog):
    # C1 待办（PLAN §11.14）：能力集未变化时 set_capabilities 必须短路，不再重跑 _load()。
    _source(tmp_path)
    caplog.set_level(logging.INFO, logger=mod_host.__name__)
    host = make_host(declarations={"x": {**_ENABLED, "requires": ["media.in.image"]}})
    assert "x" not in host.mods()
    assert len(_records(caplog, logging.WARNING)) == 1  # 构造期那一条
    caplog.clear()
    host.set_capabilities(frozenset())  # 与初始空集相同 → 不得重载、不得再告警
    assert host.mods() == {} and host.capabilities() == frozenset()
    assert not caplog.records
    host.set_capabilities(frozenset({"media.in.image"}))  # 变化 → 必须重载
    assert "x" in host.mods() and host.has("media.in.image") is True
    caplog.clear()
    host.set_capabilities(frozenset({"media.in.image"}))  # 再次相同 → 仍不得重载
    assert "x" in host.mods()
    assert not caplog.records
