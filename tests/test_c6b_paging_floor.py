"""C6b：存在未答跨越输入时，分页游标不得越过最早未答行。

审查复现的形状（真实分页切点）：补课生成期间落盘甲、乙，补课回复落盘后在派发回调里
提交丙；闸门放行甲、拒绝乙丙。窗口里唯一的 ``assistant → user`` 切点正是
「补课回复 → 丙」，因此 ``pager.evict()`` 会把乙随补课回复一起移出活动窗口；重启后
``_restore_pending`` 虽能从全量日志恢复乙丙，但 ``_host_history`` 因活动窗口缺乙会
拒绝整个补课请求，积压永久无法补答。

本文件钉死三条：
1. 切点会越过最早未答行时，**延后分页**（不写归档、不提纯、不推进游标）；
2. 延后之后**重启仍可补答**，乙丙按序各答一次，且不伪造 user 行；
3. 没有未答输入时，分页行为与既有一致（控制组，防止把分页整体锁死）。
"""

from __future__ import annotations

from contextlib import closing
from dataclasses import replace

import pytest

from app.config import ModHostCfg
from app.mod_host import PENDING_INBOX_KEY
from app.session import TurnCoordinator
from tests.test_core import _clock, make_core  # noqa: F401

WAIT = 5
MARKERS = f"{PENDING_INBOX_KEY}.proactive_ids"
FIRST = "首轮宿主发言"
RECOVERED = "重启后的统一补答"
JIA = "先前留言甲"
YI = "先前留言乙"
BING = "派发期间的留言丙"


def _rows(core):
    return [(row.role, row.text) for row in core.raw_log.read_all()]


def _timeline(dynamic):
    _, start, body = dynamic.partition("&lt;catchup_timeline&gt;")
    timeline, end, _ = body.partition("&lt;/catchup_timeline&gt;")
    assert start and end
    return timeline


def _seed(core, *, pending: bool = True):
    """甲、乙在补课生成期间落盘；补课回复覆盖到甲；丙在派发回调里落盘。"""
    core.raw_log.append("user", JIA)       # 1 —— 已被补课回复覆盖
    core.raw_log.append("user", YI)        # 2 —— 最早未答
    core.raw_log.append("assistant", FIRST)  # 3 —— 补课回复（跨越标记 3:1）
    core.raw_log.append("user", BING)      # 4 —— 派发期间的新留言
    core.store.set_state(MARKERS, "3:1")
    core.store.set_state(PENDING_INBOX_KEY, "2" if pending else "0")


def _open_host_gate(core):
    """把分页器配置切到「宿主 + 闸门全开」。

    Stage 2 起延后分页只对**开启态**生效：闸门/宿主已关闭时残留的持久化 ``pending_inbox``
    水位不得再推迟分页（否则会永久锁死活动窗口，见 tests/test_c6b_paging_closed.py）。
    因此本文件验证延后契约的用例必须显式打开开关；``core.config`` 保持原样，
    不改变协调器/补课链路的行为。
    """
    cfg = core.pager._config
    core.pager._config = replace(
        cfg, mod_host=ModHostCfg(enabled=True, gate_enabled=True, inject_enabled=True),
    )


def _force_paging(core):
    """让窗口确实越过硬阈值，且唯一可行切点就是「补课回复 → 丙」。"""
    cfg = core.pager._config
    core.pager._config = replace(
        cfg, window=replace(cfg.window, hard_limit_tokens=1, evict_target_tokens=1),
    )


def test_evict_defers_when_the_cut_would_drop_the_earliest_unanswered_row(make_core):
    core = make_core(replies=(RECOVERED,), clock=_clock)
    _seed(core)
    _open_host_gate(core)
    _force_paging(core)
    before = core.store.get_active_cursor()

    result = core.pager.evict()

    assert result.skipped is True
    assert result.reason == "pending_floor"
    assert result.cut is None and result.evicted_count == 0
    assert result.backup_path is None
    # 游标一个字节都没动：最早未答行仍留在活动窗口里。
    assert core.store.get_active_cursor() == before
    window_ids = [row.msg_id for row in core.raw_log.active_window(core.store.get_active_cursor())]
    assert window_ids == [1, 2, 3, 4]
    # 延后不得产生归档或提纯副作用。
    assert not (core.raw_log.path.parent / "archive").exists()


def test_restart_after_deferred_paging_still_answers_the_backlog_once(make_core):
    core = make_core(replies=(RECOVERED,), clock=_clock)
    _seed(core)
    _open_host_gate(core)
    _force_paging(core)
    assert core.pager.evict().reason == "pending_floor"

    rows_before = _rows(core)
    log_before = core.raw_log.path.read_bytes()
    sent = []

    with closing(TurnCoordinator(core, base_window=0, gate=lambda turn: True)) as restarted:
        assert restarted._enqueue_catchup(dispatch=sent.append).result(WAIT) is True
        # 补答之后积压清空，同一协调器不再重复补课。
        assert restarted._enqueue_catchup(dispatch=sent.append).result(WAIT) is False

    assert core.client.calls == 1
    timeline = _timeline(core.client.call_log[-1][2])
    assert timeline.count(YI) == 1 and timeline.count(BING) == 1
    assert timeline.index(YI) < timeline.index(BING)
    assert JIA not in timeline and FIRST not in timeline
    # 不伪造 user 行：只多出一条 assistant 主动发言。
    assert _rows(core) == [*rows_before, ("assistant", RECOVERED)]
    assert core.raw_log.path.read_bytes().startswith(log_before)
    assert core.store.get_state(PENDING_INBOX_KEY) == "0"


def test_evict_still_advances_when_no_input_is_unanswered(make_core):
    """控制组：没有未答输入时不得把分页整体锁死。"""
    core = make_core(replies=(RECOVERED,), clock=_clock)
    _seed(core, pending=False)
    _force_paging(core)
    before = core.store.get_active_cursor()

    result = core.pager.evict()

    assert result.reason != "pending_floor"
    assert core.store.get_active_cursor() > before
    assert 2 not in [row.msg_id for row in core.raw_log.active_window(core.store.get_active_cursor())]
