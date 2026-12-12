"""Offline tests for the mood-state model, snapshot and real host hooks."""
from __future__ import annotations

import ast
import importlib
import json
import logging
import re
import sys
from contextlib import contextmanager
from dataclasses import asdict, replace
from pathlib import Path
from typing import Iterator

import pytest
import yaml
from app.config import load_config
from app.context_builder import ContextBuilder
from app.core import CompanionCore
from app.embedder import FakeEmbedder
from app.llm import FakeClient
from app.memory_pager import MemoryPager
from app.mod_host import ModHost, TurnInfo
from app.rawlog import RawLog
from app.retrieval import Retriever
from app.session import TurnCoordinator
from app.store import Store
from mods.mood_state import inject, params as mood_params, store
from mods.mood_state.state import Params, Signals, State, decay, update

P = Params()
TURN = TurnInfo((1, 2, 3), "客观输入", 10_000)


def test_initial_state() -> None:
    assert State.initial(P) == State(P.initial_energy, P.initial_clingy)


def test_one_half_life() -> None:
    p = replace(P, min_value=10)
    assert decay(65, p.energy_half_life_sec, p, half_life_sec=p.energy_half_life_sec) == round(10 + 55 / 2)


def test_long_silence_reaches_floor() -> None:
    for half in (P.energy_half_life_sec, P.clingy_half_life_sec):
        assert decay(100, 10 * half, P, half_life_sec=half) == P.min_value


