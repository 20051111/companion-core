"""CC-03: deterministic interleaved reload generations for host-managed mod commands.

Every interleaving is reproduced with explicit gates (no sleeps, no private generation API):
a fake module pauses inside its ``bind_commands`` hook, a newer reload builds while it waits,
and the paused generation is then released in a chosen order. The published command table must
always belong to the same generation as the published modules and declarations.
"""

import threading
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock

import pytest

from app import mod_host
from app.config import AsyncWorkerCfg, ModHostCfg

# Every wait is bounded: a gate that is never reached fails the test instead of hanging the suite.
_WAIT = 10.0


class _Gate:
    """A one-shot pause point with a bounded wait that the test always releases."""

    def __init__(self) -> None:
        self.entered = threading.Event()
        self._released = threading.Event()

    def pause(self) -> None:
        self.entered.set()
        if not self._released.wait(_WAIT):
            raise AssertionError("generation gate was never released")

    def wait_entered(self) -> None:
        assert self.entered.wait(_WAIT), "load never reached its sync point"

    def open(self) -> None:
        self._released.set()


class _Generation:
    """One fake mod generation: its module object, its handlers and its register callbacks."""

    def __init__(self, label: str, commands: tuple[str, ...], *, gate: _Gate | None = None,
                 pause_before_register: bool = False) -> None:
        self.label = label
        self.gate = gate
        self.pause_before_register = pause_before_register
        self.registrations: list = []   # register callbacks handed to bind_commands
        self.results: list = []         # (command, bool) returned by every register() call
        self.handlers = {name: Mock(return_value=f"{label}:{name}") for name in commands}
        self.module = ModuleType(f"mods.demo_{label}")
        self.module.generation_id = lambda label=label: label
        self.module.bind_commands = self._bind

    def _bind(self, register) -> None:
        self.registrations.append(register)
        if self.gate is not None and self.pause_before_register:
            self.gate.pause()
        for name, handler in self.handlers.items():
            self.results.append((name, register(name, handler)))
        if self.gate is not None and not self.pause_before_register:
            self.gate.pause()


def _spawn(target, errors: list) -> threading.Thread:
    def run() -> None:
        try:
            target()
        except BaseException as exc:  # re-raised on the main thread by _join()
            errors.append(exc)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread


def _join(thread: threading.Thread, errors: list) -> None:
    thread.join(_WAIT)
    assert not thread.is_alive(), "generation thread did not finish"
    if errors:
        raise errors[0]


def _host(root, *, enabled: bool = True):
    config = SimpleNamespace(
        mod_host=ModHostCfg(enabled=enabled), async_worker=AsyncWorkerCfg(enabled=False)
    )
    return mod_host.ModHost(root, config)


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    """A tmp_path mod tree whose imports resolve to the fake generation that declared them."""
    modules = {}

    def fake_import(root, declaration):
        return modules[declaration.snapshot_exclude[0]]

    monkeypatch.setattr(mod_host, "_import_mod", fake_import)

    def publish(generation: _Generation, *, name: str = "demo", enabled: bool = True):
        modules[f"{generation.label}.txt"] = generation.module
        directory = tmp_path / ModHostCfg(enabled=True).config_dir
        directory.mkdir(parents=True, exist_ok=True)
        (directory / f"{name}.yaml").write_text(
            f"enabled: {str(enabled).lower()}\n"
            f"module: mods.{name}\n"
            f"snapshot_exclude: ['{generation.label}.txt']\n",
            encoding="utf-8",
        )
        return generation

    return SimpleNamespace(root=tmp_path, publish=publish)


def _assert_only_newest_published(host, newest: _Generation, superseded: tuple[_Generation, ...]) -> None:
    """Modules, declaration, command names and the dispatched handler all belong to ``newest``."""
    assert host.mods()["demo"].snapshot_exclude == (f"{newest.label}.txt",)
    assert host.call_hook("generation_id") == (newest.label,)
    published = set(host.mod_command_names())
    assert published == set(newest.handlers)
    for generation in superseded:
        # A command only the superseded generation offered must never stay reachable.
        assert not published & (set(generation.handlers) - set(newest.handlers))
    for generation in superseded:
        for handler in generation.handlers.values():
            handler.assert_not_called()
        for register in generation.registrations:
            assert register("/late", Mock(return_value="late")) is False
    for register in newest.registrations:
        assert register("/late", Mock(return_value="late")) is False
    assert host.dispatch_mod_command("/late", "", is_admin=True) is None


