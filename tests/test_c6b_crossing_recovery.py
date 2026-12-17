"""C6b：宿主生成期间落盘的未答输入，首次跨越标记写失败后仍可恢复。"""

import logging
from contextlib import closing
from threading import Event

import pytest

from app.mod_host import PENDING_INBOX_KEY, OutboundMessage
from app.session import TurnCoordinator
from tests.test_core import _clock, make_core  # noqa: F401


WAIT = 5
SECRET = "sk-" + "private" * 5
OLD = ("先前留言甲", "先前留言乙")
BRIEF = "仅本轮可见的提醒"
FIRST = "首轮宿主发言"
RECOVERED = "重启后的统一补答"
ORDINARY = "普通回合已答复"
AFTER = "普通回复之后的留言"


def _rows(core):
    return [(row.role, row.text) for row in core.raw_log.read_all()]


def _timeline(dynamic):
    _, start, body = dynamic.partition("&lt;catchup_timeline&gt;")
    timeline, end, _ = body.partition("&lt;/catchup_timeline&gt;")
    assert start and end
    return timeline


def _fail_first_crossing(core, monkeypatch, *, catchup, backlog, late, sent):
    entered, release, failed = Event(), Event(), Event()
    gated, errors = [], []
    chat, write = core.client.chat, core.store.set_state

    def blocked_chat(**kwargs):
        entered.set()
        if not release.wait(WAIT):
            raise TimeoutError("宿主生成未获放行")
        return chat(**kwargs)

    def deny(turn):
        gated.append(turn.text)
        return False

    def fail_once(key, value):
        # 只在存储边界注入一次故障；不解析标记，也不干预随后的重试或清理。
        if key == f"{PENDING_INBOX_KEY}.proactive_ids" and value and not failed.is_set():
            failed.set()
            raise OSError(SECRET)
        return write(key, value)

    users = [("user", text) for text in (*backlog, *late)]
    with monkeypatch.context() as patch:
        patch.setattr(core.client, "chat", blocked_chat)
        with closing(TurnCoordinator(core, base_window=0, gate=deny, on_error=errors.append)) as coord:
            for text in backlog:
                coord.submit(text)
            coord.barrier()
            assert gated == list(backlog) and core.client.calls == 0
            patch.setattr(core.store, "set_state", fail_once)
            if catchup:
                future = coord._enqueue_catchup(dispatch=sent.append)
            else:
                future = coord._enqueue_proactive(BRIEF, dispatch=sent.append)
            try:
                assert entered.wait(WAIT)
                for text in late:
                    coord.submit(text)
                assert _rows(core) == users
                prefix = core.raw_log.path.read_bytes()
                assert gated == list(backlog) and not future.done() and not sent
                assert not failed.is_set()
            finally:
                release.set()
            result = future.result(WAIT)
            coord.barrier()

    assert failed.is_set(), "未命中首次非空跨越标记写入"
    assert gated == [*backlog, *late] and not errors
    (_, history, dynamic), = core.client.call_log
    assert all(text not in dynamic and all(text not in row["text"] for row in history) for text in late)
    if catchup:
        timeline = _timeline(dynamic)
        assert all(timeline.count(text) == 1 for text in backlog)
        assert sorted(backlog, key=timeline.index) == list(backlog)
    else:
        assert dynamic.count(BRIEF) == 1

    # 允许先预留失败而安全拒绝，也允许提交后修复；回执、派发必须与实际落盘一致。
    rows = _rows(core)
    committed = rows == [*users, ("assistant", FIRST)]
    assert result is committed
    assert sent == ([OutboundMessage(FIRST)] if committed else [])
    if committed:
        assert core.raw_log.path.read_bytes().startswith(prefix)
    else:
        assert rows == users and core.raw_log.path.read_bytes() == prefix
    return committed


@pytest.mark.parametrize(
    "catchup,backlog",
    [(True, OLD), (False, ()), (False, OLD)],
    ids=["catchup", "proactive-empty", "proactive-pending"],
)
@pytest.mark.parametrize(
    "late,ordinary_boundary",
    [
        (("晚到留言甲",), False),
        (("晚到留言甲", "晚到留言乙", "晚到留言丙"), False),
        (("晚到留言甲",), True),
    ],
    ids=["single", "fifo", "ordinary-boundary"],
)
def test_restart_after_first_crossing_write_failure(
    make_core, monkeypatch, caplog, catchup, backlog, late, ordinary_boundary,
):
    core = make_core(replies=(FIRST, RECOVERED), clock=_clock)
    sent = []
    caplog.clear()
    committed = _fail_first_crossing(
        core, monkeypatch, catchup=catchup, backlog=backlog, late=late, sent=sent,
    )
    # 主动发言不确认旧积压；只有真正提交的补课可以截掉旧前缀。
    pending = late if catchup and committed else (*backlog, *late)
    if ordinary_boundary:
        # 模拟普通回复已落盘但水位尚未更新。预留失败时它还会复用未提交的回复 ID。
        core.commit(None, ORDINARY)
        core.ingest_user(AFTER, None)
        pending = (AFTER,)

    before = core.raw_log.path.read_bytes()
    rows = _rows(core)
    delivered = list(sent)
    with closing(TurnCoordinator(core, gate=lambda turn: True)) as restored:
        assert restored._enqueue_catchup(dispatch=sent.append).result(WAIT) is True
        assert restored._enqueue_catchup(dispatch=sent.append).result(WAIT) is False
    with closing(TurnCoordinator(core, gate=lambda turn: True)) as restarted:
        assert restarted._enqueue_catchup(dispatch=sent.append).result(WAIT) is False

    assert core.client.calls == 2
    timeline = _timeline(core.client.call_log[-1][2])
    assert all(timeline.count(text) == 1 for text in pending)
    assert sorted(pending, key=timeline.index) == list(pending)
    assert all(text not in timeline for _, text in rows if text not in pending)
    assert FIRST not in timeline and BRIEF not in timeline
    assert sent == [*delivered, OutboundMessage(RECOVERED)]
    assert core.raw_log.path.read_bytes().startswith(before)
    assert _rows(core) == [*rows, ("assistant", RECOVERED)]
    assert core.store.get_state(PENDING_INBOX_KEY) == "0"
    warning, = caplog.records
    assert warning.levelno >= logging.WARNING and warning.exc_info is None
    assert all(text not in caplog.text for text in (SECRET, BRIEF, FIRST, RECOVERED, ORDINARY, AFTER, *backlog, *late))
