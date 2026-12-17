"""C3 与 PLAN §11.19 并存：代读挂起/降级也不得让换页越过最早未答行。

本文件补的是**集成边界**，而不是重复 test_c3_purify_placeholder.py 的单元断言：
真实 ``TurnCoordinator``、真实 SQLite ``pending_inbox`` 水位、真实 raw_logs 与真实
``MemoryPager`` 串起来验证：挂起期间新增输入已落盘且并入同一轮，期间不翻页；回复落盘
前水位仍覆盖最早未答行；超时降级不会让 floor 消失；重启后的 pending 恢复不丢、不重、
不乱序；C3 的短描述/占位本身不改变 floor 计算。

全部离线、tmp_path 隔离、FakeClient/FakeEmbedder/Fake 媒体后端；不读写仓库根 memory/
与 data/，不新增 skip/xfail，不放宽任何既有断言。
"""

from __future__ import annotations

import json
import threading
import time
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
from app.media_descriptions import (
    MACHINE_GENERATED_NOTE,
    NO_DESCRIPTION_MARK,
    PURIFY_MEDIA_PLACEHOLDER,
    MediaDescriptionLog,
)
from app.memory_pager import MemoryPager
from app.mod_host import PENDING_INBOX_KEY, OutboundMessage
from app.rawlog import RawLog
from app.retrieval import Retriever
from app.session import (
    DELEGATE_READ_PLACEHOLDER,
    DELEGATE_READ_UNTRUSTED_NOTE,
    TurnCoordinator,
)
from app.store import Store

NOW = 1765121400
WAIT = 5
REF = "media/a.png"
LATE_REF = "media/b.png"


def _clock() -> int:
    return NOW


class _FakeMediaService:
    """Hook-10（``media.describe``）替身：能力探测 + 可阻塞的脚本后端。"""

    def __init__(self, describe=None, *, available: bool = True) -> None:
        self._available = available
        self._describe = describe if describe is not None else (lambda ref: "一张白底截图")
        self.calls: list[str] = []

    def has(self, name: str) -> bool:
        return self._available and name == MEDIA_DESCRIBE

    def describe(self, ref: str) -> str:
        self.calls.append(ref)
        return self._describe(ref)


class _FakeHost:
    def __init__(self, service: _FakeMediaService) -> None:
        self.media_service = service

    def collect_outbound(self) -> tuple:
        return ()


class _CountingPager(MemoryPager):
    """真实分页器，只额外记录调用，便于钉死“挂起期间绝不翻页”。"""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.evict_calls = 0

    def evict(self, *, force: bool = False):
        self.evict_calls += 1
        return super().evict(force=force)


class _NoIOStore(Store):
    """分页延后时连一次状态查询都不应发生之外的副作用由归档/客户端断言覆盖。

    这里只负责在翻页前把窗口压过硬阈值，不伪造任何 floor。
    """


@pytest.fixture
def build(tmp_path, example_yaml_path):
    stores: list[Store] = []

    def make(name: str = "c3-floor", *, replies=("ok", "重启补答"), descriptions=None):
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
            # 开启态：宿主三个开关全开，代读挂起/降级路径才真正进入第 8 挂钩闸门。
            mod_host=ModHostCfg(enabled=True, gate_enabled=True, inject_enabled=True),
            paths=replace(cfg.paths, memory_dir=str(root / "memory")),
        )
        raw_log = RawLog(profiles / "raw_logs.jsonl", clock=_clock)
        store = Store(root / "episodic.db", categories=cfg.pager.categories, clock=_clock)
        stores.append(store)
        retriever = Retriever(
            store=store, embedder=FakeEmbedder(8), retrieval_cfg=cfg.retrieval, clock=_clock,
        )
        context_builder = ContextBuilder(
            raw_log=raw_log, store=store, retriever=retriever, memory_dir=profiles,
            timezone_name=cfg.timezone, clock=_clock, media_placeholder=True,
        )
        pager = _CountingPager(
            raw_log=raw_log, store=store, embedder=FakeEmbedder(8), client=FakeClient(["[]"]),
            config=cfg, clock=_clock, purify_instruction=PURIFY_INSTRUCTION,
            descriptions=descriptions,
        )
        core = CompanionCore(
            config=cfg, raw_log=raw_log, store=store, retriever=retriever,
            context_builder=context_builder, client=FakeClient(replies), pager=pager,
            purify_client=FakeClient(["[]"]), clock=_clock,
        )
        return core

    yield make
    for store in stores:
        store.close()