def test_interleaved_reload_keeps_commands_on_the_newest_generation(sandbox):
    """A pauses after binding, B builds, A finishes first and B finishes last: B must own everything."""
    initial = sandbox.publish(_Generation("gen0", ("/probe",)))
    host = _host(sandbox.root)
    assert host.dispatch_mod_command("/probe", "", is_admin=True) == "gen0:/probe"
    initial.handlers["/probe"].reset_mock()  # the baseline call is not a superseded-generation leak

    gate_a, gate_b = _Gate(), _Gate()
    gen_a = sandbox.publish(_Generation("gen_a", ("/probe", "/onlya"), gate=gate_a))
    gen_b = _Generation("gen_b", ("/probe", "/onlyb"), gate=gate_b)
    errors: list = []
    threads: list = []
    try:
        threads.append(_spawn(lambda: host.set_capabilities(frozenset({"cap-a"})), errors))
        gate_a.wait_entered()
        # A already read its own declaration; B's declaration only becomes visible now.
        sandbox.publish(gen_b)
        threads.append(_spawn(lambda: host.set_capabilities(frozenset({"cap-b"})), errors))
        gate_b.wait_entered()
        gate_a.open()
        _join(threads[0], errors)
        gate_b.open()
        _join(threads[1], errors)
    finally:
        gate_a.open()
        gate_b.open()
        for thread in threads:
            thread.join(_WAIT)

    assert gen_a.results == [("/probe", True), ("/onlya", True)]
    assert gen_b.results == [("/probe", True), ("/onlyb", True)]
    _assert_only_newest_published(host, gen_b, (initial, gen_a))
    assert host.dispatch_mod_command("/onlya", "", is_admin=True) is None
    assert host.dispatch_mod_command("/onlyb", "", is_admin=False) is None
    gen_b.handlers["/onlyb"].assert_not_called()
    assert host.dispatch_mod_command("/probe", "now", is_admin=True) == "gen_b:/probe"
    gen_b.handlers["/probe"].assert_called_once_with("now")
    gen_b.handlers["/onlyb"].assert_not_called()


def test_interleaved_reload_newest_wins_even_when_it_completes_first(sandbox):
    """B builds and finishes first, the superseded A finishes last: A must not republish anything."""
    initial = sandbox.publish(_Generation("gen0", ("/probe",)))
    host = _host(sandbox.root)

    gate_a, gate_b = _Gate(), _Gate()
    gen_a = sandbox.publish(_Generation("gen_a", ("/probe", "/onlya"), gate=gate_a))
    gen_b = _Generation("gen_b", ("/probe", "/onlyb"), gate=gate_b)
    errors: list = []
    threads: list = []
    try:
        threads.append(_spawn(lambda: host.set_capabilities(frozenset({"cap-a"})), errors))
        gate_a.wait_entered()
        sandbox.publish(gen_b)
        threads.append(_spawn(lambda: host.set_capabilities(frozenset({"cap-b"})), errors))
        gate_b.wait_entered()
        gate_b.open()
        _join(threads[1], errors)
        gate_a.open()
        _join(threads[0], errors)
    finally:
        gate_a.open()
        gate_b.open()
        for thread in threads:
            thread.join(_WAIT)

    assert gen_a.results == [("/probe", True), ("/onlya", True)]
    assert gen_b.results == [("/probe", True), ("/onlyb", True)]
    _assert_only_newest_published(host, gen_b, (initial, gen_a))
    assert host.dispatch_mod_command("/onlya", "", is_admin=True) is None
    assert host.dispatch_mod_command("/probe", "status", is_admin=True) == "gen_b:/probe"
    gen_b.handlers["/probe"].assert_called_once_with("status")


def test_superseded_generation_cannot_register_after_the_newer_one_published(sandbox):
    """A holds a load identity but has not registered yet; B publishes and A's register() is refused."""
    initial = sandbox.publish(_Generation("gen0", ("/probe",)))
    host = _host(sandbox.root)

    gate_a = _Gate()
    gen_a = sandbox.publish(
        _Generation("gen_a", ("/probe", "/onlya"), gate=gate_a, pause_before_register=True)
    )
    gen_b = _Generation("gen_b", ("/probe", "/onlyb"))
    errors: list = []
    threads: list = []
    try:
        threads.append(_spawn(lambda: host.set_capabilities(frozenset({"cap-a"})), errors))
        gate_a.wait_entered()
        sandbox.publish(gen_b)
        threads.append(_spawn(lambda: host.set_capabilities(frozenset({"cap-b"})), errors))
        _join(threads[1], errors)
        gate_a.open()
        _join(threads[0], errors)
    finally:
        gate_a.open()
        for thread in threads:
            thread.join(_WAIT)

    assert gen_b.results == [("/probe", True), ("/onlyb", True)]
    assert gen_a.results == [("/probe", False), ("/onlya", False)]
    _assert_only_newest_published(host, gen_b, (initial, gen_a))
    assert host.dispatch_mod_command("/probe", "x", is_admin=True) == "gen_b:/probe"
    gen_b.handlers["/probe"].assert_called_once_with("x")


def test_close_during_inflight_binding_never_revives_commands(sandbox):
    """close() while a generation is mid-binding: nothing it registered may become dispatchable."""
    sandbox.publish(_Generation("gen0", ("/probe",)))
    host = _host(sandbox.root)

    gate = _Gate()
    gen_c = sandbox.publish(_Generation("gen_c", ("/probe", "/onlyc"), gate=gate))
    errors: list = []
    thread = _spawn(lambda: host.set_capabilities(frozenset({"cap-c"})), errors)
    try:
        gate.wait_entered()
        host.close()
        gate.open()
        _join(thread, errors)
    finally:
        gate.open()
        thread.join(_WAIT)

    assert gen_c.results == [("/probe", True), ("/onlyc", True)]
    assert host.mod_command_names() == ()
    for name in ("/probe", "/onlyc", "/late"):
        for admin in (False, True):
            assert host.dispatch_mod_command(name, "", is_admin=admin) is None
    for handler in gen_c.handlers.values():
        handler.assert_not_called()
    for register in gen_c.registrations:
        assert register("/late", Mock(return_value="late")) is False
