"""M12 Stage 1 · 范围 2「单 Mod 独立运行」回归（全部离线，零生产代码改动）。

覆盖口径（对齐 mods/DEV_ORDER.md 第五节与 mods/AGENTS.md）：

- 逐个**单独启用** 9 个已交付 Mod（其余全关、甚至不复制进临时仓库），用真实
  ``app.mod_host.ModHost`` 验证：宿主成功加载、默认行为安全降级、异常隔离、
  管理员 ``/指令`` 注册、快照声明合法、运行期只写 ``tmp_path/modsdata/<name>/``。
- **零真实网络 / LLM / embedding / 子进程 / 线程**：全部由 ``tests/mods/m12_harness.py``
  的 Fake 后台 / 假队列 / 假时钟 / 假视图顶替；真实仓库的 ``memory/`` · ``data/`` ·
  ``modsdata/`` 由夹具 teardown 断言零改动。
- **不 import 兄弟 mod 生产模块**：只通过宿主真实注入通道驱动；
  本文件仅按名字从 ``sys.modules`` 取回**已被宿主加载**的模块对象做钩子替换。
"""

from __future__ import annotations

import re
import sys

import pytest
import yaml

from app import mod_host as mod_host_module

try:  # 仓库根在 sys.path 上时走包路径；否则退回 pytest 预置的 tests/mods 目录。
    from tests.mods.m12_harness import (  # noqa: F401  - m12_harness 为 pytest 夹具，需显式导入到本模块命名空间
        MOD_NAMES,
        REAL_REPO_ROOT,
        m12_harness,
    )
except ImportError:  # pragma: no cover - 仅在导入根不同时命中
    from m12_harness import MOD_NAMES, REAL_REPO_ROOT, m12_harness  # noqa: F401

#: 实现了 ``bind_commands`` 的 8 个 Mod → 宿主侧应出现的唯一管理员命令名（CC-03）。
#: ``emoji_tone`` 不在表内：DEV_ORDER M0 行已记录「CC-03 管理员 ``/emoji`` 指令本轮未实现、
#: 未交付」，属**已知缺口**，本轮只断言它「未注册任何命令」，绝不改生产代码补命令。
EXPECTED_COMMANDS: dict[str, str] = {
    "mood_climate": "/mood",
    "night_digest": "/night_digest",
    "weather_sense": "/weather",
    "life_calendar": "/cal",
    "sleep_rhythm": "/sleep",
    "routine_keeper": "/remind",
    "mind_spark": "/spark",
    "shared_shelf": "/shelf",
}

#: 8 个命令的只读子命令（全部只读本地状态，零网络 / 零模型 / 零写盘业务）。
STATUS_ARGUMENT = "status"

#: mods/AGENTS.md §2.12 + MOD_SPEC §4：运行期持久化只允许这些扩展名，且单文件 < 20 MB。
ALLOWED_SUFFIXES = frozenset({".md", ".txt", ".json", ".jsonl", ".yaml", ".yml"})
MAX_FILE_BYTES = 20 * 1024 * 1024

#: 声明模板里绝不允许出现的凭据样式（config/ 与 modsdata/ 整目录进快照）。
SECRET_PATTERN = re.compile(
    r"(?i)(api[_-]?key|secret|token|password|passwd|credential|bearer|BEGIN [A-Z ]*PRIVATE KEY)"
)

#: 临时仓库根下允许存在的静态内容（测试台自己写的标记 / 声明 / 复制进来的 mod 源码）。
_STATIC_TOP_LEVEL = frozenset({"mods", "config", "ARCHITECTURE.md", "config.example.yaml", "config.yaml"})


# --------------------------------------------------------------------------- 工具


def _module(name: str):
    """取回**已由宿主加载**的 mod 入口模块（不主动 import 任何兄弟 mod）。"""
    module = sys.modules.get(f"mods.{name}")
    assert module is not None, f"宿主未加载 mods.{name}"
    return module


def _exercise(harness, name: str):
    """跑一遍单 Mod 的全部前台 / 后台钩子；任何异常都算联调失败。"""
    turn = harness.turn("今天过得怎么样？", msg_ids=(1,))
    harness.call_hook("on_turn_start", turn)
    blocks = harness.dynamic_blocks(turn)
    harness.call_hook("on_turn_end", turn, "还好。")
    state = harness.peer_state(name)
    jobs = harness.host.scheduled_jobs()
    harness.tick()
    harness.host.publish("m12_probe", "on_woke_up", {})
    harness.call_hook("on_event", "on_woke_up", {})
    gate = harness.gate(turn)
    return turn, blocks, state, jobs, gate


def _assert_runtime_writes(harness, name: str) -> None:
    """运行期产物只允许落在 ``<tmp>/modsdata/<name>/``，扩展名与大小受白名单约束。"""
    root = harness.root
    assert root is not None
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        relative = path.relative_to(root)
        if relative.parts[0] in _STATIC_TOP_LEVEL:
            continue
        assert relative.parts[0] == "modsdata", f"{name}: 写到了 modsdata 之外：{relative}"
        assert len(relative.parts) >= 2 and relative.parts[1] == name, (
            f"{name}: 写到了别的 Mod 目录：{relative}"
        )
        assert path.suffix.lower() in ALLOWED_SUFFIXES, f"{name}: 扩展名不在白名单：{relative}"
        assert path.stat().st_size < MAX_FILE_BYTES, f"{name}: 单文件超过 20 MB：{relative}"


# --------------------------------------------------------------------------- 1) 默认行为与安全降级


