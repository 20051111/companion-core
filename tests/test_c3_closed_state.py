"""C3 关闭态：mod_host / gate / inject / 无 describe 后端 / 无代读请求 → 逐字节零变更。

关闭不是“少一点功能”，而是**不存在**：提示词与 raw_logs 与未接线基线逐字节一致；
没有 descriptions.jsonl、没有 archive、没有额外目录；没有 ``companion-delegate-read``
线程；没有新增日志。第五种关闭态（无代读请求）与第一种（mod_host 关闭）分别验证，
防止“后端存在但本轮没人请求”被误当成开启。

离线、tmp_path、FakeClient/FakeEmbedder/Fake 后端；不读写仓库根 memory/ 与 data/。
"""

from __future__ import annotations

import logging
import threading
from dataclasses import replace
from pathlib import Path

import pytest

from app.capabilities import MEDIA_DESCRIBE
from app.cli_chat import PURIFY_INSTRUCTION
from app.config import MediaCfg, ModHostCfg, load_config
from app.context_builder import ContextBuilder
from app.core import CompanionCore
from app.embedder import FakeEmbedder
from app.llm import FakeClient
from app.memory_pager import MemoryPager
from app.mod_host import ModHost, PENDING_INBOX_KEY, TurnInfo
from app.rawlog import RawLog
from app.retrieval import Retriever
from app.session import DESCRIPTIONS_FILENAME, TurnCoordinator
from app.store import Store

NOW = 1765121400
WAIT = 5
REF = "media/a.png"


def _clock() -> int:
    return NOW


class _FakeMediaService:
    """describe 能力替身；关闭态下一次都不允许被调用。"""

    def __init__(self, *, available: bool = True) -> None:
        self._available = available
        self.calls: list[str] = []
        self.probes: list[str] = []

    def has(self, name: str) -> bool:
        # 能力探测也算一次“额外 IO 边界”：开关关闭时连探测都不允许发生。
        self.probes.append(name)
        return self._available and name == MEDIA_DESCRIBE

    def describe(self, ref: str) -> str:
        self.calls.append(ref)
        return "机器描述"


class _FakeHost:
    def __init__(self, service: _FakeMediaService) -> None:
        self.media_service = service

    def collect_outbound(self) -> tuple:
        return ()


class _CountingRequest:
    """代读请求提供者替身：记录每一次调用，证明关闭态连回调本身都不被触碰。"""

    def __init__(self, refs: tuple[str, ...]) -> None:
        self._refs = refs
        self.calls: list[TurnInfo] = []

    def __call__(self, turn: TurnInfo) -> tuple[str, ...]:
        self.calls.append(turn)
        return self._refs


@pytest.fixture
def build(tmp_path, example_yaml_path):
    stores: list[Store] = []

    def make(name: str, *, mod_host_enabled: bool = False, gate: bool = True, inject: bool = True):
        root = tmp_path / name
        profiles = root / "profiles"
        profiles.mkdir(parents=True)
        (profiles / "SOUL.md").write_text("静态角色", encoding="utf-8")
        (profiles / "USER.md").write_text("静态档案", encoding="utf-8")
        cfg = load_config(example_yaml_path, repo_root=root)
        cfg = replace(
            cfg,
            models=replace(cfg.models, main_chat_thinking_effort="none"),
            media=MediaCfg(enabled=True),
            mod_host=ModHostCfg(
                enabled=mod_host_enabled, gate_enabled=gate, inject_enabled=inject,
            ),
        )
        raw_log = RawLog(profiles / "raw_logs.jsonl", clock=_clock)
        store = Store(root / "episodic.db", categories=cfg.pager.categories, clock=_clock)
        stores.append(store)
        retriever = Retriever(
            store=store, embedder=FakeEmbedder(8), retrieval_cfg=cfg.retrieval, clock=_clock,
        )
        context_builder = ContextBuilder(
            raw_log=raw_log, store=store, retriever=retriever, memory_dir=profiles,
            timezone_name=cfg.timezone, clock=_clock, media_placeholder=cfg.media.enabled,
        )
        pager = MemoryPager(
            raw_log=raw_log, store=store, embedder=FakeEmbedder(8), client=FakeClient(["[]"]),
            config=cfg, clock=_clock, purify_instruction=PURIFY_INSTRUCTION,
        )
        core = CompanionCore(
            config=cfg, raw_log=raw_log, store=store, retriever=retriever,
            context_builder=context_builder, client=FakeClient(["ok"]), pager=pager,
            purify_client=FakeClient(["[]"]), clock=_clock,
        )
        return core

    yield make
    for store in stores:
        store.close()


