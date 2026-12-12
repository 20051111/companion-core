"""Offline acceptance tests for the human-state mod."""

from __future__ import annotations

import ast
import importlib
import json
import logging
import shutil
import sqlite3
import sys
from contextlib import closing
from dataclasses import asdict, replace
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import yaml

from app.config import load_config
from app.mod_host import GateSignal, ModHost, TurnInfo
from app.session import TurnCoordinator
from mods.human_state import params as human_params, state, store
from tests.test_session import _build_core, _wait_for

SOURCE = Path(state.__file__).parent
ROOT = SOURCE.parents[1]
UTC = ZoneInfo("UTC")


def at(hour: int, minute: int = 0, *, day: int = 12) -> int:
    return int(datetime(2026, 12, day, hour, minute, tzinfo=UTC).timestamp())


def turn(now: int, *ids: int) -> TurnInfo:
    return TurnInfo(ids or (2,), "在吗", now)


def append(path: Path, msg_id: int, ts: int, role: str = "user") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as out:
        out.write(json.dumps(dict(msg_id=msg_id, ts=ts, role=role, text="ignored", media_refs=[])) + "\n")


@pytest.fixture
def runtime(tmp_path):
    return state.HumanState(tmp_path / "modsdata/human_state", tmp_path / "logs.jsonl", tmp_path / "db.sqlite", UTC)


def test_daytime_active(runtime):
    now = at(14)
    append(runtime.raw_log_path, 1, now - 120)
    assert runtime.gate_signal(turn(now)) is None
    assert state.judge([now - 120], now, UTC).state == "awake"


def test_sleeping_at_inclusive_silence_threshold(runtime):
    now = at(4)
    append(runtime.raw_log_path, 1, now - state.DEFAULTS.silence_threshold_sec)
    signal = runtime.gate_signal(turn(now))
    assert signal == GateSignal("sleeping", at(8))
    assert signal.wake_at > now
    assert not runtime.data_dir.exists()


def test_sleep_window_recently_active(runtime):
    now = at(4)
    append(runtime.raw_log_path, 1, now - state.DEFAULTS.silence_threshold_sec + 1)
    assert runtime.gate_signal(turn(now)) is None


@pytest.mark.parametrize("hour", [8, 15])
def test_outside_sleep_window_after_long_silence(runtime, hour):
    now = at(hour)
    append(runtime.raw_log_path, 1, now - 6 * 3600)
    assert runtime.gate_signal(turn(now)) is None


def test_missing_log(runtime):
    assert runtime.gate_signal(turn(at(4))) is None
    assert runtime.current_state() == {"state": "unknown"}
    assert not runtime.db_path.exists()


def test_empty_log(runtime):
    runtime.raw_log_path.touch()
    assert runtime.gate_signal(turn(at(4))) is None


def test_bad_lines_and_assistant_rows_are_ignored(runtime):
    now = at(4)
    runtime.raw_log_path.write_bytes(b'{ invalid json\n{"msg_id": 2, "ts": 1797048000, "role": "user"}\n\xff\n')
    append(runtime.raw_log_path, 3, now - 60, role="assistant")
    append(runtime.raw_log_path, 1, now - 6000)
    assert state.sources.read_user_activity(runtime.raw_log_path, 0) == [(1, now - 6000)]
    assert runtime.gate_signal(turn(now, 4)) == GateSignal("sleeping", at(8))


def test_cursor_excludes_old_user_and_includes_first_active_row(runtime):
    now = at(4)
    with closing(sqlite3.connect(runtime.db_path)) as db, db:
        db.execute("CREATE TABLE system_state (key TEXT PRIMARY KEY, value TEXT)")
        db.execute("INSERT INTO system_state VALUES ('active_cursor_id', '1')")
    append(runtime.raw_log_path, 1, now - 6000)
    assert runtime.gate_signal(turn(now)) is None
    append(runtime.raw_log_path, 2, now - 6000)
    assert runtime.gate_signal(turn(now, 3)) == GateSignal("sleeping", at(8))


def test_late_night_active_is_tired_and_does_not_block(runtime):
    now = at(4)
    append(runtime.raw_log_path, 1, now - 60)
    assert state.judge([now - 60], now, UTC).state == "tired"
    assert state.judge([now - 1800], now, UTC).state == "awake"
    assert runtime.gate_signal(turn(now)) is None


