"""C6b（Stage 2）：闸门/宿主已关闭时，残留 ``pending_inbox`` 水位不得继续推迟分页。

缺陷形状（先产生积压 → 再关闸门 → 保留旧水位）：``pending_inbox`` 是**持久化**水位，
一旦写入就不会因为宿主/闸门随后关闭而自动清零。旧实现只看水位、不看闸门，
于是「残留水位 + 关闭态」会把分页**永久**推迟，活动窗口只增不减。

本文件钉死四条：
1. 关闭态（``mod_host`` 缺失 / ``enabled`` 非真 / ``gate_enabled`` 非真）下，残留水位
   **不**再产生 ``pending_floor`` 延后：分页正常前进（切点、归档、游标都照常）。
2. 开启态（三个开关全开）延后契约逐字节不变：零归档、零提纯、游标一个字节不动。
3. 关闭态判定是**纯属性读**：仍只用 ``Store.get_active_cursor_and_pending_floor()``
   一条合并查询，零额外状态 IO、零 WARNING/ERROR 日志。
4. 可选注入谓词 ``host_active`` 是权威判定（存在时覆盖配置属性）。

全部离线：tmp_path 隔离、FakeEmbedder/FakeClient、真实 SQLite 与真实 MemoryPager；
不读写仓库根 ``memory/`` 与 ``data/``，不新增 skip/xfail，不放宽任何既有断言。
"""

from __future__ import annotations

import logging
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.config import ModHostCfg, load_config
from app.embedder import FakeEmbedder
from app.llm import FakeClient
from app.memory_pager import MemoryPager
from app.mod_host import PENDING_INBOX_KEY
from app.rawlog import RawLog
from app.store import Store

PURIFY_INSTR = "test purify instruction"
NOW = 1765121400
JIA = "先前留言甲"
YI = "先前留言乙"
FIRST = "首轮宿主发言"
BING = "派发期间的留言丙"
OPEN_HOST = ModHostCfg(enabled=True, gate_enabled=True, inject_enabled=True)


def _clock() -> int:
    return NOW


class _CountingStore(Store):
    """真实 SQLite 库，只额外统计状态查询次数，用于钉死「单条查询、零额外 IO」。"""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.combined_reads = 0
        self.cursor_reads = 0
        self.state_reads = 0

    def reset_counters(self) -> None:
        self.combined_reads = self.cursor_reads = self.state_reads = 0

    def snapshot(self) -> tuple[int, int, int]:
        return (self.combined_reads, self.cursor_reads, self.state_reads)

    def get_active_cursor_and_pending_floor(self) -> tuple[int, int]:
        self.combined_reads += 1
        return super().get_active_cursor_and_pending_floor()

    def get_active_cursor(self) -> int:
        self.cursor_reads += 1
        return super().get_active_cursor()

    def get_state(self, key: str) -> str | None:
        self.state_reads += 1
        return super().get_state(key)


@pytest.fixture
def build(tmp_path, example_yaml_path):
    stores: list[Store] = []

    def make(name: str, *, mod_host: ModHostCfg | None = ModHostCfg(), host_active=None):
        root = tmp_path / name
        root.mkdir(parents=True, exist_ok=True)
        cfg = load_config(example_yaml_path, repo_root=root)
        cfg = replace(
            cfg,
            mod_host=mod_host,
            paths=replace(cfg.paths, memory_dir=str(root / "memory")),
        )
        raw = RawLog(root / "raw_logs.jsonl", clock=_clock)
        store = _CountingStore(root / "episodic.db", categories=cfg.pager.categories, clock=_clock)
        stores.append(store)
        client = FakeClient(["[]", "[]", "[]"])
        pager = MemoryPager(
            raw_log=raw, store=store, embedder=FakeEmbedder(8), client=client,
            config=cfg, clock=_clock, purify_instruction=PURIFY_INSTR, host_active=host_active,
        )
        return SimpleNamespace(cfg=cfg, raw=raw, store=store, pager=pager, client=client, root=root)

    yield make
    for store in stores:
        store.close()


def _seed(env) -> None:
    """甲已被补课回复覆盖；乙是最早未答行；丙在派发期间落盘。残留水位钉在乙（msg_id=2）。"""
    env.raw.append("user", JIA)          # 1
    env.raw.append("user", YI)           # 2 —— 最早未答行
    env.raw.append("assistant", FIRST)   # 3 —— 唯一可行的 assistant → user 切点左侧
    env.raw.append("user", BING)         # 4
    env.store.set_state(PENDING_INBOX_KEY, "2")


