"""M4 `sleep_rhythm` · 作息四态 / 弹性作息底座 / 到点补课 / 管理员 ``/sleep``（纯离线）。

口径：
- 全部用例走 ``tmp_path`` 隔离目录，**零真实网络 / 零真实 LLM / 零真实 embedding / 零 fast_worker**；
  ``tests/conftest.py`` 已全局封禁 socket，本文件再叠一层「源码里不得出现联网 / 线程 / 模型符号」的扫描。
- 仓库根一律被替换成 ``tmp_path``，运行态只落在 ``tmp_path/modsdata/sleep_rhythm/``；
  **绝不读写**仓库内真实的 ``memory/`` / ``data/`` / ``modsdata/``。
- 只读仓库内 ``mods/sleep_rhythm/**`` 源码。
- 后续 Stage 只在本文件**追加**用例，不得删改已有断言。
"""

from __future__ import annotations

import ast
import json
import logging
import random
from dataclasses import asdict
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

import mods.sleep_rhythm as sr_host
from mods.sleep_rhythm import engine as sr_engine
from mods.sleep_rhythm import params as sr_params
from mods.sleep_rhythm import schedule as sr_schedule
from mods.sleep_rhythm import state as sr_state
from mods.sleep_rhythm import vocab as sr_vocab

PACKAGE = Path(__file__).resolve().parents[1] / "mods" / "sleep_rhythm"
REPO_ROOT = Path(__file__).resolve().parents[1]

#: 固定「现在」：2026-03-11（周三）22:50，周期锚点 = 2026-03-11（工作日基准）。
BASE = datetime(2026, 3, 11, 22, 50)
BASE_TS = BASE.timestamp()

#: 本包自身的模块名（相对 import 只允许落在这些名字上）。
_OWN_MODULES = frozenset({"params", "schedule", "state", "engine", "vocab"})

#: 源码里不得出现的联网 / 线程 / 子进程 / 模型符号（纯文本扫描，大小写敏感）。
_FORBIDDEN_SOURCE_TOKENS = (
    "socket",
    "urllib",
    "requests",
    "http.client",
    "subprocess",
    "threading",
    "start_new_thread",
    "multiprocessing",
    "asyncio",
    "os.system",
    "popen",
    "openai",
    "httpx",
)

#: 只允许出现在文档字符串里的符号（护栏：不得写静态头、不得调 fast_worker、不得自开主动通道）。
_DOCSTRING_ONLY_TOKENS = (
    "system_instruction",
    "fast_worker",
    "poll_outbound",
    "request_proactive",
)

#: 模块级（import 期）不得执行的调用名：文件 IO / 网络 / 后台执行体 / 业务加载入口。
_FORBIDDEN_MODULE_LEVEL_CALLS = frozenset({
    "open",
    "read_text",
    "write_text",
    "read_bytes",
    "write_bytes",
    "mkdir",
    "unlink",
    "rmdir",
    "safe_load",
    "safe_dump",
    "NamedTemporaryFile",
    "load_params",
    "load_state",
    "save_state",
    "system",
    "popen",
    "Popen",
    "Thread",
    "urlopen",
    "connect",
})


# --------------------------------------------------------------------------- 参数与计划（零抖动，可复现）


def _params(**overrides) -> sr_params.Params:
    """零抖动参数：所有时间断言完全可复现（不依赖随机源）。"""
    base = dict(
        workday_bedtime="23:30",
        workday_wake_time="07:00",
        weekend_bedtime="00:30",
        weekend_wake_time="09:00",
        bedtime_jitter_minutes=0,
        wake_jitter_minutes=0,
        wind_down_lead_minutes=45,
        cooldown_minutes=20,
        farewell_buffer_minutes=3,
        hard_limit_grace_minutes=60,
        hard_limit_warning_minutes=12,
        late_compensation_ratio=0.5,
        late_compensation_cap_minutes=60,
        max_pending_messages=50,
        enable_catchup=True,
    )
    base.update(overrides)
    return sr_params.Params(**base)


PARAMS = _params()

#: 工作日基准下的本周期计划（零抖动 → 完全确定）。
WORKDAY_PLAN = sr_schedule.sample_plan(BASE, PARAMS, rest_day=False, late_minutes=0)


def _ts(moment: datetime) -> float:
    return moment.timestamp()


def _write_params(data_dir: Path, params: sr_params.Params) -> Path:
    """写出 ``params.yaml``（全部显式加引号 / 布尔字面量，避免 YAML 歧义）。"""
    data_dir.mkdir(parents=True, exist_ok=True)
    lines = []
    for key, value in asdict(params).items():
        if isinstance(value, bool):
            lines.append(f"{key}: {'true' if value else 'false'}")
        elif isinstance(value, str):
            lines.append(f'{key}: "{value}"')
        else:
            lines.append(f"{key}: {value}")
    path = data_dir / sr_params.PARAMS_FILE_NAME
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


# --------------------------------------------------------------------------- 假实现


class _FakeView:
    """只读数据口假实现（``active_window`` / ``system_state``）。"""

    def __init__(self, rows=(), watermark=0, error=None, state_error=None):
        self.rows = tuple(rows)
        self.watermark = watermark
        self.error = error
        self.state_error = state_error
        self.window_calls = 0
        self.state_calls = 0

    def active_window(self):
        self.window_calls += 1
        if self.error is not None:
            raise self.error
        return self.rows

    def system_state(self, key):
        self.state_calls += 1
        if self.state_error is not None:
            raise self.state_error
        if key != sr_host.PENDING_INBOX_KEY:
            return None
        return self.watermark


class _FakePeer:
    """协作口假实现（``peer_state`` / ``publish``）。"""

    def __init__(self, states=None, error=None, publish_error=None):
        self.states = dict(states or {})
        self.error = error
        self.publish_error = publish_error
        self.events = []

    def peer_state(self, name):
        if self.error is not None:
            raise self.error
        return self.states.get(name, {})

    def publish(self, name, payload):
        if self.publish_error is not None:
            raise self.publish_error
        self.events.append((name, payload))


class _FakeFuture:
    def __init__(self, done=True):
        self._done = done

    def done(self):
        return self._done


class _FakeHostTurn:
    """宿主主动回合句柄假实现：本 Mod 只允许使用 ``request_catchup``。"""

    def __init__(self, future=None, error=None):
        self.future = _FakeFuture() if future is None else future
        self.error = error
        self.calls = 0

    def request_catchup(self):
        self.calls += 1
        if self.error is not None:
            raise self.error
        return self.future


class _FakeRuleHandle:
    """与宿主 ``RuleHandle.register`` 同签名的假句柄。"""

    def __init__(self, accepted=True, error=None):
        self.accepted = accepted
        self.error = error
        self.calls = []

    def register(self, rule_id, *, keywords=(), carry_turns=0):
        self.calls.append((rule_id, tuple(keywords), carry_turns))
        if self.error is not None:
            raise self.error
        return self.accepted


class _FixedRng:
    """固定返回值（并夹到区间内）的假随机源。"""

    def __init__(self, value: int):
        self.value = value
        self.calls = 0

    def randint(self, low: int, high: int) -> int:
        self.calls += 1
        return max(low, min(high, self.value))


def _row(role: str, text: str, *, ts: float, msg_id: int):
    return SimpleNamespace(role=role, text=text, ts=ts, msg_id=msg_id)


def _turn(now: float):
    """最小回合对象（宿主 ``TurnInfo`` 同字段：``now``）。"""
    return SimpleNamespace(now=now)


# --------------------------------------------------------------------------- 夹具


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    """隔离工作目录，并把宿主入口模块的运行态 / 句柄在每个用例前后清干净。"""
    monkeypatch.chdir(tmp_path)
    sr_host.on_process_stop()
    sr_host.bind_view(None)
    sr_host.bind_peer(None)
    sr_host.bind_host_turn(None)
    monkeypatch.setattr(sr_host, "_gate_class", None, raising=False)
    monkeypatch.setattr(sr_host, "_gate_warned", False, raising=False)
    try:
        yield tmp_path
    finally:
        sr_host.on_process_stop()
        sr_host.bind_view(None)
        sr_host.bind_peer(None)
        sr_host.bind_host_turn(None)


@pytest.fixture
def host():
    return sr_host


@pytest.fixture
def logs(caplog):
    caplog.set_level(logging.WARNING)
    return caplog


@pytest.fixture
def active(host, tmp_path, monkeypatch):
    """开启态：仓库根指向 ``tmp_path``，写入零抖动 ``params.yaml`` 后真实启动。"""
    monkeypatch.setattr(sr_host, "find_repo_root", lambda source: tmp_path)
    data_dir = tmp_path / "modsdata" / "sleep_rhythm"
    _write_params(data_dir, PARAMS)
    host.on_process_start()
    return SimpleNamespace(mod=host, root=tmp_path, data_dir=data_dir)


@pytest.fixture
def fresh(host, tmp_path, monkeypatch):
    """开启态（不预写 params）：验证 ``params.yaml`` 模板自生成。"""
    monkeypatch.setattr(sr_host, "find_repo_root", lambda source: tmp_path)
    host.on_process_start()
    return SimpleNamespace(mod=host, root=tmp_path, data_dir=tmp_path / "modsdata" / "sleep_rhythm")