def _rows(core):
    return [(row.msg_id, row.role, row.text) for row in core.raw_log.read_all()]


def _coordinator(core, host, **kwargs):
    replies: list[str] = []
    coordinator = TurnCoordinator(
        core, base_window=0.05, gate=lambda turn: True, inject=lambda turn: (),
        host=host, on_reply=replies.append, **kwargs,
    )
    return coordinator, replies


def _request(refs=(REF,)):
    return lambda turn: tuple(refs)


def _force_paging(core):
    cfg = core.pager._config
    core.pager._config = replace(
        cfg, window=replace(cfg.window, hard_limit_tokens=1, evict_target_tokens=1),
    )


def _timeline(dynamic: str) -> str:
    _, start, body = dynamic.partition("&lt;catchup_timeline&gt;")
    timeline, end, _ = body.partition("&lt;/catchup_timeline&gt;")
    assert start and end
    return timeline


def test_suspension_merges_new_rows_and_defers_paging_until_they_are_answered(build):
    """方案丙挂起：新行已落 raw_logs、合批不拆轮；落答前 evict 因 pending_floor 延后。"""
    core = build("suspend")
    started = threading.Event()
    release = threading.Event()

    def blocking_describe(ref: str) -> str:
        started.set()
        release.wait(WAIT)
        return "一张白底截图"

    service = _FakeMediaService(blocking_describe)
    # 上限须覆盖挂起期间的合批、手动 evict 与断言；20s 硬上限不变。
    coordinator, replies = _coordinator(
        core, _FakeHost(service), delegate_read=_request(), delegate_timeout=4.0,
    )
    try:
        coordinator.submit("第一条", media=[REF])
        coordinator.flush()
        assert started.wait(WAIT), "代读挂起未开始"

        # 挂起入口：本批已落盘，还没有任何 assistant 行，也绝不伪造 user 行。
        assert _rows(core) == [(1, "user", "第一条")]

        # 挂起期间并发提交两个新输入：都落盘、都进本轮缓冲，不另开一轮、不翻页。
        threads = [
            threading.Thread(target=coordinator.submit, args=(text,), daemon=True)
            for text in ("第二条", "第三条")
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(WAIT)
        assert not any(thread.is_alive() for thread in threads)
        assert core.client.calls == 0
        assert core.pager.evict_calls == 0, "挂起期间不得翻页"
        # 第一行已经建立挂起保护水位；期间合批的新行由同一个最早未答行覆盖。
        assert core.store.get_state(PENDING_INBOX_KEY) == "1"
        assert coordinator._delegate_pending == {1, 2, 3}
        assert _rows(core) == [
            (1, "user", "第一条"), (2, "user", "第二条"), (3, "user", "第三条"),
        ]

        # §11.19 并存：存在未答输入时游标不得越过最早未答行，换页整体延后、零副作用。
        _force_paging(core)
        before = core.store.get_active_cursor()
        result = core.pager.evict(force=True)
        # 挂起期间窗口里全是未答 user 行：既没有可用的 ``assistant → user`` 切点，切点也无从
        # 越过最早未答行，因此分页被整体延后（no_boundary 或 pending_floor）。两种延后都必须
        # 满足 §11.19：游标一个字节不动、不归档、不提纯。
        assert result.skipped is True
        assert result.reason in {"pending_floor", "no_boundary"}
        assert result.cut is None and result.backup_path is None and result.evicted_count == 0
        assert core.store.get_active_cursor() == before
        assert [row.msg_id for row in core.raw_log.active_window(before)] == [1, 2, 3]
        assert not (Path(core.config.paths.memory_dir) / "archive").exists()

        release.set()
        coordinator.barrier()
    finally:
        release.set()
        coordinator.close()

    # 一轮回复覆盖全部三行；回复落盘后才允许自动翻页。
    # 挂起期间手动调用了一次 evict(force=True)（被 pending_floor 拒绝），
    # 回复落盘后协调器自动调用一次，因此总计两次。
    assert _rows(core) == [
        (1, "user", "第一条"), (2, "user", "第二条"), (3, "user", "第三条"),
        (4, "assistant", "ok"),
    ]
    assert core.client.calls == 1
    assert replies == ["ok"]
    assert core.pager.evict_calls == 2
    assert core.store.get_state(PENDING_INBOX_KEY) == "0"
    assert coordinator._delegate_pending == set()
    # 本轮合并后的 query 含全部三条原文，且没有代读材料被写进 raw_logs。
    system_instruction, history, user_text = core.client.call_log[-1]
    # C0 合批契约：joined 只作检索 query；窗口以 user 行结尾时 window[:-1] 进 history、
    # final_user_text 只取 window[-1]（context_builder），因此三条原文分布在 history 与 user_text。
    # 在合集上校验：不丢、不重、不乱序。
    payload = "\n".join(row["text"] for row in history) + "\n" + user_text
    positions = [payload.index(text) for text in ("第一条", "第二条", "第三条")]
    for text in ("第一条", "第二条", "第三条"):
        assert payload.count(text) == 1
    assert positions[0] < positions[1] < positions[2]
    # 三条原文均不在静态头；代读注入块（经第 2 挂钩）只进 user_text，不进任何 history 行。
    for text in ("第一条", "第二条", "第三条"):
        assert text not in system_instruction
    assert DELEGATE_READ_UNTRUSTED_NOTE in user_text
    assert all(DELEGATE_READ_UNTRUSTED_NOTE not in row["text"] for row in history)
    assert DELEGATE_READ_PLACEHOLDER not in system_instruction
    assert all("机器生成，非原文" not in row["text"] for row in history)


def test_timeout_degradation_keeps_pending_floor_and_restart_recovers_in_order(build):
    """降级只注入客观占位；floor 不因降级消失；重启 pending 恢复不丢不重不乱序。"""
    core = build("timeout", replies=("ok", "重启补答"))
    started = threading.Event()
    release = threading.Event()

    def never_finishes(ref: str) -> str:
        started.set()
        release.wait(WAIT)
        return "迟到的描述"

    service = _FakeMediaService(never_finishes)
    coordinator, replies = _coordinator(
        core, _FakeHost(service), delegate_read=_request(), delegate_timeout=0.2,
    )
    try:
        coordinator.submit("看这个", media=[REF])
        coordinator.flush()
        assert started.wait(WAIT)
        coordinator.submit("挂起期间的新留言")
        time.sleep(0.1)
        assert _rows(core) == [(1, "user", "看这个"), (2, "user", "挂起期间的新留言")]
        coordinator.barrier()
    finally:
        release.set()
        coordinator.close()

    assert replies == ["ok"]
    assert core.store.get_state(PENDING_INBOX_KEY) == "0"
    system_instruction, _history, user_text = core.client.call_log[-1]
    assert DELEGATE_READ_PLACEHOLDER in user_text
    assert DELEGATE_READ_PLACEHOLDER not in system_instruction
    for forged in ("我看了", "已读完", "我看完了"):
        assert forged not in user_text
    assert _rows(core) == [
        (1, "user", "看这个"), (2, "user", "挂起期间的新留言"), (3, "assistant", "ok"),
    ]
    # 正常回复已覆盖本批，水位归零；此时再人为制造一条“挂起/降级期间遗留”的未答行，
    # 验证降级文本本身不影响 floor 计算，且延后后重启能按序补答一次。
    core.ingest_user("降级后仍未答的留言", None)
    core.store.set_state(PENDING_INBOX_KEY, "4")
    _force_paging(core)
    before = core.store.get_active_cursor()
    outcome = core.pager.evict(force=True)
    # §11.19 并存：窗口里唯一可行切点落在未答行之前（切点 msg_id=3 < 最早未答行 4），因此
    # 本轮允许换页；但无论是否换页，游标都绝不能越过最早未答行，降级文本也不改变 floor。
    assert outcome.cut is None or outcome.cut.cut_msg_id < 4
    cursor_after = core.store.get_active_cursor()
    assert before <= cursor_after < 4
    assert 4 in [row.msg_id for row in core.raw_log.active_window(cursor_after)]
    log_before = core.raw_log.path.read_bytes()

    sent: list[OutboundMessage] = []
    restarted = TurnCoordinator(core, base_window=0, gate=lambda turn: True)
    try:
        assert restarted._enqueue_catchup(dispatch=sent.append).result(WAIT) is True
        assert restarted._enqueue_catchup(dispatch=sent.append).result(WAIT) is False
    finally:
        restarted.close()
    again = TurnCoordinator(core, base_window=0, gate=lambda turn: True)
    try:
        assert again._enqueue_catchup(dispatch=sent.append).result(WAIT) is False
    finally:
        again.close()

    assert core.client.calls == 2
    timeline = _timeline(core.client.call_log[-1][2])
    assert timeline.count("降级后仍未答的留言") == 1
    assert "看这个" not in timeline and "挂起期间的新留言" not in timeline
    assert sent == [OutboundMessage("重启补答")]
    assert core.store.get_state(PENDING_INBOX_KEY) == "0"
    assert core.raw_log.path.read_bytes().startswith(log_before)  # raw_logs 只增不改
    assert _rows(core) == [
        (1, "user", "看这个"), (2, "user", "挂起期间的新留言"), (3, "assistant", "ok"),
        (4, "user", "降级后仍未答的留言"), (5, "assistant", "重启补答"),
    ]


def test_pending_restart_with_media_rows_restores_without_duplication_or_reorder(build):
    """带 media_refs 的未答行跨重启恢复：不重复写 user 行，窗口顺序不变，只补答一次。"""
    core = build("restart-media", replies=("首次回答", "重启补答"))
    # 模拟挂起/降级期间进程退出：两条 user（其一携带媒体）已落盘但从未得到回复。
    core.ingest_user("挂起时的媒体留言", [REF])
    core.ingest_user("挂起时的文字留言", None)
    core.store.set_state(PENDING_INBOX_KEY, "1")
    _force_paging(core)
    # 两条未答 user 行之间没有 ``assistant → user`` 切点，分页同样被整体延后（no_boundary 或
    # pending_floor）：游标一个字节都不动，不归档、不提纯。
    deferred = core.pager.evict(force=True)
    assert deferred.skipped is True and deferred.cut is None and deferred.backup_path is None
    assert core.store.get_active_cursor() == 0
    before_rows = _rows(core)
    log_before = core.raw_log.path.read_bytes()

    sent: list[OutboundMessage] = []
    coordinator = TurnCoordinator(core, base_window=0, gate=lambda turn: True)
    try:
        assert coordinator._enqueue_catchup(dispatch=sent.append).result(WAIT) is True
        assert coordinator._enqueue_catchup(dispatch=sent.append).result(WAIT) is False
    finally:
        coordinator.close()

    assert _rows(core) == [*before_rows, (3, "assistant", "首次回答")]
    assert core.raw_log.path.read_bytes().startswith(log_before)
    assert core.store.get_state(PENDING_INBOX_KEY) == "0"
    assert sent == [OutboundMessage("首次回答")]
    timeline = _timeline(core.client.call_log[-1][2])
    assert timeline.count("挂起时的媒体留言") == 1
    assert timeline.count("挂起时的文字留言") == 1
    assert timeline.index("挂起时的媒体留言") < timeline.index("挂起时的文字留言")

    # 第二次重启：没有重复补课、没有重复或乱序的 user 行。
    sent2: list[OutboundMessage] = []
    second = TurnCoordinator(core, base_window=0, gate=lambda turn: True)
    try:
        assert second._enqueue_catchup(dispatch=sent2.append).result(WAIT) is False
    finally:
        second.close()
    assert sent2 == []
    assert core.client.calls == 1
    assert _rows(core) == [*before_rows, (3, "assistant", "首次回答")]


def _seed_for_floor(raw: RawLog) -> None:
    raw.append("user", "这张图里是什么", media_refs=[REF])
    raw.append("assistant", "收到")
    raw.append("user", "下一句")
    raw.append("assistant", "好的")
    raw.append("user", "再一句")


def test_descriptions_and_placeholders_do_not_change_floor_decision(build, tmp_path):
    """控制组：同样的未答水位，注入/不注入 C3 描述日志，floor 判定与游标完全一致。"""
    log = MediaDescriptionLog(tmp_path / "desc-log", clock=lambda: 1)
    log.append(ref=REF, kind="image", text="一张白底截图")
    plain = build("floor-plain")
    described = build("floor-described", descriptions=log)
    for core in (plain, described):
        _seed_for_floor(core.raw_log)
        core.store.set_state(PENDING_INBOX_KEY, "1")
        _force_paging(core)

    plain_result = plain.pager.evict(force=True)
    described_result = described.pager.evict(force=True)

    for core, result in ((plain, plain_result), (described, described_result)):
        assert result.skipped is True and result.reason == "pending_floor"
        assert result.cut is None and result.backup_path is None
        assert core.store.get_active_cursor() == 0
        assert [row.msg_id for row in core.raw_log.active_window(0)] == [1, 2, 3, 4, 5]
        assert not (Path(core.config.paths.memory_dir) / "archive").exists()
        # 直接调 pager.evict(force=True)，不经协调器自动翻页；evict_calls 只记录这一次。
        assert core.pager.evict_calls == 1
    assert plain_result == described_result


def test_placeholder_material_does_not_move_cursor_when_floor_is_zero(build, tmp_path):
    """无未答输入时 C3 占位原料正常参与提纯；游标只按既有切点推进，不被描述改变。"""
    log = MediaDescriptionLog(tmp_path / "desc-log-ok", clock=lambda: 1)
    log.append(ref=REF, kind="image", text="一张白底截图")
    core = build("floor-open", replies=("ok",), descriptions=log)
    # 让分页真正成功，需要一个返回合法空事实数组的提纯客户端。
    core.pager._client = FakeClient(["[]"])
    _seed_for_floor(core.raw_log)
    _force_paging(core)

    result = core.pager.evict(force=True)

    assert result.skipped is False and result.reason == "ok"
    assert result.cut is not None
    # 游标只按既有切点推进：它等于本次切点，且永远落在最后一行之前（描述日志不改变切点）。
    assert core.store.get_active_cursor() == result.cut.cut_msg_id
    assert result.cut.cut_msg_id < 5
    material = core.pager._client.call_log[-1][2]
    placeholder_lines = [line for line in material.splitlines() if line.startswith(PURIFY_MEDIA_PLACEHOLDER)]
    assert len(placeholder_lines) == 1
    assert "一张白底截图" in placeholder_lines[0] and MACHINE_GENERATED_NOTE in placeholder_lines[0]
    assert NO_DESCRIPTION_MARK not in placeholder_lines[0]
    for claim in ("我看了", "我听到了", "已查看"):
        assert claim not in material
    # raw_logs 与描述文件都只增：归档不携带原件，描述文件仍是追加态。
    assert [row.msg_id for row in core.raw_log.active_window(2)] == [3, 4, 5]
    records = log.read_all()
    assert len(records) == 1 and records[0].text == "一张白底截图"