def _rows(core):
    return [(row.role, row.text, row.media_refs) for row in core.raw_log.read_all()]


def _delegate_thread_count() -> int:
    return sum(thread.name == "companion-delegate-read" for thread in threading.enumerate())


# sqlite 旁路文件随 checkpoint 生灭，属于存储层内部状态，不属于“内核额外 IO”。
_SQLITE_SIDECARS = ("-wal", "-shm", "-journal")


def _tree(core) -> set[str]:
    """Relative paths of everything the turn left behind under its own sandbox root."""
    root = Path(core.raw_log.path).parent.parent
    paths: set[str] = set()
    for path in root.rglob("*"):
        relative = str(path.relative_to(root)).replace("\\", "/")
        if relative.endswith(_SQLITE_SIDECARS):
            continue
        paths.add(relative)
    return paths


def _run_one_turn(core, host, *, gate=True, inject=True, delegate_read=None, timeout=0.2):
    replies: list[str] = []
    coordinator = TurnCoordinator(
        core, base_window=0.05,
        gate=(lambda turn: True) if gate else None,
        inject=(lambda turn: ()) if inject else None,
        host=host, on_reply=replies.append,
        delegate_read=delegate_read, delegate_timeout=timeout,
    )
    try:
        coordinator.submit("看图", media=[REF])
        coordinator.flush()
        coordinator.barrier()
    finally:
        coordinator.close()
    return replies


def _assert_closed(
    core, baseline, service, replies, caplog_records,
    *, request=None, probed=False, requested=False,
):
    """关闭态断言：回复、回调、后端、raw_logs、提示词、文件系统、日志、线程全等于基线。"""
    assert replies == ["ok"]
    assert service.calls == [], "关闭态不得调用 describe 后端"
    if not probed:
        assert service.probes == [], "开关关闭时不得探测 media.describe 能力"
    if request is not None:
        if requested:
            # 第五种关闭态：只允许一次“本轮无人请求”的空回调，且不得因此挂起或写盘。
            assert len(request.calls) == 1, "无请求关闭态只允许一次空请求回调"
            assert request.calls[0].text == "看图"
        else:
            assert request.calls == [], "关闭态不得调用代读请求回调"
    assert _rows(core) == _rows(baseline), "raw_logs 必须逐字节等价（角色/文本/媒体引用）"
    assert core.raw_log.path.read_bytes() == baseline.raw_log.path.read_bytes()
    assert core.client.call_log == baseline.client.call_log, "提示词三元组必须逐字节一致"
    # 关闭不仅是没有挂起：连一条用于挂起保护的系统水位都不能留下。
    assert core.store.get_state(PENDING_INBOX_KEY) is None
    assert baseline.store.get_state(PENDING_INBOX_KEY) is None
    memory_dir = Path(core.config.paths.memory_dir)
    assert not (memory_dir / "media" / DESCRIPTIONS_FILENAME).exists()
    assert not (memory_dir / "media").exists()
    assert not (memory_dir / "archive").exists()
    extra = sorted(_tree(core) - _tree(baseline))
    assert not extra, f"关闭态不得新增任何文件或目录：{extra}"
    assert _delegate_thread_count() == 0
    assert not [record for record in caplog_records if record.levelno >= logging.WARNING]