@pytest.mark.parametrize("name", MOD_NAMES)
def test_single_mod_loads_and_degrades_safely(m12_harness, name):
    """单独启用一个 Mod：宿主加载成功，钩子在无 peer / 无视图 / 无后台时全部安全降级。"""
    host = m12_harness.build_host([name], start=False)
    # 「无视图」：宿主句柄在 _view 为 None 时一律返回空窗口 / 空召回 / None。
    host._view = None
    m12_harness.call_hook("on_process_start")

    assert set(host.mods()) == {name}, "其余 Mod 必须保持关闭"
    assert host.mods()[name].module == f"mods.{name}"

    _turn, blocks, state, jobs, gate = _exercise(m12_harness, name)

    assert isinstance(blocks, tuple) and all(isinstance(block, str) for block in blocks)
    assert isinstance(state, dict)
    assert isinstance(gate, bool)
    assert isinstance(jobs, tuple)
    for interval, callback in jobs:
        assert isinstance(interval, float) and interval > 0
        assert callable(callback)
    # 无上游 peer：任何其它 Mod 的状态快照都必须是空。
    for other in MOD_NAMES:
        if other != name:
            assert m12_harness.peer_state(other) == {}
    _assert_runtime_writes(m12_harness, name)


@pytest.mark.parametrize("name", MOD_NAMES)
def test_single_mod_without_background_channel_degrades(m12_harness, name):
    """后台通道整体不可用（``mod_jobs_enabled=false``）时：零 client 构造、钩子照常安全。"""
    m12_harness.build_host([name], start=False, worker_config={"mod_jobs_enabled": False})
    m12_harness.call_hook("on_process_start")

    _exercise(m12_harness, name)

    requested = [call for call in m12_harness.client_calls if getattr(call, "requested", False)]
    assert requested == [], "后台通道关闭时不得构造任何 client"
    _assert_runtime_writes(m12_harness, name)


# --------------------------------------------------------------------------- 2) 异常隔离


@pytest.mark.parametrize("name", MOD_NAMES)
def test_hook_failure_isolated(m12_harness, monkeypatch, name):
    """把该 Mod 的钩子换成「一调用就抛」的实现：宿主仍返回安全默认值，主链路不受影响。"""
    host = m12_harness.build_host([name])
    module = _module(name)

    def boom(*args, **kwargs):
        raise RuntimeError("m12 injected hook failure")

    for hook in ("dynamic_blocks", "gate_signal", "scheduled_jobs", "exposed_state", "on_event"):
        monkeypatch.setattr(module, hook, boom, raising=False)

    turn = m12_harness.turn("在吗？", msg_ids=(7,))
    assert host.collect_dynamic_blocks(turn) == ()
    assert host.gate_decision(turn) is True
    assert host.scheduled_jobs() == ()
    host.publish("m12_probe", "on_woke_up", {})
    assert isinstance(m12_harness.peer_state(name), dict)
    # 进程不死：宿主在全部钩子炸掉之后依然可用。
    assert isinstance(host.mod_command_names(), tuple)
    assert host.mods()[name].module == f"mods.{name}"


# --------------------------------------------------------------------------- 3) 管理员 /指令（CC-03）


@pytest.mark.parametrize("name", sorted(EXPECTED_COMMANDS))
def test_admin_command_registered(m12_harness, name):
    """8 个实现了 ``bind_commands`` 的 Mod：宿主命令表含其命令名，仅管理员可执行。"""
    m12_harness.build_host([name])
    command = EXPECTED_COMMANDS[name]

    names = m12_harness.command_names()
    assert command in names, f"{name}: 宿主未注册 {command}（实际：{names}）"

    reply = m12_harness.command(command, STATUS_ARGUMENT, is_admin=True)
    assert isinstance(reply, str) and reply
    # 非管理员一律不触达 mod 代码。
    assert m12_harness.command(command, STATUS_ARGUMENT, is_admin=False) is None
    # 未注册的名字不命中。
    assert m12_harness.command("/m12_unknown", STATUS_ARGUMENT, is_admin=True) is None


def test_emoji_tone_registers_no_command(m12_harness):
    """``emoji_tone`` 未实现 ``bind_commands``（DEV_ORDER M0 已记录的已知缺口，不改生产代码）。"""
    m12_harness.build_host(["emoji_tone"])
    names = set(m12_harness.command_names()) - {"/match"}  # /match 是宿主保留扩展位
    assert names == set(), f"emoji_tone 不应注册任何 mod 命令（实际：{sorted(names)}）"


# --------------------------------------------------------------------------- 4) 快照声明


@pytest.mark.parametrize("name", MOD_NAMES)
def test_declaration_template_is_valid(name):
    """``config/mods/<name>.example.yaml`` 可被宿主解析、默认关闭、排除项只落在本 Mod 数据目录。"""
    path = REAL_REPO_ROOT / "config" / "mods" / f"{name}.example.yaml"
    assert path.is_file(), f"缺少声明模板：{path}"

    enabled, declaration = mod_host_module._declaration(name, path)

    assert enabled is False, "出厂必须默认关闭"
    assert declaration.name == name
    assert declaration.module == f"mods.{name}"
    assert isinstance(declaration.network, bool)
    for item in declaration.snapshot_exclude:
        parts = item.replace("\\", "/").split("/")
        assert parts[:2] == ["modsdata", name], f"{name}: snapshot_exclude 越界：{item}"

    text = path.read_text(encoding="utf-8")
    assert SECRET_PATTERN.search(text) is None, f"{name}: 声明模板疑似含凭据"
    raw = yaml.safe_load(text)
    assert isinstance(raw, dict)
