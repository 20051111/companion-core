"""M12 范围 1：全关闭基线（宿主开启但 9 个 Mod 全部 ``enabled: false`` / 宿主整体关闭）。

口径（对齐 mods/AGENTS.md 与 L1 拍板的 M12 范围）：

- 全部离线：``tmp_path`` 临时仓库 + Fake 视图 / 队列 / 时钟，零真实网络、零 LLM、零 embedding，
  绝不读写真实 ``memory/`` · ``data/`` · ``modsdata/``（夹具收尾会再断言一次）。
- 只新增测试：不改任何 Mod 生产代码，也不 import 任何 ``mods.*`` 模块（宿主 import 链自己负责）。
- 每条断言都指向「关闭态零行为变更」：无 import、无端口输出、无日志、无 IO、无线程、无网络。
"""
from __future__ import annotations

import json
import logging
import socket
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from app.context_builder import ContextBuilder, build_system_instruction
from app.rawlog import RawLog

try:  # 仓库根在 sys.path 上时走包路径；否则退回 pytest 预置的 tests/mods 目录。
    from tests.mods.m12_harness import MOD_NAMES, m12_harness  # noqa: F401
except ImportError:  # pragma: no cover - 仅在导入根不同时命中
    from m12_harness import MOD_NAMES, m12_harness  # noqa: F401

NOW = 1_800_000_000
SOUL = "  soul <voice>v</voice>\n<protocol>x &amp; y</protocol>\n"
USER = "\nprofile > rules <examples>e</examples> \n"
ROWS = (("assistant", "我在"), ("user", "今天有点累"))
QUERY = "今天有点累"


# --------------------------------------------------------------------------- 断言辅助


def _loaded_mod_modules() -> tuple[str, ...]:
    return tuple(sorted(name for name in sys.modules if name == "mods" or name.startswith("mods.")))


def _assert_no_mod_logs(caplog) -> None:
    offenders = [
        record.name for record in caplog.records
        if record.name == "app.mod_host" or record.name.startswith("mods.")
    ]
    assert offenders == [], f"关闭态不得产生任何宿主 / Mod 日志：{offenders}"


def _assert_every_port_is_empty(harness, host) -> None:
    """关闭态下宿主的每一个对外端口都必须为空 / 放行。"""
    turn = harness.turn(QUERY)
    assert dict(host.mods()) == {}
    assert len(host.mods()) == 0
    assert harness.dynamic_blocks(turn) == ()
    assert harness.gate(turn) is True
    assert host.scheduled_jobs() == ()
    assert host.scheduled_fast_jobs() == ()
    assert host.collect_outbound() == ()
    for name in (*MOD_NAMES, "no_such_mod"):
        assert host.peer_state(name) == {}
    assert host.mod_command_names() == ()
    assert harness.command("/状态", is_admin=True) is None
    # 没有后台 client、没有队列提交、没有宿主主动回合、没有事件投递。
    assert harness.client_calls == []
    assert harness.queue.calls == []
    assert harness.turns.requests == []
    assert harness.events == []
    assert _loaded_mod_modules() == ()


def _tree(path: Path) -> tuple:
    """只读快照：相对路径 + 是否目录 + 大小 + mtime_ns。"""
    entries = []
    for item in sorted(path.rglob("*")):
        info = item.stat()
        entries.append((str(item.relative_to(path)), item.is_dir(), info.st_size, info.st_mtime_ns))
    return tuple(entries)


def _builder(directory: Path) -> ContextBuilder:
    """一个最小 ContextBuilder：静态头来自两个 profile 文件，召回为空。"""
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "SOUL.md").write_text(SOUL, encoding="utf-8")
    (directory / "USER.md").write_text(USER, encoding="utf-8")
    raw_log = RawLog(directory / "raw_logs.jsonl", clock=lambda: NOW - 600)
    for role, text in ROWS:
        raw_log.append(role, text)
    retriever = SimpleNamespace(search=lambda query, mark_accessed=True: [])
    store = SimpleNamespace(get_active_cursor=lambda: 0)
    return ContextBuilder(
        raw_log=raw_log, store=store, retriever=retriever, memory_dir=directory,
        timezone_name="Asia/Shanghai", clock=lambda: NOW,
    )


