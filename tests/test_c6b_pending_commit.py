"""普通回合只有在 assistant 行成功落盘后才能确认此前积压。"""

from contextlib import closing
from threading import Event

import pytest

from app.core import CoreError
from app.mod_host import PENDING_INBOX_KEY, OutboundMessage
from app.rawlog import RawLogError
from app.session import TurnCoordinator
from tests.test_core import _clock, make_core  # noqa: F401


WAIT = 5
MARKERS = f"{PENDING_INBOX_KEY}.proactive_ids"
OLD = "离线时的留言"
NEW = "放行后的输入"


def _state(core):
    return core.store.get_state(PENDING_INBOX_KEY), core.store.get_state(MARKERS)


def _rows(core):
    return [(row.role, row.text) for row in core.raw_log.read_all()]


def _recover(coord, core, sent, *, restarted):
    assert coord._enqueue_catchup(dispatch=sent.append).result(WAIT) is True
    assert coord._enqueue_catchup(dispatch=sent.append).result(WAIT) is False
    dynamic = core.client.call_log[-1][2]
    timeline = dynamic.split("&lt;catchup_timeline&gt;", 1)[1].split("&lt;/catchup_timeline&gt;", 1)[0]
    assert timeline.count(OLD) == 1
    if restarted:
        # 重建时，水位之后未落回复的普通输入也仍是未答行。
        assert timeline.count(NEW) == 1
        assert timeline.index(OLD) < timeline.index(NEW)
    assert all(text not in timeline for text in ("已答问题", "历史答复", "独立发言"))
    assert sent == [OutboundMessage("独立发言"), OutboundMessage("补答")]


@pytest.mark.parametrize(
    "outcome,restart",
    [(mode, restart) for mode in ("generate", "cancel", "append") for restart in (False, True)]
    + [("success", False)],
)
def test_pending_ack_requires_ordinary_reply_commit(make_core, monkeypatch, outcome, restart):
    replies = ("独立发言", "补答") if outcome == "generate" else ("独立发言", "普通答复", "补答")
    core = make_core(replies=replies, clock=_clock)
    history = [("user", "已答问题"), ("assistant", "历史答复")]
    for role, text in history:
        core.raw_log.append(role, text)
    sent, delivered, errors = [], [], []
    clears = []
    write = core.store.set_state

    def record(key, value):
        write(key, value)
        if (key, value) in ((PENDING_INBOX_KEY, "0"), (MARKERS, "")):
            clears.append((key, value))

    monkeypatch.setattr(core.store, "set_state", record)
    with closing(TurnCoordinator(
        core, base_window=0, gate=lambda turn: turn.text != OLD,
        on_reply=delivered.append, on_error=errors.append,
    )) as coord:
        coord.submit(OLD)
        coord.barrier()
        assert coord._enqueue_proactive("内部提醒", dispatch=sent.append).result(WAIT) is True
        assert sent == [OutboundMessage("独立发言")]
        assert _state(core) == ("3", "4")
        before = core.raw_log.path.read_bytes()
        generate, append = core.generate, core.raw_log.append
        generated = Event()
        at_append = []

        def controlled(ctx, *, cancel):
            if outcome == "generate":
                raise CoreError("生成失败")
            reply = generate(ctx, cancel=cancel)
            if outcome == "cancel":
                generated.set()
                if not cancel.wait(WAIT):
                    raise TimeoutError("未收到取消信号")
            return reply

        def checked_append(role, text, **kwargs):
            if role == "assistant":
                at_append.append(_state(core))
                if outcome == "append":
                    raise RawLogError("写入失败")
            return append(role, text, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(core, "generate", controlled)
            patch.setattr(core.raw_log, "append", checked_append)
            coord.submit(NEW)
            if outcome == "cancel":
                assert generated.wait(WAIT)
            coord.barrier(abort=outcome == "cancel")

        expected = [*history, ("user", OLD), ("assistant", "独立发言"), ("user", NEW)]
        assert core.raw_log.path.read_bytes().startswith(before)
        assert errors == {"generate": ["生成失败"], "append": ["写入失败"]}.get(outcome, [])
        assert at_append == ([("3", "4")] if outcome in ("append", "success") else [])
        if outcome == "success":
            assert delivered == ["普通答复"]
            expected.append(("assistant", "普通答复"))
            assert _rows(core) == expected
            assert _state(core) == ("0", "")
            assert coord._enqueue_catchup(dispatch=sent.append).result(WAIT) is False
        else:
            assert not delivered and not clears
            assert _rows(core) == expected
            assert _state(core) == ("3", "4")
            assert 3 in coord._pending and coord._pending_max == 3
            assert coord._pending_crossings == {4: 0}
            before = core.raw_log.path.read_bytes()
            if not restart:
                _recover(coord, core, sent, restarted=False)
            expected.append(("assistant", "补答"))

    if restart:
        with closing(TurnCoordinator(core, gate=lambda turn: True)) as restored:
            _recover(restored, core, sent, restarted=True)
    assert _state(core) == ("0", "")
    with closing(TurnCoordinator(core, gate=lambda turn: True)) as restarted:
        assert restarted._enqueue_catchup(dispatch=sent.append).result(WAIT) is False
    assert clears.count((PENDING_INBOX_KEY, "0")) == clears.count((MARKERS, "")) == 1
    assert core.raw_log.path.read_bytes().startswith(before)
    assert _rows(core) == expected
    assert core.client.calls == (2 if outcome in ("generate", "success") else 3)