def _window_ids(env, cursor: int) -> list[int]:
    return [row.msg_id for row in env.raw.active_window(cursor)]


def _archive_dir(env) -> Path:
    return Path(env.cfg.paths.memory_dir) / "archive"


def _assert_paging_advanced(env, result) -> None:
    assert result.skipped is False
    assert result.reason != "pending_floor"
    assert result.reason == "ok"
    assert result.deferred is False
    assert result.cut is not None and result.evicted_count > 0
    assert result.backup_path is not None
    cursor = env.store.get_active_cursor()
    assert cursor == result.cut.cut_msg_id > 0
    # 残留水位不再保护最早未答行：分页确实前进，而不是被永久推迟。
    assert 2 not in _window_ids(env, cursor)
    assert env.pager.pending_count() == 0


def _assert_deferred(env, result) -> None:
    assert result.skipped is True
    assert result.reason == "pending_floor"
    assert result.cut is None and result.evicted_count == 0
    assert result.backup_path is None
    assert result.deferred is False
    assert env.store.get_active_cursor() == 0
    assert _window_ids(env, 0) == [1, 2, 3, 4]
    assert not _archive_dir(env).exists()
    assert env.client.calls == 0


def test_closed_host_ignores_residual_watermark_and_paging_advances(build):
    """宿主总开关关闭 + 残留水位：分页正常前进，且仍只用一条合并查询。"""
    env = build("closed")
    _seed(env)
    log_before = env.raw.path.read_bytes()
    env.store.reset_counters()

    result = env.pager.evict(force=True)
    reads = env.store.snapshot()

    _assert_paging_advanced(env, result)
    # raw_logs 只增不改。
    assert env.raw.path.read_bytes().startswith(log_before)
    # 关闭态零额外状态 IO：一次合并查询，不额外读游标/状态。
    assert reads == (1, 0, 0)


def test_gate_disabled_ignores_residual_watermark_and_paging_advances(build):
    """宿主开着但闸门关闭：同样不得让残留水位永久推迟分页。"""
    env = build("gate-off", mod_host=ModHostCfg(enabled=True, gate_enabled=False, inject_enabled=True))
    _seed(env)
    env.store.reset_counters()

    result = env.pager.evict(force=True)
    reads = env.store.snapshot()

    _assert_paging_advanced(env, result)
    assert reads == (1, 0, 0)


def test_missing_mod_host_section_counts_as_closed(build):
    """``config.mod_host`` 缺失（None）视为关闭：残留水位一律忽略。"""
    env = build("no-section", mod_host=None)
    _seed(env)
    env.store.reset_counters()

    result = env.pager.evict(force=True)
    reads = env.store.snapshot()

    _assert_paging_advanced(env, result)
    assert reads == (1, 0, 0)


def test_open_host_still_defers_on_the_same_watermark(build):
    """控制组：三个开关全开时，延后契约与既有断言逐字节一致（零归档、零提纯、游标不动）。"""
    env = build("open", mod_host=OPEN_HOST)
    _seed(env)
    env.store.reset_counters()

    result = env.pager.evict(force=True)
    reads = env.store.snapshot()

    _assert_deferred(env, result)
    # 开启态同样是单条合并查询，不因关闭态判定新增 IO。
    assert reads == (1, 0, 0)


def test_injected_predicate_overrides_config_when_closed(build):
    """注入谓词为权威：配置关闭但谓词报「开」→ 仍按 pending_floor 延后。"""
    env = build("predicate-open", mod_host=ModHostCfg(), host_active=lambda: True)
    _seed(env)

    result = env.pager.evict(force=True)

    _assert_deferred(env, result)


def test_injected_predicate_overrides_config_when_open(build):
    """注入谓词为权威：配置全开但谓词报「关」→ 残留水位不得推迟分页。"""
    env = build("predicate-closed", mod_host=OPEN_HOST, host_active=lambda: False)
    _seed(env)

    result = env.pager.evict(force=True)

    _assert_paging_advanced(env, result)


def test_closed_state_emits_no_warning_or_error_logs(build, caplog):
    """关闭态零告警日志：不得因为残留水位产生任何 WARNING/ERROR 记录。"""
    env = build("closed-logs")
    _seed(env)
    caplog.set_level(logging.DEBUG, logger="app.memory_pager")

    result = env.pager.evict(force=True)

    _assert_paging_advanced(env, result)
    noisy = [
        record for record in caplog.records
        if record.name.startswith("app.memory_pager") and record.levelno >= logging.WARNING
    ]
    assert noisy == []
    assert not any("pending_floor" in record.getMessage() for record in caplog.records)