def test_decay_is_monotone_and_ignores_negative_elapsed() -> None:
    half = P.clingy_half_life_sec
    values = [decay(83, n * half // 4, P, half_life_sec=half) for n in range(-2, 41)]
    assert values[:3] == [83] * 3 and values == sorted(values, reverse=True)


def test_update_clamps_and_uses_ints() -> None:
    result = update(State(500, -50, 0), Signals(0, P.long_user_chars, 3, 20), P)
    assert (result.energy, result.clingy) == (100, 8)
    assert type(result.energy) is type(result.clingy) is int


def test_burst_adds_both_steps() -> None:
    result = update(None, Signals(0, 1, P.burst_threshold, 20), P)
    assert (result.energy, result.clingy) == (50 + P.burst_energy_step, 20 + P.burst_clingy_step)


def test_long_user_message_adds_energy() -> None:
    short = update(None, Signals(0, P.long_user_chars - 1, 1, 20), P)
    long = update(None, Signals(0, P.long_user_chars, 1, 20), P)
    assert long.energy - short.energy == P.long_user_energy_step


def test_long_gap_adds_clingy_after_decay() -> None:
    prev = State(50, 80, 0)
    result = update(prev, Signals(P.long_gap_sec, 1, 1, 20), P)
    baseline = round(80 * 0.5 ** (P.long_gap_sec / P.clingy_half_life_sec))
    assert result.clingy == baseline + P.long_gap_clingy_step


@pytest.mark.parametrize(("reply_chars", "boost"), [(19, 0), (20, 4), (45, 4), (80, 4), (81, 0)])
def test_ratio_uses_previous_user_length(reply_chars: int, boost: int) -> None:
    result = update(State(50, 20, 0, 20, 100), Signals(0, 1, 1, reply_chars), P)
    assert result.energy == 50 + boost
    assert update(State(50, 20), Signals(0, 1, 1, reply_chars), P).energy == 50


def test_first_turn_skips_long_gap_and_ratio() -> None:
    assert update(None, Signals(90_000, 10, 1, 19), P) == State(50, 24, 90_000, 10, 19)
    assert update(None, Signals(90_000, 10, 1, 20), P).clingy == 20


@pytest.mark.parametrize("raw", [b"{broken", b"\xff", b" " * 1_000_001, b'{"schema":true}'])
def test_corrupt_state_defaults(tmp_path: Path, caplog: pytest.LogCaptureFixture, raw: bytes) -> None:
    (tmp_path / "state.json").write_bytes(raw)
    assert store.load(tmp_path, P) == State.initial(P)
    assert "snapshot invalid" in caplog.text


def test_missing_state_defaults_without_writes(tmp_path: Path) -> None:
    assert store.load(tmp_path, P) == State.initial(P)
    assert not list(tmp_path.iterdir())


def test_atomic_write_and_numeric_only_payload(tmp_path: Path) -> None:
    runtime = inject.MoodState(tmp_path)
    runtime.advance(TURN, "12345|||67890")
    path = tmp_path / "state.json"
    assert list(tmp_path.iterdir()) == [path]
    raw = path.read_text(encoding="utf-8")
    assert json.loads(raw) == asdict(State(58, 32, TURN.now, len(TURN.text), 10))
    assert set(TURN.text).isdisjoint(raw)


def test_atomic_failure_preserves_snapshot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    first = State(62, 35, 100)
    assert store.save(tmp_path, first)
    def fail(*_args: object) -> None:
        raise OSError("replacement failed")
    monkeypatch.setattr(store.os, "replace", fail)
    assert not store.save(tmp_path, replace(first, energy=10))
    assert store.load(tmp_path, P) == first and len(list(tmp_path.iterdir())) == 1


def test_block_exact_format_and_objective_words() -> None:
    block = inject.render_block(State(62, 35))
    assert re.fullmatch(r'<mood_momentum energy="62" clingy="35">活力 62 黏人 35</mood_momentum>', block)
    assert not re.search(r"你|我|好像|开心|难过|想你", block)


def test_no_root_leaves_module_uninitialized(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(inject, "_mood", None)
    monkeypatch.setattr(inject, "_find_repo_root", lambda: None)
    inject.on_process_start()
    inject.on_turn_end(TURN, "ignored")
    assert inject.current_state() == {} and inject.dynamic_blocks(TURN) == ()


def test_wrapper_is_only_reexports(repo_root: Path) -> None:
    source = (repo_root / "mods/mood_state/__init__.py").read_text(encoding="utf-8")
    assert len(source.splitlines()) <= 30
    doc, future, reexports, exports = ast.parse(source).body
    assert isinstance(doc, ast.Expr) and isinstance(doc.value, ast.Constant)
    assert isinstance(future, ast.ImportFrom) and future.module == "__future__"
    assert isinstance(reexports, ast.ImportFrom) and reexports.module == "inject" and reexports.level == 1
    assert isinstance(exports, ast.Assign) and isinstance(ast.literal_eval(exports.value), tuple)


@pytest.fixture
def sandbox_mod(tmp_path: Path, repo_root: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    names = lambda: [name for name in sys.modules if name == "mods" or name.startswith("mods.")]
    for name in names():
        monkeypatch.delitem(sys.modules, name)
    package = tmp_path / "mods/mood_state"
    package.mkdir(parents=True)
    for path in (repo_root / "mods/mood_state").glob("*.py"):
        (package / path.name).write_bytes(path.read_bytes())
    (tmp_path / "ARCHITECTURE.md").touch()
    (tmp_path / "config.example.yaml").write_bytes((repo_root / "config.example.yaml").read_bytes())
    yield tmp_path
    for name in names():
        del sys.modules[name]


def test_import_has_no_runtime_io(sandbox_mod: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.syspath_prepend(str(sandbox_mod))
    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    def unexpected(*_args: object, **_kwargs: object) -> None:
        pytest.fail("runtime file access during import")
    with monkeypatch.context() as check:
        for name in ("open", "mkdir", "stat", "resolve"):
            check.setattr(Path, name, unexpected)
        assert importlib.import_module("mods.mood_state").current_state() == {}
    assert not (sandbox_mod / "modsdata").exists()


def _host(root: Path, *, enabled: bool = True) -> ModHost:
    directory = root / "config/mods"
    directory.mkdir(parents=True)
    (directory / "mood_state.yaml").write_text(f"module: mods.mood_state\nenabled: {str(enabled).lower()}\n", encoding="utf-8")
    cfg = load_config(root / "config.example.yaml", repo_root=root)
    return ModHost(root, replace(cfg, mod_host=replace(cfg.mod_host, enabled=True, inject_enabled=True, gate_enabled=True)))


@contextmanager
def _core(root: Path) -> Iterator[CompanionCore]:
    cfg = load_config(root / "config.example.yaml", repo_root=root)
    profiles = root / "profiles"
    profiles.mkdir()
    for name, text in (("SOUL.md", "静态角色"), ("USER.md", "静态档案")):
        (profiles / name).write_text(text, encoding="utf-8")
    now = lambda: TURN.now
    raw = RawLog(profiles / "raw_logs.jsonl", clock=now)
    embedder, client = FakeEmbedder(8), FakeClient(["ok"])
    with Store(root / "episodic.db", categories=cfg.pager.categories, clock=now) as db:
        retriever = Retriever(store=db, embedder=embedder, retrieval_cfg=cfg.retrieval, clock=now)
        builder = ContextBuilder(raw_log=raw, store=db, retriever=retriever, memory_dir=profiles,
                                 timezone_name=cfg.timezone, clock=now)
        pager = MemoryPager(raw_log=raw, store=db, embedder=embedder, client=client,
                            config=cfg, clock=now, purify_instruction="")
        yield CompanionCore(config=cfg, raw_log=raw, store=db, retriever=retriever,
                            context_builder=builder, client=client, pager=pager, clock=now)


def test_real_host_and_restart_continuity(sandbox_mod: Path) -> None:
    host = _host(sandbox_mod)
    assert set(host.mods()) == {"mood_state"}
    host.call_hook("on_process_start")
    assert host.collect_dynamic_blocks(TURN) == ()
    host.call_hook("on_turn_end", TURN, "ok")
    blocks = host.collect_dynamic_blocks(TURN)
    assert len(blocks) == 1 and len(blocks[0]) <= 300
    module = sys.modules["mods.mood_state"]
    before = module.current_state()
    host.call_hook("on_process_start")
    assert module.current_state() == before and host.collect_dynamic_blocks(TURN) == blocks
    host.call_hook("on_turn_end", TURN, "ok")
    assert host.collect_dynamic_blocks(TURN) != blocks


def test_isolated_render_failure_keeps_main_reply(
    sandbox_mod: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    host = _host(sandbox_mod)
    host.call_hook("on_process_start")
    host.call_hook("on_turn_end", TURN, "ok")
    def boom(_state: State) -> str:
        raise RuntimeError("test render error")
    monkeypatch.setattr(sys.modules["mods.mood_state.inject"], "render_block", boom)
    replies: list[str] = []
    with _core(sandbox_mod) as core:
        turn = TurnCoordinator(core, base_window=0, inject=host.collect_dynamic_blocks, on_reply=replies.append)
        try:
            turn.submit(TURN.text)
        finally:
            turn.close()
    assert replies == ["ok"]
    errors = [r for r in caplog.records if r.name == "app.mod_host" and r.levelno == logging.ERROR]
    assert len(errors) == 1 and "mood_state.dynamic_blocks" in errors[0].getMessage()


def test_disabled_declaration_preserves_prompt_bytes(sandbox_mod: Path) -> None:
    host = _host(sandbox_mod, enabled=False)
    blocks = host.collect_dynamic_blocks(TURN)
    assert not host.mods() and blocks == () and host.gate_decision(TURN) is True
    assert host.scheduled_jobs() == host.collect_outbound() == ()
    assert "mods.mood_state" not in sys.modules
    with _core(sandbox_mod) as core:
        builder = core.context_builder
        plain = builder.build(TURN.text, mark_accessed=False)
        disabled = builder.build(TURN.text, mark_accessed=False, injected_blocks=blocks)
        assert disabled.system_instruction.encode() == plain.system_instruction.encode()
        assert disabled.user_text.encode() == plain.user_text.encode()


def test_params_template(tmp_path: Path) -> None:
    data_dir = tmp_path / "modsdata/mood_state"
    assert mood_params.load_params(data_dir) == P
    text = (data_dir / "params.yaml").read_text(encoding="utf-8")
    values = asdict(P)
    assert len(values) == 16 and yaml.safe_load(text) == values
    assert len(text.encode("utf-8")) < 2048
    for comment, setting, (key, value) in zip(text.splitlines()[::2], text.splitlines()[1::2],
                                                values.items(), strict=True):
        assert comment.startswith("# ") and comment.endswith(f"（默认 {value}）")
        assert setting.startswith(f"{key}: ")


def test_params_unknown_key(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    (tmp_path / "params.yaml").write_text("initial_energy: 63\nunknown_setting: secret-value\n", encoding="utf-8")
    assert mood_params.load_params(tmp_path) == replace(P, initial_energy=63)
    warnings = [r.message for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1 and "unknown_setting" in warnings[0] and "secret-value" not in warnings[0]


def test_params_template_round_trips_without_warnings(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    data_dir = tmp_path / "modsdata/mood_state"
    assert mood_params.load_params(data_dir, P) == P
    caplog.clear()
    assert mood_params.load_params(data_dir, P) == P
    assert caplog.records == []
    (data_dir / "params.yaml").write_text("min_value: 0\nmax_value: 80\n", encoding="utf-8")
    caplog.clear()
    assert mood_params.load_params(data_dir, P) == replace(P, max_value=80)
    assert caplog.records == []
    (data_dir / "params.yaml").write_text("min_value: -1\n", encoding="utf-8")
    caplog.clear()
    assert mood_params.load_params(data_dir, P) == P
    assert len(caplog.records) == 1 and caplog.records[0].levelno == logging.WARNING


def test_params_invalid_values(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    (tmp_path / "params.yaml").write_text("initial_energy: true\nburst_threshold: -3\nshort_reply_chars: 21\n",
                                          encoding="utf-8")
    assert mood_params.load_params(tmp_path) == replace(P, short_reply_chars=21)
    warnings = [r.message for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 2
    for key in ("initial_energy", "burst_threshold"):
        assert any(key in warning and "int" in warning for warning in warnings)


@pytest.mark.parametrize("raw", [b"\xff", b"[malformed-secret", b"[foo]", b"", b"bad: !!bool malformed-secret"])
def test_params_invalid_document_is_preserved(tmp_path: Path, caplog: pytest.LogCaptureFixture, raw: bytes) -> None:
    path = tmp_path / "params.yaml"
    path.write_bytes(raw)
    assert mood_params.load_params(tmp_path) == P
    assert path.read_bytes() == raw
    assert len(caplog.records) == 1 and caplog.records[0].levelno == logging.WARNING
    assert "malformed-secret" not in caplog.text and caplog.records[0].exc_info is None


@pytest.mark.parametrize("bounds", ["min_value: 80\nmax_value: 50\n", "max_value: 101\n"])
def test_invalid_params_bounds_reset_entire_file(tmp_path: Path, caplog: pytest.LogCaptureFixture, bounds: str) -> None:
    (tmp_path / "params.yaml").write_text("initial_energy: 68\n" + bounds, encoding="utf-8")
    assert mood_params.load_params(tmp_path) == P
    assert len(caplog.records) == 1 and "bounds" in caplog.records[0].message


def test_params_import_does_not_create_data_dir(sandbox_mod: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(sandbox_mod)
    monkeypatch.syspath_prepend(str(sandbox_mod))
    importlib.import_module("mods.mood_state")
    assert not Path("modsdata").exists()


def test_params_used_on_start_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data_dir = tmp_path / "modsdata/mood_state"
    data_dir.mkdir(parents=True)
    path = data_dir / "params.yaml"
    path.write_text("initial_energy: 70\nmax_value: 80\n", encoding="utf-8")
    monkeypatch.setattr(inject, "_find_repo_root", lambda: tmp_path)
    monkeypatch.setattr(inject, "_mood", None)
    inject.on_process_start()
    assert inject._mood.params == replace(P, initial_energy=70, max_value=80)
    assert inject.current_state()["energy"] == 70
    path.write_text("initial_energy: 30\n", encoding="utf-8")
    inject.on_turn_end(TURN, "reply")
    assert inject.current_state()["energy"] == 78


def test_params_template_write_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                       caplog: pytest.LogCaptureFixture) -> None:
    def fail(*_args: object) -> None:
        raise OSError("sensitive filesystem details")

    with monkeypatch.context() as patch:
        patch.setattr(mood_params.os, "replace", fail)
        assert mood_params.load_params(tmp_path) == P
    assert not list(tmp_path.iterdir())
    assert len(caplog.records) == 1 and caplog.records[0].levelno == logging.WARNING
    assert "sensitive filesystem details" not in caplog.text