def test_mod_host_disabled_is_byte_identical_and_silent(build, caplog):
    """关闭态 1：mod_host.enabled=False —— 即使接线、后端在位也完全不进入代读路径。"""
    # 基线是“宿主开着但未接线代读”的状态：证明仅 mod_host.enabled=False 一个开关即可关闭。
    baseline = build("baseline-modhost-off", mod_host_enabled=True)
    with caplog.at_level(logging.DEBUG):
        _run_one_turn(baseline, _FakeHost(_FakeMediaService()), delegate_read=None)
    baseline_logs = list(caplog.records)
    caplog.clear()

    core = build("modhost-off", mod_host_enabled=False)
    service = _FakeMediaService()
    request = _CountingRequest((REF,))
    with caplog.at_level(logging.DEBUG):
        replies = _run_one_turn(core, _FakeHost(service), delegate_read=request)
    _assert_closed(core, baseline, service, replies, caplog.records, request=request)
    # 与基线相比没有新增任何一条日志（含 INFO/DEBUG）。
    assert [r.getMessage() for r in caplog.records] == [r.getMessage() for r in baseline_logs]


def test_gate_disabled_closes_delegate_read(build, caplog):
    """关闭态 2a：推理闸门（挂钩 8）关闭 → 不挂起、不注入、不探测后端。"""
    baseline = build("baseline-gate-off", mod_host_enabled=True)
    with caplog.at_level(logging.DEBUG):
        _run_one_turn(baseline, _FakeHost(_FakeMediaService()), gate=False, delegate_read=None)
    baseline_logs = list(caplog.records)
    caplog.clear()

    core = build("gate-off", mod_host_enabled=True, gate=False)
    service = _FakeMediaService()
    request = _CountingRequest((REF,))
    with caplog.at_level(logging.DEBUG):
        replies = _run_one_turn(core, _FakeHost(service), gate=False, delegate_read=request)
    _assert_closed(core, baseline, service, replies, caplog.records, request=request)
    assert [r.getMessage() for r in caplog.records] == [r.getMessage() for r in baseline_logs]


def test_inject_disabled_closes_delegate_read(build, caplog):
    """关闭态 2b：动态注入槽位（挂钩 2）关闭 → 代读材料无处可走，整条路径关闭。"""
    baseline = build("baseline-inject-off", mod_host_enabled=True)
    with caplog.at_level(logging.DEBUG):
        _run_one_turn(baseline, _FakeHost(_FakeMediaService()), inject=False, delegate_read=None)
    baseline_logs = list(caplog.records)
    caplog.clear()

    core = build("inject-off", mod_host_enabled=True, inject=False)
    service = _FakeMediaService()
    request = _CountingRequest((REF,))
    with caplog.at_level(logging.DEBUG):
        replies = _run_one_turn(core, _FakeHost(service), inject=False, delegate_read=request)
    _assert_closed(core, baseline, service, replies, caplog.records, request=request)
    assert [r.getMessage() for r in caplog.records] == [r.getMessage() for r in baseline_logs]


def test_no_describe_backend_closes_delegate_read(build, caplog):
    """关闭态 3：无 media.describe 后端 → 能力探测返回 None，零挂起、零线程、零日志。"""
    baseline = build("baseline-no-backend", mod_host_enabled=True)
    with caplog.at_level(logging.DEBUG):
        _run_one_turn(baseline, _FakeHost(_FakeMediaService(available=False)), delegate_read=None)
    baseline_logs = list(caplog.records)
    caplog.clear()

    core = build("no-backend", mod_host_enabled=True)
    service = _FakeMediaService(available=False)
    request = _CountingRequest((REF,))
    with caplog.at_level(logging.DEBUG):
        replies = _run_one_turn(core, _FakeHost(service), delegate_read=request)
    # 允许能力探测（它就是本态的判定依据），但不得走到请求回调、挂起或写盘。
    _assert_closed(core, baseline, service, replies, caplog.records, request=request, probed=True)
    assert service.probes == [MEDIA_DESCRIBE], "只允许一次能力探测，且不得探测第二次"
    assert [r.getMessage() for r in caplog.records] == [r.getMessage() for r in baseline_logs]