def _warnings(caplog):
    return [record for record in caplog.records if record.levelno >= logging.WARNING]


def _messages(caplog) -> str:
    return "\n".join(record.getMessage() for record in _warnings(caplog))


# =========================================================================== ① 源码护栏


def _module_level_call_names(tree: ast.Module) -> set[str]:
    names: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        for sub in ast.walk(node):
            if not isinstance(sub, ast.Call):
                continue
            func = sub.func
            if isinstance(func, ast.Name):
                names.add(func.id)
            elif isinstance(func, ast.Attribute):
                names.add(func.attr)
    return names


def _docstring_constant_ids(tree: ast.AST) -> set:
    ids: set = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        body = getattr(node, "body", None)
        if not body:
            continue
        first = body[0]
        if (isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant)
                and isinstance(first.value.value, str)):
            ids.add(id(first.value))
    return ids


def test_host_entry_has_no_module_level_imports():
    """宿主入口模块级零 import（模块级零 IO / 零副作用）。"""
    tree = ast.parse((PACKAGE / "__init__.py").read_text(encoding="utf-8"))
    imports = [node for node in tree.body if isinstance(node, (ast.Import, ast.ImportFrom))]
    assert imports == [], "mods/sleep_rhythm/__init__.py 模块级不得 import 任何模块"


def test_host_entry_exposes_the_expected_hooks():
    for name in ("bind_view", "bind_peer", "bind_commands", "bind_rules", "bind_host_turn",
                 "gate_signal", "scheduled_jobs", "dynamic_blocks", "exposed_state", "on_event",
                 "on_process_start", "on_process_stop"):
        assert name in sr_host.__all__
        assert callable(getattr(sr_host, name))
    assert sr_host.MOD_NAME == "sleep_rhythm"
    assert sr_host.COMMAND_NAME == "/sleep"
    assert sr_host.GATE_SLEEPING == "sleeping"
    assert sr_host.PENDING_INBOX_KEY == "pending_inbox"


def test_sources_have_no_forbidden_tokens():
    files = sorted(PACKAGE.glob("*.py"))
    assert files, "mods/sleep_rhythm 下应存在源码"
    for path in files:
        text = path.read_text(encoding="utf-8")
        for token in _FORBIDDEN_SOURCE_TOKENS:
            assert token not in text, f"{path.name} 不得出现 {token}（零网络 / 零线程 / 零模型）"


