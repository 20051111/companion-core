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


def _symlink(link, target, *, directory=True):
    try:
        os.symlink(target, link, target_is_directory=directory)
    except OSError as exc:
        if os.name == "nt" and directory:
            result = subprocess.run(["cmd.exe", "/c", "mklink", "/J", str(link), str(target)], capture_output=True)
            if result.returncode == 0:
                return
        pytest.skip(f"symlinks unavailable: {exc}")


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
def test_S2_empty_environments(make_host, tmp_path, caplog, kind):
    if kind == "file":
        (tmp_path / "plain").touch()
    elif kind == "link":
        (tmp_path / "target").mkdir()
        (tmp_path / "target/x.yaml").write_text("not a mapping", encoding="utf-8")
        _symlink(tmp_path / "alias", tmp_path / "target")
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
    _symlink(tmp_path / "mods/y", evil)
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
    assert {name for name in public if re.match(r"(write|save|update|delete|set_|remove|put_|append)", name)} == {"write_mod_file"}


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
def test_S6_rejects_storage_links(loaded, tmp_path, caplog, part):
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
    _symlink(link, target, directory=part != "file")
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