def test_no_delegate_request_closes_delegate_read(build, caplog):
    """关闭态 4：接线与后端都在，但本轮没有任何代读请求（返回空 tuple）→ 与基线一致。"""
    baseline = build("baseline-no-request", mod_host_enabled=True)
    with caplog.at_level(logging.DEBUG):
        _run_one_turn(baseline, _FakeHost(_FakeMediaService()), delegate_read=None)
    baseline_logs = list(caplog.records)
    caplog.clear()

    core = build("no-request", mod_host_enabled=True)
    service = _FakeMediaService()
    request = _CountingRequest(())
    with caplog.at_level(logging.DEBUG):
        replies = _run_one_turn(core, _FakeHost(service), delegate_read=request)
    _assert_closed(core, baseline, service, replies, caplog.records, request=request, probed=True, requested=True)
    assert service.probes == [MEDIA_DESCRIBE], "只允许一次能力探测，且不得探测第二次"
    assert [r.getMessage() for r in caplog.records] == [r.getMessage() for r in baseline_logs]


def test_mod_host_adapter_collects_nothing_when_any_switch_is_off(tmp_path, example_yaml_path, caplog):
    """宿主适配层关闭态：不调用任何 mod 钩子、不触碰文件/线程/日志。"""
    for enabled, gate, inject in (
        (False, True, True),
        (True, False, True),
        (True, True, False),
        (False, False, False),
    ):
        cfg = load_config(example_yaml_path, repo_root=tmp_path)
        cfg = replace(
            cfg,
            mod_host=ModHostCfg(enabled=enabled, gate_enabled=gate, inject_enabled=inject),
        )
        host = ModHost(tmp_path, cfg)
        try:
            caplog.clear()
            with caplog.at_level(logging.DEBUG):
                assert host.delegate_read_request(TurnInfo(msg_ids=(1,), text="看图", now=NOW)) == ()
            assert not caplog.records
            assert _delegate_thread_count() == 0
            assert not (tmp_path / "media").exists()
        finally:
            host.close()


def test_closed_state_concurrent_submissions_still_match_baseline(build, caplog):
    """关闭态下的并发提交：不产生代读线程，raw_logs 只增顺序与单线程基线一致。"""
    baseline = build("baseline-concurrent", mod_host_enabled=True)
    with caplog.at_level(logging.DEBUG):
        _run_one_turn(baseline, _FakeHost(_FakeMediaService()), delegate_read=None)
    baseline_logs = list(caplog.records)
    caplog.clear()

    core = build("concurrent-closed", mod_host_enabled=True)
    service = _FakeMediaService()
    request = _CountingRequest(())
    replies: list[str] = []
    coordinator = TurnCoordinator(
        core, base_window=0.05, gate=lambda turn: True, inject=lambda turn: (),
        host=_FakeHost(service), on_reply=replies.append,
        delegate_read=request, delegate_timeout=0.2,
    )
    try:
        threads = [
            threading.Thread(target=coordinator.submit, args=(text,), daemon=True)
            for text in ("第一条", "第二条", "第三条")
        ]
        with caplog.at_level(logging.DEBUG):
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(WAIT)
            coordinator.barrier()
    finally:
        coordinator.close()

    assert not any(thread.is_alive() for thread in threads)
    assert service.calls == []
    assert _delegate_thread_count() == 0
    assert replies == ["ok"]
    # 合批后只允许一次空请求回调：既不拆轮，也不因并发提交而重复挂起。
    assert len(request.calls) == 1
    assert service.probes == [MEDIA_DESCRIBE]
    # 同一轮合批、只一条 assistant、user 行按提交顺序落盘且不重复。
    rows = _rows(core)
    assert [role for role, _text, _refs in rows] == ["user", "user", "user", "assistant"]
    assert sorted(text for role, text, _refs in rows if role == "user") == ["第一条", "第三条", "第二条"]
    assert rows[-1] == ("assistant", "ok", ())
    assert core.client.calls == 1
    memory_dir = Path(core.config.paths.memory_dir)
    assert not (memory_dir / "media" / DESCRIPTIONS_FILENAME).exists()
    assert not (memory_dir / "media").exists()
    assert not (memory_dir / "archive").exists()
    extra = sorted(_tree(core) - _tree(baseline))
    assert not extra, f"并发关闭态不得新增任何文件或目录：{extra}"
    assert not [record for record in caplog.records if record.levelno >= logging.WARNING]