def test_sources_have_no_module_level_io():
    for path in sorted(PACKAGE.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        hits = _module_level_call_names(tree) & _FORBIDDEN_MODULE_LEVEL_CALLS
        assert not hits, f"{path.name} 模块级不得执行 IO / 后台调用：{sorted(hits)}"


def test_sources_do_not_import_host_or_sibling_mods():
    for path in sorted(PACKAGE.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith(("app", "mods.")), \
                        f"{path.name} 不得 import {alias.name}"
            elif isinstance(node, ast.ImportFrom):
                module = node.module or ""
                assert not module.startswith(("app", "mods.")), \
                    f"{path.name} 不得 import {module}"
                if node.level:
                    assert node.level == 1 and module in _OWN_MODULES, \
                        f"{path.name} 相对 import 只能落在本包内：{module}"


def test_sources_never_touch_the_static_system_instruction():
    """除文档字符串外，源码里不得出现写静态头部 / 调 fast_worker / 自开主动通道的字面量。"""
    for path in sorted(PACKAGE.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        docstrings = _docstring_constant_ids(tree)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
                continue
            if id(node) in docstrings:
                continue
            for token in _DOCSTRING_ONLY_TOKENS:
                assert token not in node.value, f"{path.name} 不得出现 {token}"


def test_example_declaration_defaults_to_disabled():
    path = REPO_ROOT / "config" / "mods" / "sleep_rhythm.example.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert data["enabled"] is False
    assert data["module"] == "mods.sleep_rhythm"
    assert data["network"] is False


# =========================================================================== ② 默认关闭态


def test_disabled_state_hooks_are_silent_and_io_free(host, tmp_path, logs):
    """未激活（= 宿主默认关闭不加载）时：全部钩子安全默认值、零日志、零 IO。"""
    turn = _turn(BASE_TS)
    assert host.dynamic_blocks(turn) == ()
    assert host.gate_signal(turn) is None
    assert host.exposed_state() == {}
    assert host.scheduled_jobs() == ()
    assert host.on_event("on_woke_up", {"has_pending": True}) is None
    assert host._command("status") == "sleep_rhythm 未激活"
    assert host._command("") == "sleep_rhythm 未激活"
    assert _warnings(logs) == []
    assert list(tmp_path.iterdir()) == []


def test_on_process_start_without_repo_root_stays_inactive(host, monkeypatch, logs):
    """找不到仓库根 → 记 1 条脱敏 WARNING 并保持未激活，不抛异常。"""
    monkeypatch.setattr(sr_host, "find_repo_root", lambda source: None)
    host.on_process_start()
    assert host.exposed_state() == {}
    assert host.scheduled_jobs() == ()
    assert host.dynamic_blocks(_turn(BASE_TS)) == ()
    assert host.gate_signal(_turn(BASE_TS)) is None
    assert "repository root not found" in _messages(logs)


def test_on_process_stop_releases_everything(active, host):
    assert host.exposed_state() != {}
    assert host.scheduled_jobs() != ()
    host.on_process_stop()
    assert host.exposed_state() == {}
    assert host.scheduled_jobs() == ()
    assert host.dynamic_blocks(_turn(BASE_TS)) == ()
    assert host.gate_signal(_turn(BASE_TS)) is None


def test_find_repo_root_locates_the_real_repository():
    """仓库根发现只做只读探测（不写任何文件）。"""
    root = sr_host.find_repo_root(Path(sr_host.__file__))
    assert root is not None
    assert (root / "ARCHITECTURE.md").is_file()
    assert (root / "config.example.yaml").is_file()


# =========================================================================== ③ params.yaml


def test_on_process_start_generates_params_template(fresh):
    """开启态启动即自生成 ``modsdata/sleep_rhythm/params.yaml`` 模板。"""
    params_path = fresh.data_dir / "params.yaml"
    assert params_path.exists()
    assert yaml.safe_load(params_path.read_text(encoding="utf-8")) == asdict(sr_params.DEFAULTS)
    assert fresh.mod.exposed_state() != {}


def test_load_params_writes_template_when_missing(tmp_path):
    path = tmp_path / "params.yaml"
    assert sr_params.load_params(path) == sr_params.DEFAULTS
    assert path.exists()
    assert yaml.safe_load(path.read_text(encoding="utf-8")) == asdict(sr_params.DEFAULTS)


def test_load_params_accepts_valid_overrides(tmp_path):
    path = tmp_path / "params.yaml"
    path.write_text(
        'workday_bedtime: "23:00"\n'
        'weekend_bedtime: "0:30"\n'
        "cooldown_minutes: 15\n"
        "late_compensation_ratio: 0.25\n"
        "enable_catchup: false\n",
        encoding="utf-8",
    )
    result = sr_params.load_params(path)
    assert result.workday_bedtime == "23:00"
    assert result.weekend_bedtime == "00:30"
    assert result.cooldown_minutes == 15
    assert result.late_compensation_ratio == 0.25
    assert result.enable_catchup is False


def test_load_params_falls_back_per_key_and_warns(tmp_path, caplog):
    caplog.set_level(logging.WARNING)
    path = tmp_path / "params.yaml"
    path.write_text(
        'workday_bedtime: "25:00"\n'
        "cooldown_minutes: true\n"
        "bedtime_jitter_minutes: -5\n"
        "enable_catchup: 1\n"
        "late_compensation_ratio: 2.0\n"
        "max_pending_messages: 0\n"
        "unknown_key: 1\n",
        encoding="utf-8",
    )
    assert sr_params.load_params(path) == sr_params.DEFAULTS
    messages = _messages(caplog)
    assert "unknown_key" in messages
    for key in ("workday_bedtime", "cooldown_minutes", "bedtime_jitter_minutes",
                "enable_catchup", "late_compensation_ratio", "max_pending_messages"):
        assert key in messages


def test_load_params_keeps_corrupted_file_and_uses_defaults(tmp_path, caplog):
    caplog.set_level(logging.WARNING)
    path = tmp_path / "params.yaml"
    path.write_text("- 1\n- 2\n", encoding="utf-8")
    assert sr_params.load_params(path) == sr_params.DEFAULTS
    assert path.read_text(encoding="utf-8") == "- 1\n- 2\n"
    assert "params.yaml" in _messages(caplog)


def test_parse_clock_is_strict():
    assert sr_params.parse_clock("23:30") == (23, 30)
    assert sr_params.parse_clock("0:30") == (0, 30)
    assert sr_params.parse_clock("24:00") is None
    assert sr_params.parse_clock("23:60") is None
    assert sr_params.parse_clock("2330") is None
    assert sr_params.parse_clock(None) is None
    assert sr_params.clock_minutes("23:30", "00:00") == 23 * 60 + 30
    assert sr_params.clock_minutes("bogus", "01:00") == 60


# =========================================================================== ④ state.json


def test_state_round_trip(tmp_path):
    path = tmp_path / "state.json"
    original = sr_state.State(
        state="SLEEPING", state_since=100.0, cycle_id="2026-03-11",
        planned_bedtime=200.0, planned_wake=300.0, last_night_late_minutes=30,
        compensation_minutes=15, pending_count=4, sampled_at=150.0,
    )
    assert sr_state.save_state(path, original) is True
    assert sr_state.load_state(path) == original


def test_load_state_missing_file_returns_defaults(tmp_path):
    assert sr_state.load_state(tmp_path / "state.json") == sr_state.DEFAULT_STATE
    assert not (tmp_path / "state.json").exists()


def test_load_state_keeps_corrupted_file(tmp_path, caplog):
    caplog.set_level(logging.WARNING)
    path = tmp_path / "state.json"
    path.write_text("{not json", encoding="utf-8")
    assert sr_state.load_state(path) == sr_state.DEFAULT_STATE
    assert path.read_text(encoding="utf-8") == "{not json"
    assert _warnings(caplog)


def test_load_state_drops_invalid_fields(tmp_path):
    path = tmp_path / "state.json"
    path.write_text(json.dumps({
        "state": "NAPPING", "cycle_id": "2026-03-11",
        "planned_bedtime": 200.0, "planned_wake": 300.0,
        "pending_count": -3, "extra": 1,
    }), encoding="utf-8")
    loaded = sr_state.load_state(path)
    assert loaded.state == "AWAKE"
    assert loaded.cycle_id == "2026-03-11"
    assert loaded.planned_bedtime == 200.0
    assert loaded.pending_count == 0


def test_restart_does_not_resample_the_plan(active, host):
    """state.json 持久化后重启：本周期计划沿用，不重抽。"""
    assert host.gate_signal(_turn(BASE_TS)) is None
    plan = sr_host._plan
    assert plan is not None
    assert plan.planned_bedtime == WORKDAY_PLAN.planned_bedtime
    assert plan.planned_wake == WORKDAY_PLAN.planned_wake
    assert plan.cycle_id == "2026-03-11"

    host.on_process_stop()
    host.on_process_start()
    assert host.gate_signal(_turn(BASE_TS)) is None
    assert sr_host._plan.planned_bedtime == plan.planned_bedtime
    assert sr_host._plan.planned_wake == plan.planned_wake
    assert sr_host._state.cycle_id == "2026-03-11"
    saved = json.loads((active.data_dir / "state.json").read_text(encoding="utf-8"))
    assert saved["planned_bedtime"] == plan.planned_bedtime


def test_restart_restores_the_plan_before_any_tick(active, host):
    """重启后**不跑 tick** 也必须能从 state.json 重建计划（否则 status / exposed_state 误报「尚未采样」）。"""
    assert host.gate_signal(_turn(BASE_TS)) is None
    plan = sr_host._plan
    assert plan is not None

    host.on_process_stop()
    host.on_process_start()

    assert sr_host._plan is not None, "重启后应立即用已持久化状态重建本周期计划"
    assert sr_host._plan.cycle_id == plan.cycle_id
    assert sr_host._plan.planned_bedtime == plan.planned_bedtime
    assert sr_host._plan.planned_wake == plan.planned_wake
    assert sr_host._plan.rest_day == plan.rest_day

    text = host._command("status")
    assert "本周期计划：尚未采样" not in text
    assert f"周期 {plan.cycle_id}" in text

    state = host.exposed_state()
    assert state["rest_day"] == plan.rest_day
    assert state["hard_limit"] == plan.hard_limit
    assert state["wind_down_start"] == plan.wind_down_start


# =========================================================================== ⑤ 弹性作息底座


def test_workday_and_weekend_baselines():
    workday = sr_schedule.sample_plan(BASE, PARAMS, rest_day=False, late_minutes=0)
    weekend = sr_schedule.sample_plan(BASE, PARAMS, rest_day=True, late_minutes=0)
    assert workday.rest_day is False
    assert weekend.rest_day is True
    assert datetime.fromtimestamp(workday.planned_bedtime) == datetime(2026, 3, 11, 23, 30)
    assert datetime.fromtimestamp(workday.planned_wake) == datetime(2026, 3, 12, 7, 0)
    assert datetime.fromtimestamp(weekend.planned_bedtime) == datetime(2026, 3, 12, 0, 30)
    assert datetime.fromtimestamp(weekend.planned_wake) == datetime(2026, 3, 12, 9, 0)


def test_plan_windows_are_derived_from_the_bedtime():
    assert datetime.fromtimestamp(WORKDAY_PLAN.wind_down_start) == datetime(2026, 3, 11, 22, 45)
    assert datetime.fromtimestamp(WORKDAY_PLAN.hard_limit) == datetime(2026, 3, 12, 0, 30)
    assert datetime.fromtimestamp(WORKDAY_PLAN.hard_limit_warning) == datetime(2026, 3, 12, 0, 18)
    assert WORKDAY_PLAN.planned_wake > WORKDAY_PLAN.hard_limit


def test_jitter_shifts_bedtime_and_wake_within_bounds():
    params = _params(bedtime_jitter_minutes=25, wake_jitter_minutes=20)
    late = sr_schedule.sample_plan(BASE, params, rest_day=False, late_minutes=0, rng=_FixedRng(25))
    early = sr_schedule.sample_plan(BASE, params, rest_day=False, late_minutes=0, rng=_FixedRng(-25))
    assert datetime.fromtimestamp(late.planned_bedtime) == datetime(2026, 3, 11, 23, 55)
    assert datetime.fromtimestamp(early.planned_bedtime) == datetime(2026, 3, 11, 23, 5)
    assert datetime.fromtimestamp(late.planned_wake) == datetime(2026, 3, 12, 7, 20)
    assert datetime.fromtimestamp(early.planned_wake) == datetime(2026, 3, 12, 6, 40)


def test_jitter_stays_inside_the_declared_amplitude():
    params = _params(bedtime_jitter_minutes=25, wake_jitter_minutes=20)
    rng = random.Random(20260311)
    base_bed = datetime(2026, 3, 11, 23, 30)
    base_wake = datetime(2026, 3, 12, 7, 0)
    for _ in range(50):
        plan = sr_schedule.sample_plan(BASE, params, rest_day=False, late_minutes=0, rng=rng)
        bed = datetime.fromtimestamp(plan.planned_bedtime)
        wake = datetime.fromtimestamp(plan.planned_wake)
        assert abs((bed - base_bed).total_seconds()) <= 25 * 60
        assert abs((wake - base_wake).total_seconds()) <= 20 * 60


def test_zero_jitter_never_touches_the_random_source():
    rng = _FixedRng(999)
    sr_schedule.sample_plan(BASE, PARAMS, rest_day=False, late_minutes=0, rng=rng)
    assert rng.calls == 0


def test_late_compensation_is_capped_and_single_shot():
    assert sr_schedule.late_compensation_minutes(0, PARAMS) == 0
    assert sr_schedule.late_compensation_minutes(-30, PARAMS) == 0
    assert sr_schedule.late_compensation_minutes("90", PARAMS) == 0
    assert sr_schedule.late_compensation_minutes(90, PARAMS) == 45
    assert sr_schedule.late_compensation_minutes(240, PARAMS) == 60  # 命中上限
    plan = sr_schedule.sample_plan(BASE, PARAMS, rest_day=False, late_minutes=90)
    assert plan.compensation_minutes == 45
    assert datetime.fromtimestamp(plan.planned_wake) == datetime(2026, 3, 12, 7, 45)


def test_late_compensation_does_not_snowball_across_cycles():
    seed = sr_state.State(last_night_late_minutes=90)
    first = sr_engine.advance(seed, PARAMS, BASE, last_message_at=None, pending_count=0)
    assert first.resampled is True
    assert first.plan.compensation_minutes == 45
    assert first.state.last_night_late_minutes == 0  # adopt_plan 清零，只算单次

    next_evening = datetime(2026, 3, 12, 21, 0)
    second = sr_engine.advance(first.state, PARAMS, next_evening, last_message_at=None, pending_count=0)
    assert second.resampled is True
    assert second.plan.compensation_minutes == 0


def test_late_offset_never_goes_negative():
    assert sr_schedule.late_offset_minutes(WORKDAY_PLAN.planned_bedtime + 3600,
                                           WORKDAY_PLAN.planned_bedtime) == 60
    assert sr_schedule.late_offset_minutes(WORKDAY_PLAN.planned_bedtime - 3600,
                                           WORKDAY_PLAN.planned_bedtime) == 0
    assert sr_schedule.late_offset_minutes("x", "y") == 0


def test_rest_day_falls_back_to_weekday_without_calendar():
    assert sr_schedule.is_rest_day(BASE) is False                       # 2026-03-11 周三
    assert sr_schedule.is_rest_day(datetime(2026, 3, 14, 21, 0)) is True  # 周六
    assert sr_schedule.is_rest_day(BASE, None) is False
    assert sr_schedule.is_rest_day(BASE, {}) is False
    assert sr_schedule.is_rest_day(BASE, {"is_rest_day": "yes"}) is False


def test_calendar_state_drives_the_baseline():
    holiday = datetime(2026, 10, 1, 21, 0)   # 周四，法定节假日
    makeup = datetime(2026, 2, 28, 21, 0)    # 周六，调休补班
    assert sr_schedule.is_rest_day(holiday, {"date": "2026-10-01", "is_rest_day": True}) is True
    assert sr_schedule.is_rest_day(holiday, {"date": "2026-10-01", "day_kind": "holiday"}) is True
    assert sr_schedule.is_rest_day(makeup, {"date": "2026-02-28", "day_kind": "makeup_workday"}) is False
    # 日历状态日期与本周期锚点不一致（陈旧快照）→ 不采信，回退周六日
    assert sr_schedule.is_rest_day(holiday, {"date": "2026-09-30", "is_rest_day": True}) is False
    plan = sr_schedule.sample_plan(holiday, PARAMS,
                                   calendar_state={"date": "2026-10-01", "is_rest_day": True})
    assert plan.rest_day is True
    assert datetime.fromtimestamp(plan.planned_bedtime) == datetime(2026, 10, 2, 0, 30)


def test_cycle_anchor_keeps_the_night_in_one_cycle():
    assert sr_schedule.cycle_id(datetime(2026, 3, 11, 23, 30)) == "2026-03-11"
    assert sr_schedule.cycle_id(datetime(2026, 3, 12, 2, 0)) == "2026-03-11"
    assert sr_schedule.cycle_id(datetime(2026, 3, 12, 12, 0)) == "2026-03-12"


def test_describe_plan_is_objective_text():
    text = sr_schedule.describe_plan(WORKDAY_PLAN)
    assert "工作日基准" in text
    assert "计划入睡" in text
    assert "最晚离线" in text
    assert "计划起床" in text


# =========================================================================== ⑥ 词表


def test_vocabulary_farewell_and_substance():
    assert sr_vocab.is_farewell("晚安") is True
    assert sr_vocab.is_farewell("今天吃什么") is False
    assert sr_vocab.is_farewell(None) is False
    assert sr_vocab.bilateral_farewell("晚安", "好梦") is True
    assert sr_vocab.bilateral_farewell("晚安", "嗯") is False
    assert sr_vocab.bilateral_farewell("嗯", "晚安") is False
    assert sr_vocab.is_farewell_echo("晚安") is True
    assert sr_vocab.has_substance("晚安") is False
    assert sr_vocab.has_substance("明天记得带伞") is True
    long_text = "晚安" + "啊" * sr_vocab.ECHO_MAX_CHARS
    assert len(long_text) > sr_vocab.ECHO_MAX_CHARS
    assert sr_vocab.is_farewell_echo(long_text) is False
    assert sr_vocab.has_substance(long_text) is True
    assert sr_vocab.pending_has_substance(["晚安", "好梦"]) is False
    assert sr_vocab.pending_has_substance([long_text]) is True
    assert sr_vocab.pending_has_substance("晚安") is False
    assert sr_vocab.mentions_sleep("昨晚失眠了") is True
    assert sr_vocab.mentions_sleep("今天天气不错") is False


def test_rule_keywords_are_plain_literals():
    assert sr_vocab.RULE_ID
    assert sr_vocab.CARRY_TURNS >= 0
    assert sr_vocab.RULE_KEYWORDS
    assert all(word and not any(char.isspace() for char in word) for word in sr_vocab.RULE_KEYWORDS)
    assert len(set(sr_vocab.RULE_KEYWORDS)) == len(sr_vocab.RULE_KEYWORDS)


# =========================================================================== ⑦ 四态流转（纯函数层）


def _state_with(name: str, plan, since: float) -> sr_state.State:
    return sr_state.State(state=name, state_since=since, cycle_id=plan.cycle_id,
                          planned_bedtime=plan.planned_bedtime, planned_wake=plan.planned_wake,
                          compensation_minutes=plan.compensation_minutes)


def test_advance_without_state_starts_from_defaults():
    decision = sr_engine.advance(None, PARAMS, BASE, last_message_at=None)
    assert decision.resampled is True
    assert decision.state.state == sr_engine.WINDING_DOWN


def test_advance_returns_a_safe_decision_when_parameters_are_broken():
    decision = sr_engine.advance(sr_state.DEFAULT_STATE, object(), BASE)
    assert decision.state is sr_state.DEFAULT_STATE
    assert decision.events == ()
    assert decision.request_catchup is False
    assert decision.gate is None


def test_full_cycle_from_awake_to_waking_up_to_awake():
    """睡前收敛 → 硬上限离线 → 严格不破窗 → 到点补课 → 补课完成转 AWAKE。"""
    first = sr_engine.advance(sr_state.DEFAULT_STATE, PARAMS, BASE,
                              last_message_at=_ts(BASE) - 60, pending_count=0)
    assert first.resampled is True
    assert first.state.state == sr_engine.WINDING_DOWN
    assert [name for name, _ in first.events] == [sr_engine.EVENT_ENTERING_WINDING_DOWN]
    assert first.gate is None
    assert first.request_catchup is False
    assert first.prompt_block.strip()

    hard_limit = datetime.fromtimestamp(first.plan.hard_limit)
    second = sr_engine.advance(first.state, PARAMS, hard_limit,
                               last_message_at=_ts(hard_limit) - 5,
                               clinginess=1.0, pending_count=0)
    assert second.resampled is False
    assert second.state.state == sr_engine.SLEEPING
    assert second.gate == sr_engine.GATE_SLEEPING
    assert second.request_catchup is False
    name, payload = second.events[0]
    assert name == sr_engine.EVENT_ENTERING_SLEEP
    assert payload["reason"] == sr_engine.REASON_HARD_LIMIT
    assert payload["late_minutes"] == 60
    assert payload["bilateral_farewell"] is False
    assert payload["suppress_goodnight"] is False

    night = datetime(2026, 3, 12, 2, 0)
    third = sr_engine.advance(second.state, PARAMS, night,
                              last_message_at=_ts(night) - 30, pending_count=7)
    assert third.state.state == sr_engine.SLEEPING
    assert third.events == ()
    assert third.request_catchup is False
    assert third.gate == sr_engine.GATE_SLEEPING
    assert third.changed is False
    assert third.state.pending_count == 7

    wake = datetime.fromtimestamp(second.plan.planned_wake) + timedelta(seconds=1)
    fourth = sr_engine.advance(third.state, PARAMS, wake, pending_count=7)
    assert fourth.state.state == sr_engine.WAKING_UP
    assert fourth.request_catchup is True
    assert fourth.gate is None
    name, payload = fourth.events[0]
    assert name == sr_engine.EVENT_WOKE_UP
    assert payload["has_pending"] is True
    assert payload["pending_count"] == 7
    assert payload["defer_proactive"] is True

    final = sr_engine.finish_catchup(fourth.state, wake + timedelta(seconds=30), pending_count=0)
    assert final.state == sr_engine.AWAKE
    assert final.pending_count == 0


def test_empty_window_goes_straight_to_sleep():
    """空窗直入睡眠：刚进睡前窗口就已满足冷却，不硬撑等待。"""
    moment = datetime.fromtimestamp(WORKDAY_PLAN.wind_down_start) + timedelta(minutes=5)
    decision = sr_engine.advance(sr_state.DEFAULT_STATE, PARAMS, moment,
                                 last_message_at=_ts(moment) - 3600, pending_count=0)
    assert decision.state.state == sr_engine.SLEEPING
    assert decision.events[0][1]["reason"] == sr_engine.REASON_IDLE
    assert decision.gate == sr_engine.GATE_SLEEPING


def test_hot_chat_cooldown_keeps_the_conversation_alive():
    moment = datetime.fromtimestamp(WORKDAY_PLAN.wind_down_start) + timedelta(minutes=5)
    decision = sr_engine.advance(sr_state.DEFAULT_STATE, PARAMS, moment,
                                 last_message_at=_ts(moment) - 60, pending_count=0)
    assert decision.state.state == sr_engine.WINDING_DOWN
    assert decision.gate is None


def test_unknown_last_message_never_cuts_a_live_conversation():
    """拿不到可信的上次对话时间 → 绝不提前离线，由最晚硬上限兜底。"""
    moment = datetime.fromtimestamp(WORKDAY_PLAN.wind_down_start) + timedelta(minutes=5)
    decision = sr_engine.advance(sr_state.DEFAULT_STATE, PARAMS, moment,
                                 last_message_at=None, pending_count=0)
    assert decision.state.state == sr_engine.WINDING_DOWN


def test_waking_up_without_backlog_goes_straight_to_awake():
    sleeping = _state_with(sr_engine.SLEEPING, WORKDAY_PLAN, _ts(BASE))
    wake = datetime.fromtimestamp(WORKDAY_PLAN.planned_wake) + timedelta(seconds=1)
    decision = sr_engine.advance(sleeping, PARAMS, wake, pending_count=0)
    assert decision.state.state == sr_engine.AWAKE
    assert decision.request_catchup is False
    payload = decision.events[0][1]
    assert payload["has_pending"] is False
    assert payload["defer_proactive"] is False


def test_catchup_can_be_switched_off():
    sleeping = _state_with(sr_engine.SLEEPING, WORKDAY_PLAN, _ts(BASE))
    wake = datetime.fromtimestamp(WORKDAY_PLAN.planned_wake) + timedelta(seconds=1)
    decision = sr_engine.advance(sleeping, _params(enable_catchup=False), wake, pending_count=5)
    assert decision.state.state == sr_engine.AWAKE
    assert decision.request_catchup is False
    assert decision.events[0][1]["has_pending"] is True


def test_waking_up_falls_back_to_awake_when_receipt_never_arrives():
    since = _ts(datetime(2026, 3, 12, 7, 0, 1))
    waking = sr_state.State(state=sr_engine.WAKING_UP, state_since=since,
                            cycle_id=WORKDAY_PLAN.cycle_id,
                            planned_bedtime=WORKDAY_PLAN.planned_bedtime,
                            planned_wake=WORKDAY_PLAN.planned_wake, pending_count=3)
    later = datetime.fromtimestamp(since) + timedelta(seconds=sr_engine.CATCHUP_STALE_SECONDS + 1)
    decision = sr_engine.advance(waking, PARAMS, later, pending_count=3)
    assert decision.state.state == sr_engine.AWAKE
    assert decision.request_catchup is False
    assert decision.events == ()


def test_finish_catchup_leaves_other_states_untouched():
    awake = _state_with(sr_engine.AWAKE, WORKDAY_PLAN, _ts(BASE))
    assert sr_engine.finish_catchup(awake, BASE_TS) is awake


def test_gate_only_reports_objective_sleeping_state():
    assert sr_engine.gate_state(sr_engine.SLEEPING) == "sleeping"
    for name in (sr_engine.AWAKE, sr_engine.WINDING_DOWN, sr_engine.WAKING_UP):
        assert sr_engine.gate_state(name) is None
    assert sr_engine.gate_state("NAPPING") is None


def test_coerce_pending_count_is_defensive():
    assert sr_engine.coerce_pending_count(3) == 3
    assert sr_engine.coerce_pending_count(-1) == 0
    assert sr_engine.coerce_pending_count(True) == 0
    assert sr_engine.coerce_pending_count([1, 2]) == 2
    assert sr_engine.coerce_pending_count({"count": 4}) == 4
    assert sr_engine.coerce_pending_count("x", 5) == 5


def test_dynamic_block_only_speaks_during_winding_down():
    text = sr_engine.dynamic_block(sr_engine.WINDING_DOWN, WORKDAY_PLAN, BASE_TS)
    assert "睡前过渡" in text
    assert "不得编造" in text
    assert sr_engine.dynamic_block(sr_engine.AWAKE, WORKDAY_PLAN, BASE_TS) == ""
    assert sr_engine.dynamic_block(sr_engine.SLEEPING, WORKDAY_PLAN, BASE_TS) == ""
    assert sr_engine.dynamic_block(sr_engine.WINDING_DOWN, None, BASE_TS) == ""


def test_hard_limit_warning_is_announced_before_the_limit():
    near = sr_engine.dynamic_block(sr_engine.WINDING_DOWN, WORKDAY_PLAN,
                                   WORKDAY_PLAN.hard_limit_warning + 1)
    quiet = sr_engine.dynamic_block(sr_engine.WINDING_DOWN, WORKDAY_PLAN,
                                    WORKDAY_PLAN.hard_limit_warning - 60)
    assert "已接近最晚离线时间" in near
    assert "已接近最晚离线时间" not in quiet
    assert "不主动开启需要长篇展开的新话题" in quiet


def test_bridge_block_gives_one_objective_time_anchor():
    last = WORKDAY_PLAN.hard_limit - 1800
    now = WORKDAY_PLAN.planned_wake + 3600
    text = sr_engine.bridge_block(now, WORKDAY_PLAN, last, pending_count=0, already_bridged=False)
    assert "距离上次对话已过去" in text
    assert "不得编造" in text
    assert sr_engine.bridge_block(now, WORKDAY_PLAN, last, pending_count=2) == ""
    assert sr_engine.bridge_block(now, WORKDAY_PLAN, last, pending_count=0, already_bridged=True) == ""
    assert sr_engine.bridge_block(now, WORKDAY_PLAN, None) == ""
    assert sr_engine.bridge_block(now, None, last) == ""


def test_exposed_state_is_plain_json():
    state = _state_with(sr_engine.SLEEPING, WORKDAY_PLAN, _ts(BASE))
    payload = sr_engine.exposed(state, WORKDAY_PLAN, pending_count=2)
    assert json.loads(json.dumps(payload)) == payload
    assert payload["state"] == sr_engine.SLEEPING
    assert payload["cycle_id"] == "2026-03-11"
    assert payload["rest_day"] is False
    assert payload["pending_count"] == 2
    assert payload["has_pending"] is True


def test_status_text_is_objective():
    state = _state_with(sr_engine.SLEEPING, WORKDAY_PLAN, _ts(BASE))
    text = sr_engine.status_text(state, WORKDAY_PLAN, BASE_TS)
    assert "当前状态：SLEEPING" in text
    assert "周期 2026-03-11" in text
    assert "计划入睡" in text
    assert sr_engine.status_text(state, None, BASE_TS).count("本周期计划：尚未采样") == 1


# =========================================================================== ⑧ 冲突裁决三条


def test_ruling_1_hard_limit_beats_clinginess():
    assert sr_engine.effective_cooldown_minutes(PARAMS) == 20
    assert sr_engine.effective_cooldown_minutes(PARAMS, clinginess=0.0) == 10
    assert sr_engine.effective_cooldown_minutes(PARAMS, clinginess=1.0) == 30
    assert sr_engine.effective_cooldown_minutes(PARAMS, clinginess=2.0) == 20
    assert sr_engine.effective_cooldown_minutes(PARAMS, bilateral_farewell=True) == 3

    winding = _state_with(sr_engine.WINDING_DOWN, WORKDAY_PLAN, _ts(BASE))
    at_limit = datetime.fromtimestamp(WORKDAY_PLAN.hard_limit)
    decision = sr_engine.advance(winding, PARAMS, at_limit,
                                 last_message_at=_ts(at_limit) - 5, clinginess=1.0)
    assert decision.state.state == sr_engine.SLEEPING
    assert decision.events[0][1]["reason"] == sr_engine.REASON_HARD_LIMIT

    before = at_limit - timedelta(seconds=60)
    still = sr_engine.advance(winding, PARAMS, before,
                              last_message_at=_ts(before) - 5, clinginess=1.0)
    assert still.state.state == sr_engine.WINDING_DOWN
    assert still.events == ()


def test_ruling_2_catchup_outranks_proactive_greeting():
    sleeping = _state_with(sr_engine.SLEEPING, WORKDAY_PLAN, _ts(BASE))
    wake = datetime.fromtimestamp(WORKDAY_PLAN.planned_wake) + timedelta(seconds=1)
    decision = sr_engine.advance(sleeping, PARAMS, wake, pending_count=3)
    payload = decision.events[0][1]
    assert decision.request_catchup is True
    assert payload["has_pending"] is True
    assert payload["defer_proactive"] is True


def test_ruling_3_bilateral_farewell_suppresses_the_goodnight():
    awake = _state_with(sr_engine.AWAKE, WORKDAY_PLAN, _ts(BASE))
    moment = datetime.fromtimestamp(WORKDAY_PLAN.wind_down_start) + timedelta(minutes=5)
    farewell = sr_engine.advance(awake, PARAMS, moment,
                                 last_message_at=_ts(moment) - 4 * 60,
                                 bilateral_farewell=True, pending_count=0)
    assert farewell.state.state == sr_engine.SLEEPING
    payload = farewell.events[0][1]
    assert payload["reason"] == sr_engine.REASON_FAREWELL
    assert payload["bilateral_farewell"] is True
    assert payload["suppress_goodnight"] is True

    quiet = sr_engine.advance(awake, PARAMS, moment,
                              last_message_at=_ts(moment) - 4 * 60,
                              bilateral_farewell=False, pending_count=0)
    assert quiet.state.state == sr_engine.WINDING_DOWN


# =========================================================================== ⑨ 开启态：只进动态区 / 闸门客观状态


def test_active_winding_down_injects_only_dynamic_blocks(active, host, logs):
    blocks = host.dynamic_blocks(_turn(BASE_TS))
    assert isinstance(blocks, tuple)
    assert len(blocks) == 1
    assert isinstance(blocks[0], str) and blocks[0].strip()
    assert "睡前过渡" in blocks[0]
    assert host.exposed_state()["state"] == sr_engine.WINDING_DOWN
    assert _warnings(logs) == []


def test_active_ordinary_awake_hour_injects_nothing(active, host, logs):
    """白天在线时段零注入、零日志（不打卡式打扰）。"""
    noon = datetime(2026, 3, 12, 15, 0)
    assert host.dynamic_blocks(_turn(_ts(noon))) == ()
    assert _warnings(logs) == []


def test_active_gate_reports_objective_sleeping_state(active, host):
    from app import mod_host as app_host

    assert host.gate_signal(_turn(BASE_TS)) is None
    plan = sr_host._plan
    assert plan is not None
    signal = host.gate_signal(_turn(plan.hard_limit))
    assert isinstance(signal, app_host.GateSignal)
    assert signal.state == sr_host.GATE_SLEEPING
    # hard_limit 晚睡触发次日即时熬夜补偿：wake_at 对齐顺延后的计划起床点
    assert signal.wake_at == int(sr_host._plan.planned_wake)
    assert signal.wake_at > int(plan.planned_wake)


def test_sleeping_state_is_not_broken_by_ordinary_messages(active, host):
    host.gate_signal(_turn(BASE_TS))
    assert host.gate_signal(_turn(WORKDAY_PLAN.hard_limit)) is not None
    for offset in (600, 1800, 3600):
        signal = host.gate_signal(_turn(WORKDAY_PLAN.hard_limit + offset))
        assert signal is not None and signal.state == sr_host.GATE_SLEEPING
        assert host.exposed_state()["state"] == sr_engine.SLEEPING
    assert host.dynamic_blocks(_turn(WORKDAY_PLAN.hard_limit + 3600)) == ()


def test_admin_command_is_the_only_way_out_of_sleeping(active, host):
    host.gate_signal(_turn(BASE_TS))
    host.gate_signal(_turn(WORKDAY_PLAN.hard_limit))
    assert host.exposed_state()["state"] == sr_engine.SLEEPING
    text = host._command("wake")
    assert "AWAKE" in text
    assert host.exposed_state()["state"] == sr_engine.AWAKE


# =========================================================================== ⑩ 到点补课 / 事件广播 / 状态暴露


def _reach_sleeping(host):
    host.gate_signal(_turn(BASE_TS))
    assert host.gate_signal(_turn(WORKDAY_PLAN.hard_limit)) is not None
    assert host.exposed_state()["state"] == sr_engine.SLEEPING


def test_wake_up_requests_catchup_and_finishes_into_awake(active, host):
    view = _FakeView(rows=(_row("user", "今天项目上线了吗", ts=BASE_TS - 60, msg_id=7),), watermark=7)
    handle = _FakeHostTurn()
    host.bind_view(view)
    host.bind_host_turn(handle)
    _reach_sleeping(host)

    host.gate_signal(_turn(sr_host._plan.planned_wake + 1))
    assert handle.calls == 1
    assert host.exposed_state()["state"] == sr_engine.WAKING_UP

    host._poll_catchup()
    assert host.exposed_state()["state"] == sr_engine.AWAKE
    saved = json.loads((active.data_dir / "state.json").read_text(encoding="utf-8"))
    assert saved["state"] == "AWAKE"


def test_wake_up_without_host_handle_degrades_silently(active, host, logs):
    view = _FakeView(rows=(_row("user", "今天项目上线了吗", ts=BASE_TS - 60, msg_id=7),), watermark=7)
    host.bind_view(view)
    _reach_sleeping(host)

    host.gate_signal(_turn(sr_host._plan.planned_wake + 1))
    assert host.exposed_state()["state"] == sr_engine.WAKING_UP
    assert sr_host._catchup_future is None
    assert _warnings(logs) == []


def test_pure_farewell_echo_backlog_does_not_trigger_catchup(active, host):
    view = _FakeView(rows=(_row("user", "晚安", ts=BASE_TS - 60, msg_id=7),), watermark=7)
    handle = _FakeHostTurn()
    host.bind_view(view)
    host.bind_host_turn(handle)
    _reach_sleeping(host)

    assert host.gate_signal(_turn(sr_host._plan.planned_wake + 1)) is None
    assert handle.calls == 0
    assert host.exposed_state()["state"] == sr_engine.AWAKE


def test_pending_is_capped_by_the_safety_limit(active, host):
    rows = tuple(_row("user", f"留言{i}", ts=BASE_TS - 60, msg_id=i) for i in range(1, 4))
    host.bind_view(_FakeView(rows=rows, watermark=1))
    assert sr_host._pending(rows, _params(max_pending_messages=2)) == 2
    assert sr_host._pending(rows, PARAMS) == 3


def test_pending_watermark_zero_means_no_backlog(active, host):
    rows = (_row("user", "今天项目上线了吗", ts=BASE_TS - 60, msg_id=7),)
    host.bind_view(_FakeView(rows=rows, watermark=0))
    assert sr_host._pending(rows, PARAMS) == 0


def test_events_are_broadcast_to_subscribers(active, host):
    peer = _FakePeer()
    host.bind_peer(peer)
    host.gate_signal(_turn(BASE_TS))
    host.gate_signal(_turn(WORKDAY_PLAN.hard_limit))
    host.gate_signal(_turn(sr_host._plan.planned_wake + 1))
    names = [name for name, _ in peer.events]
    assert sr_engine.EVENT_ENTERING_WINDING_DOWN in names
    assert sr_engine.EVENT_ENTERING_SLEEP in names
    assert sr_engine.EVENT_WOKE_UP in names
    for _, payload in peer.events:
        assert isinstance(payload, dict)
        assert json.loads(json.dumps(payload)) == payload


def test_events_degrade_silently_without_subscribers(active, host, logs):
    host.bind_peer(None)
    host.gate_signal(_turn(BASE_TS))
    assert host.exposed_state()["state"] == sr_engine.WINDING_DOWN
    assert _warnings(logs) == []


def test_publish_failure_is_isolated(active, host, logs):
    host.bind_peer(_FakePeer(publish_error=RuntimeError("boom")))
    host.gate_signal(_turn(BASE_TS))
    assert host.exposed_state()["state"] == sr_engine.WINDING_DOWN
    assert "event publish failed" in _messages(logs)


def test_bilateral_farewell_is_read_from_both_sides(active, host):
    both = (_row("user", "晚安", ts=BASE_TS - 30, msg_id=1),
            _row("assistant", "晚安，好梦", ts=BASE_TS - 10, msg_id=2))
    one_side = (_row("user", "晚安", ts=BASE_TS - 30, msg_id=1),
                _row("assistant", "嗯", ts=BASE_TS - 10, msg_id=2))
    assert sr_host._bilateral_farewell(both) is True
    assert sr_host._bilateral_farewell(one_side) is False
    assert sr_host._bilateral_farewell(()) is False


def test_exposed_state_is_plain_json_when_active(active, host):
    host.gate_signal(_turn(BASE_TS))
    state = host.exposed_state()
    assert json.loads(json.dumps(state)) == state
    assert state["state"] == sr_engine.WINDING_DOWN
    assert state["cycle_id"] == "2026-03-11"
    assert state["rest_day"] is False
    assert state["has_pending"] is False
    assert isinstance(state["pending_count"], int)


def test_scheduled_jobs_expose_a_single_local_tick(active, host):
    jobs = host.scheduled_jobs()
    assert len(jobs) == 1
    interval, tick = jobs[0]
    assert interval == 60.0
    assert callable(tick)
    tick()  # 纯本地推进，不抛异常、不联网、不调模型


def test_on_event_is_a_silent_noop(active, host, logs):
    assert host.on_event("on_woke_up", {"has_pending": True}) is None
    assert host.on_event(None, None) is None
    assert _warnings(logs) == []


# =========================================================================== ⑪ 管理员 /sleep


def test_bind_commands_registers_single_admin_command(host):
    calls = []

    def register(name, handler, usage=None):
        calls.append((name, handler, usage))
        return True

    host.bind_commands(register)
    assert len(calls) == 1
    name, handler, usage = calls[0]
    assert name == "/sleep"
    assert callable(handler)
    assert usage == sr_host.USAGE


def test_bind_commands_isolates_failures(host, logs):
    def boom(*args, **kwargs):
        raise RuntimeError("boom")

    def rejected(*args, **kwargs):
        return False

    host.bind_commands(None)
    host.bind_commands(boom)
    host.bind_commands(rejected)
    messages = _messages(logs)
    assert "command registration unavailable" in messages
    assert "command registration failed" in messages
    assert "command registration rejected" in messages


def test_bind_rules_registers_plain_keyword_vocabulary(host):
    handle = _FakeRuleHandle()
    host.bind_rules(handle)
    assert handle.calls == [(sr_vocab.RULE_ID, sr_vocab.RULE_KEYWORDS, sr_vocab.CARRY_TURNS)]


def test_bind_rules_isolates_failures(host, logs):
    host.bind_rules(None)
    host.bind_rules(_FakeRuleHandle(error=RuntimeError("boom")))
    host.bind_rules(_FakeRuleHandle(accepted=False))
    messages = _messages(logs)
    assert "rule handle unavailable" in messages
    assert "rule registration failed" in messages
    assert "rule registration rejected" in messages


def test_sleep_command_usage_and_unknown_action(active, host):
    assert host._command("") == sr_host.USAGE
    assert host._command("   ") == sr_host.USAGE
    assert host._command("nope") == sr_host.USAGE
    assert host._command(None) == sr_host.USAGE


def test_sleep_command_status(active, host):
    text = host._command("status")
    assert "当前状态" in text
    assert "实质积压" in text
    assert "在途补课" in text


def test_sleep_command_wind_sleep_wake(active, host):
    assert "WINDING_DOWN" in host._command("wind")
    assert host.exposed_state()["state"] == sr_engine.WINDING_DOWN
    assert "SLEEPING" in host._command("sleep")
    assert host.exposed_state()["state"] == sr_engine.SLEEPING
    assert "AWAKE" in host._command("wake")
    assert host.exposed_state()["state"] == sr_engine.AWAKE


def test_sleep_command_wake_catchup_requests_host_catchup(active, host):
    handle = _FakeHostTurn()
    host.bind_host_turn(handle)
    host.bind_view(_FakeView(rows=(_row("user", "今天项目上线了吗", ts=BASE_TS - 60, msg_id=3),),
                             watermark=3))
    text = host._command("wake_catchup")
    assert "WAKING_UP" in text
    assert "补课请求：已发起" in text
    assert handle.calls == 1


@pytest.fixture
def night_clock(active, host, monkeypatch):
    # 单独运行本组时也让闸门能找到宿主 GateSignal，而非因类型未加载而放行。
    from app.mod_host import GateSignal

    monkeypatch.setattr(host, "_gate_class", GateSignal)
    clock = SimpleNamespace(now=WORKDAY_PLAN.hard_limit + 60)
    monkeypatch.setattr(host, "_now", lambda: clock.now)
    return clock


@pytest.mark.parametrize("minutes", [30, 12], ids=["legacy-default", "configured"])
def test_manual_wake_keeps_original_deadline_across_restart(active, host, night_clock, minutes):
    params = asdict(PARAMS)
    if minutes == 30:
        params.pop("manual_wake_grace_minutes")  # 旧版 params.yaml
    else:
        params["manual_wake_grace_minutes"] = minutes
    host.on_process_stop()
    (active.data_dir / "params.yaml").write_text(yaml.safe_dump(params), encoding="utf-8")
    host.on_process_start()
    peer = _FakePeer()
    host.bind_peer(peer)
    _reach_sleeping(host)
    peer.events.clear()

    deadline = night_clock.now + minutes * 60
    assert deadline < WORKDAY_PLAN.planned_wake
    assert "AWAKE" in host._command("wake")
    path = active.data_dir / "state.json"
    assert json.loads(path.read_text(encoding="utf-8"))["manual_wake_until"] == deadline
    for offset in (0, 1, 60):
        assert host.gate_signal(_turn(night_clock.now + offset)) is None
        assert host.exposed_state()["state"] == sr_engine.AWAKE
    assert peer.events == []  # 普通 wake 不广播补课醒来事件

    night_clock.now += 120
    host.on_process_stop()
    host.on_process_start()
    host.bind_peer(peer)
    host._tick()
    assert host.exposed_state()["state"] == sr_engine.AWAKE
    assert sr_state.load_state(path).manual_wake_until == deadline
    assert host.gate_signal(_turn(deadline - 1)) is None
    assert host.gate_signal(_turn(deadline)).state == host.GATE_SLEEPING
    assert peer.events[-1][1]["reason"] == sr_engine.REASON_HARD_LIMIT


def test_manual_wake_blocks_idle_sleep_but_not_explicit_sleep(host, night_clock):
    night_clock.now = WORKDAY_PLAN.hard_limit - 40 * 60
    host.bind_view(_FakeView(rows=(_row("assistant", "明天再聊", ts=BASE_TS, msg_id=1),)))
    assert host.gate_signal(_turn(night_clock.now - 60)).state == host.GATE_SLEEPING
    assert "AWAKE" in host._command("wake")
    night_clock.now += 5 * 60
    host._tick()
    assert host.gate_signal(_turn(night_clock.now)) is None
    assert host.exposed_state()["state"] == sr_engine.AWAKE
    assert "SLEEPING" in host._command("sleep")
    assert host.gate_signal(_turn(night_clock.now + 1)).state == host.GATE_SLEEPING


def test_legacy_state_still_obeys_hard_limit_with_high_clinginess(active, host, night_clock):
    limit = WORKDAY_PLAN.hard_limit
    host.gate_signal(_turn(BASE_TS))
    host.on_process_stop()
    path = active.data_dir / "state.json"
    legacy = json.loads(path.read_text(encoding="utf-8"))
    legacy.pop("manual_wake_until", None)
    path.write_text(json.dumps(legacy), encoding="utf-8")
    host.on_process_start()
    assert host.exposed_state()["state"] == sr_engine.WINDING_DOWN
    peer = _FakePeer(states={host.CLIMATE_MOD: {"clinginess_value": 1.0}})
    host.bind_peer(peer)
    host.bind_view(_FakeView(rows=(_row("user", "再聊两句？", ts=limit - 5, msg_id=1),)))
    assert host.gate_signal(_turn(limit - 1)) is None
    assert host.gate_signal(_turn(limit)).state == host.GATE_SLEEPING
    assert peer.events[-1][1]["reason"] == sr_engine.REASON_HARD_LIMIT


def test_manual_wake_catchup_after_hard_limit_finishes_once(active, host, night_clock):
    peer = _FakePeer()
    host.bind_peer(peer)
    assert host.exposed_state()["state"] == sr_engine.AWAKE
    assert host.gate_signal(_turn(BASE_TS)) is None
    assert host.exposed_state()["state"] == sr_engine.WINDING_DOWN
    assert host.gate_signal(_turn(WORKDAY_PLAN.hard_limit)).state == host.GATE_SLEEPING
    assert host.exposed_state()["state"] == sr_engine.SLEEPING

    view = _FakeView(rows=(_row("user", "上线结果怎么样？", ts=night_clock.now - 5, msg_id=7),),
                     watermark=7)
    handle = _FakeHostTurn(future=_FakeFuture(done=False))
    host.bind_view(view)
    host.bind_host_turn(handle)
    deadline = night_clock.now + 30 * 60
    assert "WAKING_UP" in host._command("wake_catchup")
    assert handle.calls == 1
    assert host.gate_signal(_turn(night_clock.now)) is None
    host._tick()
    assert host.exposed_state()["state"] == sr_engine.WAKING_UP

    night_clock.now += 30
    view.watermark = 0
    handle.future._done = True
    host._tick()  # 同一次 tick 先轮询 Future，再推进作息
    assert host.exposed_state()["state"] == sr_engine.AWAKE
    assert sr_state.load_state(active.data_dir / "state.json").manual_wake_until == deadline
    assert host.gate_signal(_turn(deadline - 1)) is None
    assert host.exposed_state()["state"] == sr_engine.AWAKE
    assert handle.calls == 1
    assert [name for name, _ in peer.events] == [
        "on_entering_winding_down", "on_entering_sleep", "on_woke_up",
    ]
    assert peer.events[-1][1]["has_pending"] is True
    assert peer.events[-1][1]["defer_proactive"] is True


# =========================================================================== ⑫ 钩子异常隔离


def test_every_hook_isolates_a_broken_engine_module(active, host, monkeypatch, logs):
    def broken(name):
        raise RuntimeError("broken-secret-payload")

    monkeypatch.setattr(sr_host, "_module", broken)
    assert host.gate_signal(_turn(BASE_TS)) is None
    assert host.dynamic_blocks(_turn(BASE_TS)) == ()
    assert host.exposed_state() == {}
    assert host._command("status") == "sleep_rhythm 命令执行失败（详见日志）"
    jobs = host.scheduled_jobs()
    assert len(jobs) == 1 and callable(jobs[0][1])
    jobs[0][1]()

    messages = _messages(logs)
    assert "state advance failed" in messages
    assert "broken-secret-payload" not in messages


def test_broken_view_is_isolated(active, host, logs):
    host.bind_view(_FakeView(error=RuntimeError("view-secret")))
    assert host.gate_signal(_turn(BASE_TS)) is None
    blocks = host.dynamic_blocks(_turn(BASE_TS))
    assert isinstance(blocks, tuple)
    assert all(isinstance(block, str) and block.strip() for block in blocks)
    messages = _messages(logs)
    assert "active window unavailable" in messages
    assert "view-secret" not in messages


def test_broken_system_state_is_isolated(active, host, logs):
    host.bind_view(_FakeView(state_error=RuntimeError("state-secret")))
    assert host.gate_signal(_turn(BASE_TS)) is None
    messages = _messages(logs)
    assert "pending watermark unavailable" in messages
    assert "state-secret" not in messages


def test_broken_peer_state_is_isolated(active, host, logs):
    host.bind_peer(_FakePeer(error=RuntimeError("peer-secret")))
    assert host.gate_signal(_turn(BASE_TS)) is None
    messages = _messages(logs)
    assert "peer state unavailable" in messages
    assert "peer-secret" not in messages


def test_broken_catchup_request_is_isolated(active, host, logs):
    view = _FakeView(rows=(_row("user", "今天项目上线了吗", ts=BASE_TS - 60, msg_id=7),), watermark=7)
    host.bind_view(view)
    host.bind_host_turn(_FakeHostTurn(error=RuntimeError("catchup-secret")))
    _reach_sleeping(host)

    host.gate_signal(_turn(sr_host._plan.planned_wake + 1))
    assert host.exposed_state()["state"] == sr_engine.WAKING_UP
    messages = _messages(logs)
    assert "catchup request failed" in messages
    assert "catchup-secret" not in messages


# =========================================================================== ⑬ 数据隔离


def test_all_data_stays_under_modsdata_sleep_rhythm(active, host):
    host.gate_signal(_turn(BASE_TS))
    host._command("sleep")
    files = {path.relative_to(active.root).as_posix() for path in active.root.rglob("*")}
    assert files == {
        "modsdata",
        "modsdata/sleep_rhythm",
        "modsdata/sleep_rhythm/params.yaml",
        "modsdata/sleep_rhythm/state.json",
    }


# =========================================================================== ⑭ 粘人度刻度归一化（0–100 → 0–1）


def _clinginess_from(host, state):
    """用现有 ``_FakePeer`` / ``host.bind_peer`` 驱动模块级 ``_clinginess()``。"""
    host.bind_peer(_FakePeer(states={host.CLIMATE_MOD: dict(state)}))
    return host._clinginess()


def test_clinginess_normalizes_the_real_zero_to_hundred_scale(host):
    close = _clinginess_from(host, {"clinginess_value": 90, "clinginess_base": 50})
    assert close is not None and 0.0 < close <= 1.0
    assert close > 0.5, "贴近（高于基线）必须归一化到 0.5 以上"

    baseline = _clinginess_from(host, {"clinginess_value": 50, "clinginess_base": 50})
    assert baseline == pytest.approx(0.5)

    reserved = _clinginess_from(host, {"clinginess_value": 20, "clinginess_base": 50})
    assert reserved is not None and 0.0 <= reserved < 0.5, "收着（低于基线）必须归一化到 0.5 以下"


def test_clinginess_falls_back_to_percent_when_base_missing_or_invalid(host):
    assert _clinginess_from(host, {"clinginess_value": 50}) == pytest.approx(0.5)
    assert _clinginess_from(host, {"clinginess_value": 50, "clinginess_base": 0}) == pytest.approx(0.5)
    assert _clinginess_from(host, {"clinginess_value": 50, "clinginess_base": "x"}) == pytest.approx(0.5)
    assert _clinginess_from(host, {"clinginess_value": 80}) == pytest.approx(0.8)


@pytest.mark.parametrize("value", [0.5, 1])
def test_percent_base_disambiguates_low_clinginess_and_shortens_cooldown(host, value):
    level = _clinginess_from(host, {"clinginess_value": value, "clinginess_base": 50})
    assert level == pytest.approx(value / 100)
    baseline = sr_engine.effective_cooldown_minutes(PARAMS)
    assert sr_engine.effective_cooldown_minutes(PARAMS, clinginess=level) < baseline


def test_clinginess_keeps_legacy_zero_to_one_input(host):
    legacy = _clinginess_from(host, {"clinginess_value": 1.0})
    assert legacy is not None and 0.0 <= legacy <= 1.0
    assert legacy == pytest.approx(1.0)
    assert _clinginess_from(host, {"clinginess_value": 0.0}) == pytest.approx(0.0)


def test_clinginess_never_leaves_the_unit_range(host):
    for value in (0, 1, 2, 50, 100, 150):
        level = _clinginess_from(host, {"clinginess_value": value, "clinginess_base": 50})
        assert level is not None and 0.0 <= level <= 1.0, value
    for value in (0, 100, 150):
        level = _clinginess_from(host, {"clinginess_value": value})
        assert level is not None and 0.0 <= level <= 1.0, value


def test_clinginess_rejects_illegal_values(host):
    assert _clinginess_from(host, {"clinginess_value": "x"}) is None
    assert _clinginess_from(host, {"clinginess_value": True}) is None
    assert _clinginess_from(host, {"clinginess_value": -1}) is None
    assert _clinginess_from(host, {"clinginess_value": float("nan")}) is None
    assert _clinginess_from(host, {}) is None
    host.bind_peer(None)
    assert host._clinginess() is None


def test_clinginess_modulation_reaches_the_engine_cooldown(host):
    """真实 0–100 口径下冷却调制真正生效；硬上限判定仍恒优先（engine 侧不变）。"""
    base = sr_engine.effective_cooldown_minutes(PARAMS)
    close = _clinginess_from(host, {"clinginess_value": 90, "clinginess_base": 50})
    reserved = _clinginess_from(host, {"clinginess_value": 20, "clinginess_base": 50})
    assert sr_engine.effective_cooldown_minutes(PARAMS, clinginess=close) > base
    assert sr_engine.effective_cooldown_minutes(PARAMS, clinginess=reserved) < base
    assert sr_engine.effective_cooldown_minutes(PARAMS) == base


def test_awake_after_planned_wake_does_not_bounce_back_to_sleeping():
    """回归：醒来后至正午切周期前，不得因昨晚已过 hard_limit 反复打回 SLEEPING。"""
    plan = WORKDAY_PLAN
    state = sr_state.adopt_plan(sr_state.State(state=sr_engine.SLEEPING, state_since=plan.hard_limit), plan)

    # 到点醒来（无积压直接转 AWAKE）
    woke = sr_engine.advance(state, PARAMS, plan.planned_wake + 1)
    assert woke.state.state == sr_engine.AWAKE
    assert [name for name, _ in woke.events] == [sr_engine.EVENT_WOKE_UP]

    # 醒来后至正午前的多次推进（无论刚刚聊过还是空窗 2 小时）都必须保持 AWAKE，不发入睡事件、不改写晚睡偏移
    after_chat = woke.state
    for offset in (60, 1800, 3 * 3600):
        now = plan.planned_wake + offset
        decision = sr_engine.advance(after_chat, PARAMS, now, last_message_at=now - 10)
        assert decision.state.state == sr_engine.AWAKE
        assert decision.events == ()
        assert decision.state.last_night_late_minutes == 0
        idle_decision = sr_engine.advance(after_chat, PARAMS, now, last_message_at=now - 7200)
        assert idle_decision.state.state == sr_engine.AWAKE
        assert idle_decision.events == ()
        assert idle_decision.state.last_night_late_minutes == 0
        after_chat = decision.state


def test_winding_down_after_planned_wake_recovers_to_awake():
    """回归：若在已过 planned_wake 的同周期内处于 WINDING_DOWN，应恢复为 AWAKE 而非打入 SLEEPING。"""
    plan = WORKDAY_PLAN
    state = sr_state.adopt_plan(
        sr_state.State(state=sr_engine.WINDING_DOWN, state_since=plan.wind_down_start),
        plan,
    )
    decision = sr_engine.advance(state, PARAMS, plan.planned_wake + 60, last_message_at=plan.planned_wake)
    assert decision.state.state == sr_engine.AWAKE
    assert decision.events == ()


def test_manual_sleep_persists_plan_and_never_wakes_on_first_message(active, host, monkeypatch):
    """P1-3：未曾采样计划时直接 /sleep sleep，必须持久化 cycle_id/计划，首条消息稳稳挂起绝不秒醒。"""
    evening = datetime(2026, 3, 11, 21, 0).timestamp()
    monkeypatch.setattr(sr_host, "_now", lambda: evening)
    reply = host._command("sleep")
    assert "SLEEPING" in reply
    assert sr_host._state.cycle_id == "2026-03-11"
    assert sr_host._state.planned_wake > evening

    # 1 分钟后收到第一条用户消息：仍为 SLEEPING，闸门返回 sleeping 挂起
    sig = host.gate_signal(_turn(evening + 60))
    assert sig is not None and sig.state == sr_host.GATE_SLEEPING
    assert host.exposed_state()["state"] == sr_engine.SLEEPING


def test_late_sleep_compensates_next_morning_immediately_without_double_apply():
    """P1-3：昨晚晚睡 60 分钟，即时顺延次日早晨 planned_wake +30m，且次日中午切新周期不重复叠加。"""
    # 2026-03-11 21:00 采样本周期计划（23:30 睡 → 03-12 07:00 起）
    first = sr_engine.advance(sr_state.DEFAULT_STATE, PARAMS, datetime(2026, 3, 11, 21, 0))
    assert datetime.fromtimestamp(first.plan.planned_wake) == datetime(2026, 3, 12, 7, 0)

    # 2026-03-12 00:30（晚睡 60 分钟）触发硬上限入睡 → 即时补偿 +30m 到 03-12 07:30
    sleep_time = datetime(2026, 3, 12, 0, 30)
    slept = sr_engine.advance(first.state, PARAMS, sleep_time, last_message_at=sleep_time.timestamp() - 60)
    assert slept.state.state == sr_engine.SLEEPING
    assert slept.state.last_night_late_minutes == 60
    assert slept.state.compensation_minutes == 30
    assert datetime.fromtimestamp(slept.state.planned_wake) == datetime(2026, 3, 12, 7, 30)
    assert datetime.fromtimestamp(slept.plan.planned_wake) == datetime(2026, 3, 12, 7, 30)

    # 03-12 07:05 仍处于睡眠（补偿已即时生效）
    still_asleep = sr_engine.advance(slept.state, PARAMS, datetime(2026, 3, 12, 7, 5))
    assert still_asleep.state.state == sr_engine.SLEEPING

    # 03-12 07:30 到点醒来
    woke = sr_engine.advance(still_asleep.state, PARAMS, datetime(2026, 3, 12, 7, 30))
    assert woke.state.state == sr_engine.AWAKE

    # 03-12 12:00 切入新周期 2026-03-12：不得再次叠加昨晚补偿
    next_cycle = sr_engine.advance(woke.state, PARAMS, datetime(2026, 3, 12, 12, 0))
    assert next_cycle.resampled is True
    assert next_cycle.plan.compensation_minutes == 0
    assert datetime.fromtimestamp(next_cycle.plan.planned_wake) == datetime(2026, 3, 13, 7, 0)


def test_module_lock_guards_concurrent_state_access(active, host):
    """P1-11：模块级可重入锁存在且并发读写 _state/_plan/落盘无异常。"""
    import concurrent.futures

    assert hasattr(sr_host, "_lock")
    with sr_host._lock:
        # 可重入验证
        with sr_host._lock:
            assert host.exposed_state()["state"] == sr_engine.AWAKE

    def worker(idx: int):
        host.gate_signal(_turn(BASE_TS + idx))
        return host.exposed_state()["state"]

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(worker, range(12)))
    assert all(state in sr_engine.STATES for state in results)