def test_corrupt_snapshot_rebuilds(runtime):
    runtime.data_dir.mkdir(parents=True)
    (runtime.data_dir / "state.json").write_text("{{{ not json", encoding="utf-8")
    assert runtime.current_state() == {"state": "unknown"}
    append(runtime.raw_log_path, 2, at(14))
    runtime.on_turn_end(turn(at(14)), "ignored")
    assert runtime.current_state()["state"] == "awake"


def test_incomplete_snapshot_is_unknown(runtime):
    runtime.data_dir.mkdir(parents=True)
    (runtime.data_dir / "state.json").write_text('{"state":"awake"}', encoding="utf-8")
    assert runtime.current_state() == {"state": "unknown"}


def test_missing_snapshot_is_unknown(runtime):
    assert runtime.current_state() == {"state": "unknown"}
    assert not runtime.data_dir.exists()


def test_turn_end_atomically_writes_snapshot_including_current_batch(runtime, monkeypatch):
    now = at(4)
    append(runtime.raw_log_path, 1, now - 6000)
    append(runtime.raw_log_path, 2, now)
    real_replace = store.os.replace
    expected = {"state": "tired", "last_user_ts": now, "wake_at": None}
    calls = []

    def checked_replace(source, target):
        assert source.parent == target.parent == runtime.data_dir
        assert target.name == "state.json"
        assert json.loads(source.read_bytes()) == expected
        calls.append(source)
        real_replace(source, target)

    with monkeypatch.context() as patch:
        patch.setattr(store.os, "replace", checked_replace)
        runtime.on_turn_end(turn(now), "not stored")
    assert len(calls) == 1
    assert [item.name for item in runtime.data_dir.iterdir()] == ["state.json"]
    assert runtime.current_state() == expected


def test_sleeping_takes_precedence_over_tired():
    now = at(4)
    params = replace(state.DEFAULTS, silence_threshold_sec=600)
    assert state.judge([now - 600], now, UTC, params).state == "sleeping"


def test_sleep_window_wraps_midnight():
    params = replace(state.DEFAULTS, sleep_start_hour=23, sleep_end_hour=7)
    ts = at(21)
    assert state.judge([ts], at(23), UTC, params).wake_at == at(7, day=13)
    assert state.judge([ts], at(6, day=13), UTC, params).wake_at == at(7, day=13)
    assert state.judge([ts], at(7, day=13), UTC, params).state == "awake"


def test_wake_at_moves_past_an_elapsed_local_end():
    now = at(8, 1)
    assert state._wake_at(now, datetime.fromtimestamp(now, UTC), 8) == at(8, day=13)


def test_gate_exception_logs_error_and_allows_turn(runtime, monkeypatch, caplog):
    def fail(*args):
        raise RuntimeError("test failure")

    monkeypatch.setattr(state.sources, "read_user_activity", fail)
    assert runtime.gate_signal(turn(at(4))) is None
    assert any(record.levelno == logging.ERROR and record.exc_info for record in caplog.records)


def test_only_current_batch_is_not_history(runtime):
    now = at(4)
    append(runtime.raw_log_path, 1, now - 6000)
    append(runtime.raw_log_path, 2, now)
    assert runtime.gate_signal(turn(now, 2, 1)) is None


def test_current_row_only_is_not_history(runtime):
    append(runtime.raw_log_path, 1, at(4))
    assert runtime.gate_signal(turn(at(4), 1)) is None


def test_init_only_reexports():
    source = (SOURCE / "__init__.py").read_text(encoding="utf-8")
    assert len(source.splitlines()) <= 30
    assert all(isinstance(node, ast.ImportFrom) and node.module in {"__future__", "state"} for node in ast.parse(source).body)