# --------------------------------------------------------------------------- 范围 1


def test_all_mods_disabled_host_imports_nothing_and_every_port_is_empty(m12_harness, caplog):
    """宿主开启、9 个 Mod 声明全部 ``enabled: false``：零 import、零端口输出、零日志。"""
    caplog.set_level(logging.DEBUG)
    host = m12_harness.build_host(names=(), disabled=MOD_NAMES)
    root = m12_harness.root

    # 测试台真的把 9 个 Mod 放进了临时仓库、并且声明确实都是关闭态（避免空跑）。
    for name in MOD_NAMES:
        assert (root / "mods" / name).is_dir()
        declaration = yaml.safe_load((root / "config" / "mods" / f"{name}.yaml").read_text(encoding="utf-8"))
        assert declaration["enabled"] is False

    _assert_every_port_is_empty(m12_harness, host)
    assert not (root / "modsdata").exists()
    _assert_no_mod_logs(caplog)


def test_disabled_host_is_empty_silent_and_writes_nothing(m12_harness, caplog):
    """``mod_host.enabled = false``：同样全空、零日志、临时仓库根下不产生任何 modsdata 文件。"""
    caplog.set_level(logging.DEBUG)
    host = m12_harness.build_host(names=(), disabled=MOD_NAMES, host_config={"enabled": False})
    root = m12_harness.root

    _assert_every_port_is_empty(m12_harness, host)
    assert not (root / "modsdata").exists()
    assert list(root.rglob("modsdata/**/*")) == []
    _assert_no_mod_logs(caplog)


def test_closed_state_prompt_is_byte_identical(m12_harness, tmp_path):
    """「宿主关闭」与「宿主开启但全 Mod 关闭」构建同一回合：system_instruction / user_text / history 逐字节一致。"""
    off_host = m12_harness.build_host(names=(), disabled=MOD_NAMES, host_config={"enabled": False})
    off_blocks = m12_harness.dynamic_blocks(m12_harness.turn(QUERY))
    m12_harness.close()

    on_host = m12_harness.build_host(names=(), disabled=MOD_NAMES)
    on_blocks = m12_harness.dynamic_blocks(m12_harness.turn(QUERY))
    assert dict(on_host.mods()) == {}
    assert off_blocks == on_blocks == ()

    off = _builder(tmp_path / "ctx_off").build(QUERY, injected_blocks=off_blocks, turn_msg_ids=(2,))
    on = _builder(tmp_path / "ctx_on").build(QUERY, injected_blocks=on_blocks, turn_msg_ids=(2,))

    assert off.system_instruction.encode("utf-8") == on.system_instruction.encode("utf-8")
    assert off.user_text.encode("utf-8") == on.user_text.encode("utf-8")
    assert json.dumps(off.history, ensure_ascii=False).encode("utf-8") == \
        json.dumps(on.history, ensure_ascii=False).encode("utf-8")
    assert off.history == on.history
    assert off.recalled_ids == on.recalled_ids == ()
    assert off.window_msg_ids == on.window_msg_ids

    # 静态头只有 <soul> + <user_profile>，不含任何 Mod 文本；关闭态也没有动态注入块。
    assert on.system_instruction == build_system_instruction(SOUL, USER)
    assert "<injected_blocks>" not in on.user_text
    for name in MOD_NAMES:
        assert name not in on.system_instruction
        assert name not in on.user_text


def test_closed_state_touches_no_file_no_thread_and_no_socket(m12_harness, monkeypatch):
    """关闭态端口调用期间：零文件写入、零线程启动，且 conftest 的零网络封禁确实在位。"""
    host = m12_harness.build_host(names=(), disabled=MOD_NAMES)
    root = m12_harness.root
    before = _tree(root)

    started: list[tuple] = []

    def forbidden_thread(*args, **kwargs):
        started.append((args, kwargs))
        raise AssertionError("关闭态不得启动任何线程")

    monkeypatch.setattr(threading, "Thread", forbidden_thread)
    _assert_every_port_is_empty(m12_harness, host)

    assert started == []
    assert _tree(root) == before
    assert not (root / "modsdata").exists()
    with pytest.raises(RuntimeError):
        socket.create_connection(("example.com", 80))