@pytest.fixture
def isolated_mod(tmp_path, monkeypatch):
    def is_mod(name):
        return name == "mods" or name.startswith("mods.")

    for name in tuple(sys.modules):
        if is_mod(name):
            monkeypatch.delitem(sys.modules, name)
    shutil.copytree(SOURCE, tmp_path / "mods/human_state", ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copyfile(ROOT / "config.example.yaml", tmp_path / "config.example.yaml")
    (tmp_path / "ARCHITECTURE.md").touch()
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    yield tmp_path
    for name in tuple(sys.modules):
        if is_mod(name):
            del sys.modules[name]


def test_import_has_no_runtime_file_side_effects(isolated_mod, monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("import must not access runtime files")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", unexpected)
        patch.setattr(sqlite3, "connect", unexpected)
        mod = importlib.import_module("mods.human_state")
        assert mod.gate_signal(turn(at(4))) is None
        assert mod.current_state() == {"state": "unknown"}
    assert not (isolated_mod / "modsdata").exists()


@pytest.fixture
def make_host(isolated_mod):
    def build(*, enabled=True, timezone="UTC", declare=True):
        root = isolated_mod
        settings = yaml.safe_load((root / "config.example.yaml").read_text(encoding="utf-8"))
        settings.update(timezone=timezone, paths={**settings["paths"], "memory_dir": "logs", "db_path": "core.db"})
        settings["mod_host"].update(enabled=True, gate_enabled=True, inject_enabled=True)
        (root / "config.yaml").write_text(yaml.safe_dump(settings), encoding="utf-8")
        declaration_dir = root / "config/mods"
        declaration_dir.mkdir(parents=True, exist_ok=True)
        if declare:
            example = ROOT / "config/mods/human_state.example.yaml"
            declaration = yaml.safe_load(example.read_text(encoding="utf-8"))
            assert declaration["enabled"] is False
            declaration["enabled"] = enabled
            (declaration_dir / "human_state.yaml").write_text(yaml.safe_dump(declaration), encoding="utf-8")
        return ModHost(root, load_config("config.yaml", repo_root=root))

    return build


@pytest.mark.parametrize("elapsed", [90 * 60, 5 * 60])
def test_host_calls_gate_after_current_user_row_lands(make_host, isolated_mod, elapsed):
    host = make_host()
    assert "human_state" in host.mods()
    host.call_hook("on_process_start")
    now, path = at(4), isolated_mod / "logs/raw_logs.jsonl"
    append(path, 1, now - elapsed)
    append(path, 2, now)
    sleeping = elapsed >= 90 * 60
    assert host.call_hook("gate_signal", turn(now)) == ((GateSignal("sleeping", at(8)),) if sleeping else ())
    assert host.gate_decision(turn(now)) is not sleeping
    params = isolated_mod / "modsdata/human_state/params.yaml"
    assert params.is_file()  # M4-R: params.yaml template is written on process start
    assert sorted(p.name for p in params.parent.iterdir()) == ["params.yaml"]  # gate path writes no state.json


def test_host_timezone_configuration_changes_gate(make_host, isolated_mod):
    now = at(4)
    append(isolated_mod / "logs/raw_logs.jsonl", 1, now - 6000)
    utc_host = make_host(timezone="UTC")
    utc_host.call_hook("on_process_start")
    assert not utc_host.gate_decision(turn(now))
    shanghai_host = make_host(timezone="Asia/Shanghai")
    shanghai_host.call_hook("on_process_start")
    assert shanghai_host.gate_decision(turn(now))


def test_disabled_declaration_does_not_load_hooks(make_host):
    host = make_host(enabled=False)
    assert "human_state" not in host.mods()
    assert host.call_hook("gate_signal", turn(at(4))) == ()
    assert host.gate_decision(turn(at(4)))
    assert host.collect_dynamic_blocks(turn(at(4))) == host.scheduled_jobs() == host.collect_outbound() == ()
    assert "mods.human_state" not in sys.modules


def test_t_close_raw_log_append_bytes_match_absent_mod(make_host, isolated_mod):
    def run(name, host):
        root = isolated_mod / name
        root.mkdir()
        transcript = []
        host.call_hook("on_process_start")
        with _build_core(root, ("first reply", "second reply")) as core:
            coordinator = TurnCoordinator(
                core, base_window=0, gate=host.gate_decision, inject=host.collect_dynamic_blocks,
                host=host, lifecycle=lambda name, args: host.call_hook(name, *args), now=lambda: at(4),
            )
            try:
                for text in ("hello", "晚安"):
                    coordinator.submit(text)
                    _wait_for(coordinator.barrier)
                    transcript.append((root / "profiles/raw_logs.jsonl").read_bytes())
                assert core.client.calls == 2
            finally:
                _wait_for(coordinator.close)
        return transcript

    assert run("absent", make_host(declare=False)) == run("disabled", make_host(enabled=False))
    assert not (isolated_mod / "modsdata").exists()


def test_params_template(tmp_path):
    data_dir = tmp_path / "modsdata/human_state"
    assert human_params.load_params(data_dir) == state.DEFAULTS
    raw = (data_dir / "params.yaml").read_text(encoding="utf-8")
    values = asdict(state.DEFAULTS)
    assert yaml.safe_load(raw) == values
    assert len(raw.encode("utf-8")) < 2048
    for comment, key, (field, default) in zip(raw.splitlines()[::2], raw.splitlines()[1::2], values.items(), strict=True):
        assert comment.startswith("# ") and comment.endswith(f"（默认 {default}）")
        assert key.startswith(f"{field}: ")


def test_params_unknown_key(tmp_path, caplog):
    (tmp_path / "params.yaml").write_text("unused_option: secret-value\nsleep_end_hour: 9\n", encoding="utf-8")
    assert human_params.load_params(tmp_path) == replace(state.DEFAULTS, sleep_end_hour=9)
    warnings = [r.message for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1 and "unused_option" in warnings[0] and "secret-value" not in warnings[0]


def test_params_invalid_values(tmp_path, caplog):
    (tmp_path / "params.yaml").write_text(
        "sleep_end_hour: true\nsilence_threshold_sec: -1\nlate_night_start_hour: 25\nsleep_start_hour: 23\n",
        encoding="utf-8",
    )
    assert human_params.load_params(tmp_path) == replace(state.DEFAULTS, sleep_start_hour=23)
    warnings = [r.message for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 3
    for key in ("sleep_end_hour", "silence_threshold_sec", "late_night_start_hour"):
        assert any(key in warning and "expected" in warning for warning in warnings)


@pytest.mark.parametrize("raw", [b"\xff", b"[malformed-secret", b"[foo]", b"", b"bad: !!bool malformed-secret"])
def test_params_invalid_document_is_preserved(tmp_path, caplog, raw):
    path = tmp_path / "params.yaml"
    path.write_bytes(raw)
    assert human_params.load_params(tmp_path) == state.DEFAULTS
    assert path.read_bytes() == raw
    assert len(caplog.records) == 1 and caplog.records[0].levelno == logging.WARNING
    assert "malformed-secret" not in caplog.text and caplog.records[0].exc_info is None


def test_params_import_does_not_create_data_dir(isolated_mod, monkeypatch):
    monkeypatch.chdir(isolated_mod)
    importlib.import_module("mods.human_state")
    assert not Path("modsdata").exists()


def test_params_used_on_start_only(isolated_mod, make_host):
    path = isolated_mod / "modsdata/human_state/params.yaml"
    path.parent.mkdir(parents=True)
    path.write_text("sleep_start_hour: 21\nsleep_end_hour: 0\nsilence_threshold_sec: 60\n", encoding="utf-8")
    host = make_host()
    host.call_hook("on_process_start")
    runtime = sys.modules["mods.human_state.state"]._runtime
    assert (runtime.params.sleep_start_hour, runtime.params.sleep_end_hour, runtime.params.silence_threshold_sec) == (21, 0, 60)
    now = at(23, 50)
    append(runtime.raw_log_path, 1, now - 61)
    assert runtime.gate_signal(turn(now)) == GateSignal("sleeping", at(0, day=13))
    path.write_text("sleep_start_hour: 0\n", encoding="utf-8")
    assert runtime.gate_signal(turn(now)) == GateSignal("sleeping", at(0, day=13))


@pytest.mark.parametrize(("utc_hour", "minute", "silence_minutes", "expected"), [
    (16, 30, 100, "sleeping"),  # 00:30 local
    (15, 50, 100, "awake"),     # 23:50 local, outside the sleep window
    (19, 0, 1, "tired"),       # 03:00 local
    (16, 10, 1, "tired"),      # 00:10 local
    (15, 50, 1, "awake"),      # 23:50 local
])
def test_default_sleep_and_late_night_schedule(tmp_path, utc_hour, minute, silence_minutes, expected):
    now = at(utc_hour, minute)
    runtime = state.HumanState(tmp_path / "snapshot", tmp_path / "raw.jsonl", tmp_path / "input.db",
                               ZoneInfo("Asia/Shanghai"))
    append(runtime.raw_log_path, 1, now - silence_minutes * 60)
    runtime.on_turn_end(turn(now), "offline reply")
    assert runtime.current_state()["state"] == expected
    if expected == "sleeping":
        assert runtime.current_state()["wake_at"] == at(0, day=13)


def test_sleep_end_hour_24_is_next_midnight(tmp_path):
    (tmp_path / "params.yaml").write_text("sleep_start_hour: 21\nsleep_end_hour: 24\n", encoding="utf-8")
    params = human_params.load_params(tmp_path)
    assert state.judge([at(21)], at(23), UTC, params).wake_at == at(0, day=13)
