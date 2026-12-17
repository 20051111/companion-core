"""宿主生成快照之后落盘、提交之后才过闸的输入，重启后仍应可补答。"""

import logging
from contextlib import closing
from threading import Event

import pytest

from app.mod_host import PENDING_INBOX_KEY, OutboundMessage
from app.rawlog import RawLogError
from app.session import TurnCoordinator
from tests.test_core import _clock, make_core  # noqa: F401


WAIT = 5
OLD = "先前的离线留言"
LATE = "生成期间的新留言"
MARKERS = f"{PENDING_INBOX_KEY}.proactive_ids"


def _rows(core):
    return [(row.role, row.text) for row in core.raw_log.read_all()]


def _timeline(dynamic):
    body = dynamic.split("&lt;catchup_timeline&gt;", 1)[1]
    timeline, end, _ = body.partition("&lt;/catchup_timeline&gt;")
    assert end
    return timeline


@pytest.mark.parametrize("catchup", [False, True], ids=["proactive", "catchup"])
def test_restart_recovers_input_logged_during_host_generation(make_core, monkeypatch, catchup):
    core = make_core(replies=("首轮发言", "重启后补答"), clock=_clock)
    entered, release = Event(), Event()
    old_saved, late_saved = Event(), Event()
    late_id = 2 if catchup else 1
    expected = [("user", OLD)] if catchup else []
    sent, gated = [], []
    generate = core._generate_host_turn
    write = core.store.set_state

    def blocked(request, **kwargs):
        entered.set()
        if not release.wait(WAIT):
            raise TimeoutError("宿主生成未获放行")
        return generate(request, **kwargs)

    def deny(turn):
        gated.append(turn.text)
        return False

    def record(key, value):
        write(key, value)
        if key == PENDING_INBOX_KEY:
            if value == str(late_id):
                late_saved.set()
            elif catchup and value == "1":
                old_saved.set()

    with monkeypatch.context() as patch:
        patch.setattr(core, "_generate_host_turn", blocked)
        patch.setattr(core.store, "set_state", record)
        with closing(TurnCoordinator(core, base_window=0, gate=deny)) as coordinator:
            try:
                if catchup:
                    coordinator.submit(OLD)
                    assert old_saved.wait(WAIT)
                    future = coordinator._enqueue_catchup(dispatch=sent.append)
                else:
                    future = coordinator._enqueue_proactive("内部提醒", dispatch=sent.append)
                assert entered.wait(WAIT)
                coordinator.submit(LATE)
                assert _rows(core) == [*expected, ("user", LATE)]
                assert LATE not in gated and not future.done()
            finally:
                release.set()
            assert future.result(WAIT) is True
            assert late_saved.wait(WAIT)

    expected.extend([("user", LATE), ("assistant", "首轮发言")])
    assert _rows(core) == expected
    assert gated == ([OLD, LATE] if catchup else [LATE])
    assert core.store.get_state(PENDING_INBOX_KEY) == str(late_id)
    assert sent == [OutboundMessage("首轮发言")]
    (_, history, dynamic), = core.client.call_log
    assert LATE not in dynamic and all(LATE not in row["text"] for row in history)
    if catchup:
        assert _timeline(dynamic).count(OLD) == 1
    before = core.raw_log.path.read_bytes()

    with closing(TurnCoordinator(core, gate=lambda turn: True)) as restored:
        assert restored._enqueue_catchup(dispatch=sent.append).result(WAIT) is True
        assert core.store.get_state(PENDING_INBOX_KEY) == "0"
        assert restored._enqueue_catchup(dispatch=sent.append).result(WAIT) is False
    with closing(TurnCoordinator(core, gate=lambda turn: True)) as restarted:
        assert restarted._enqueue_catchup(dispatch=sent.append).result(WAIT) is False

    assert core.client.calls == 2
    timeline = _timeline(core.client.call_log[1][2])
    assert timeline.count(LATE) == 1
    assert OLD not in timeline and "首轮发言" not in timeline
    assert sent == [OutboundMessage("首轮发言"), OutboundMessage("重启后补答")]
    assert core.raw_log.path.read_bytes().startswith(before)
    assert _rows(core) == [*expected, ("assistant", "重启后补答")]
    assert core.store.get_state(PENDING_INBOX_KEY) == "0"


@pytest.mark.parametrize(
    "queued", [("留言甲", "留言乙"), ("留言甲", "留言乙", "留言丙")],
    ids=["one-ordinary-reply", "multiple-ordinary-replies"],
)
def test_restart_crosses_replies_that_did_not_cover_last_input(make_core, monkeypatch, queued):
    answered, pending = queued[:-1], queued[-1]
    replies = ("旧留言补答", *(f"普通回复{i}" for i in range(len(answered))))
    core = make_core(replies=(*replies, "重启后补答"), clock=_clock)
    entered, release = Event(), Event()
    old_saved, pending_saved = Event(), Event()
    pending_id = str(1 + len(queued))  # 旧留言及所有新输入先于任何回复落盘。
    marker_key = f"{PENDING_INBOX_KEY}.proactive_ids"
    gated, sent = [], []
    generate = core._generate_host_turn
    write = core.store.set_state

    def blocked(request, **kwargs):
        entered.set()
        if not release.wait(WAIT):
            raise TimeoutError("补课生成未获放行")
        return generate(request, **kwargs)

    def gate(turn):
        gated.append(turn.text)
        return turn.text in answered

    def record(key, value):
        write(key, value)
        if key == PENDING_INBOX_KEY:
            if value == "1":
                old_saved.set()
            elif value == pending_id:
                pending_saved.set()

    users = [("user", text) for text in (OLD, *queued)]
    with monkeypatch.context() as patch:
        patch.setattr(core, "_generate_host_turn", blocked)
        patch.setattr(core.store, "set_state", record)
        with closing(TurnCoordinator(core, base_window=0, gate=gate)) as coord:
            try:
                coord.submit(OLD)
                assert old_saved.wait(WAIT)
                future = coord._enqueue_catchup(dispatch=sent.append)
                assert entered.wait(WAIT)
                for text in queued:
                    coord.submit(text)
                assert _rows(core) == users
                assert gated == [OLD] and not future.done()
            finally:
                release.set()
            assert future.result(WAIT) is True
            assert pending_saved.wait(WAIT)

    assert gated == [OLD, *queued]
    expected = users + [("assistant", text) for text in replies]
    assert _rows(core) == expected
    assert core.store.get_state(PENDING_INBOX_KEY) == pending_id
    assert core.store.get_state(marker_key)
    before = core.raw_log.path.read_bytes()

    with closing(TurnCoordinator(core, gate=lambda turn: True)) as restored:
        assert restored._enqueue_catchup(dispatch=sent.append).result(WAIT) is True
        assert core.store.get_state(PENDING_INBOX_KEY) == "0"
        assert not core.store.get_state(marker_key)
    with closing(TurnCoordinator(core, gate=lambda turn: True)) as restarted:
        assert restarted._enqueue_catchup(dispatch=sent.append).result(WAIT) is False

    assert core.client.calls == len(replies) + 1
    timeline = _timeline(core.client.call_log[-1][2])
    assert timeline.count(pending) == 1
    assert all(text not in timeline for text in (OLD, *answered, *replies))
    assert sent == [OutboundMessage("旧留言补答"), OutboundMessage("重启后补答")]
    assert core.raw_log.path.read_bytes().startswith(before)
    assert _rows(core) == [*expected, ("assistant", "重启后补答")]


def _persist_denied(core, coord, monkeypatch, *texts):
    saved = Event()
    write = core.store.set_state

    def record(key, value):
        write(key, value)
        if key == PENDING_INBOX_KEY and value == "1":
            saved.set()

    with monkeypatch.context() as patch:
        patch.setattr(core.store, "set_state", record)
        for text in texts:
            saved.clear()
            coord.submit(text)
            assert saved.wait(WAIT)
    assert core.store.get_state(PENDING_INBOX_KEY) == "1"
    assert _rows(core) == [("user", text) for text in texts]


@pytest.mark.parametrize("prior", [False, True], ids=["first-marker", "extend-marker"])
def test_failed_proactive_marker_preserves_pending_across_restarts(make_core, monkeypatch, caplog, prior):
    replies = ("已发主动消息",) if prior else ()
    core = make_core(replies=(*replies, "未发主动消息", "完整补答"), clock=_clock)
    sent, attempted = [], []
    secret = "sk-" + "private" * 5
    write = core.store.set_state

    def fail_marker(key, value):
        if key == MARKERS and value:
            attempted.append(value)
            raise OSError(secret)
        write(key, value)

    with closing(TurnCoordinator(core, base_window=0, gate=lambda turn: False)) as coord:
        _persist_denied(core, coord, monkeypatch, OLD, LATE)
        if prior:
            assert coord._enqueue_proactive("首次提醒", dispatch=sent.append).result(WAIT) is True
        marker = core.store.get_state(MARKERS)
        assert bool(marker) is prior
        before = core.raw_log.path.read_bytes()
        caplog.clear()
        with monkeypatch.context() as patch:
            patch.setattr(core.store, "set_state", fail_marker)
            future = coord._enqueue_proactive("私密提醒", dispatch=sent.append)
            assert future.result(WAIT) is False

    assert attempted and attempted[0] != marker
    warning, = caplog.records
    assert warning.levelno >= logging.WARNING and warning.getMessage() == "Host turn commit failed"
    assert warning.exc_info is None
    assert all(text not in caplog.text for text in (secret, OLD, LATE, "私密提醒", "未发主动消息"))
    assert core.raw_log.path.read_bytes() == before
    assert core.store.get_state(PENDING_INBOX_KEY) == "1"
    assert (core.store.get_state(MARKERS) or "") == (marker or "")
    expected = [("user", OLD), ("user", LATE)] + [("assistant", text) for text in replies]
    assert _rows(core) == expected
    delivered = [OutboundMessage(text) for text in replies]
    assert sent == delivered

    with closing(TurnCoordinator(core, gate=lambda turn: True)) as restored:
        assert restored._enqueue_catchup(dispatch=sent.append).result(WAIT) is True
        assert core.store.get_state(PENDING_INBOX_KEY) == "0"
        assert not core.store.get_state(MARKERS)
        assert restored._enqueue_catchup(dispatch=sent.append).result(WAIT) is False
    with closing(TurnCoordinator(core, gate=lambda turn: True)) as restarted:
        assert restarted._enqueue_catchup(dispatch=sent.append).result(WAIT) is False
    assert core.client.calls == len(replies) + 2
    timeline = _timeline(core.client.call_log[-1][2])
    assert timeline.count(OLD) == timeline.count(LATE) == 1
    assert timeline.index(OLD) < timeline.index(LATE)
    assert "已发主动消息" not in timeline and "未发主动消息" not in timeline
    assert sent == [*delivered, OutboundMessage("完整补答")]
    assert core.raw_log.path.read_bytes().startswith(before)
    assert _rows(core) == [*expected, ("assistant", "完整补答")]


def test_failed_proactive_append_does_not_mark_reused_ordinary_reply_id(make_core, monkeypatch):
    core = make_core(replies=("未落盘主动消息", "只答新留言"), clock=_clock)
    sent, reserved = [], []
    append = core.raw_log.append

    def fail_assistant(role, text, *args, **kwargs):
        if role == "assistant":
            reserved.append(core.store.get_state(MARKERS))
            raise RawLogError("模拟追加失败")
        return append(role, text, *args, **kwargs)

    with closing(TurnCoordinator(core, base_window=0, gate=lambda turn: False)) as coord:
        _persist_denied(core, coord, monkeypatch, OLD)
        with monkeypatch.context() as patch:
            patch.setattr(core.raw_log, "append", fail_assistant)
            assert coord._enqueue_proactive("内部提醒", dispatch=sent.append).result(WAIT) is False
    marker, = reserved
    assert marker and marker.partition(":")[0] == "2"
    assert not sent and _rows(core) == [("user", OLD)]
    assert core.store.get_state(PENDING_INBOX_KEY) == "1"

    # 普通回复复用预留 ID，模拟落盘之后、水位更新之前退出，恢复时不能越过它。
    core.commit(None, "普通回复")
    assert core.raw_log.read_all()[-1].msg_id == 2
    core.ingest_user(LATE, None)
    with closing(TurnCoordinator(core, gate=lambda turn: True)) as restored:
        assert restored._enqueue_catchup(dispatch=sent.append).result(WAIT) is True
        assert restored._enqueue_catchup(dispatch=sent.append).result(WAIT) is False
    timeline = _timeline(core.client.call_log[-1][2])
    assert timeline.count(LATE) == 1 and OLD not in timeline
    assert core.client.calls == 2
    assert sent == [OutboundMessage("只答新留言")]
    assert _rows(core) == [
        ("user", OLD), ("assistant", "普通回复"), ("user", LATE), ("assistant", "只答新留言"),
    ]
    assert core.store.get_state(PENDING_INBOX_KEY) == "0"
    assert not core.store.get_state(MARKERS)


def test_restart_stops_at_ordinary_reply_even_with_newer_pending_input(make_core):
    core = make_core(replies=("普通回复", "只答新留言"), clock=_clock)
    replied = Event()
    with closing(TurnCoordinator(core, base_window=0, on_reply=lambda text: replied.set())) as coord:
        coord.submit(OLD)
        assert replied.wait(WAIT)
    core.ingest_user(LATE, None)
    # 模拟水位滞后：恢复应保留回复后的未答输入，但不能越过普通回复。
    core.store.set_state(PENDING_INBOX_KEY, "1")
    sent = []
    with closing(TurnCoordinator(core, gate=lambda turn: True)) as restored:
        assert restored._enqueue_catchup(dispatch=sent.append).result(WAIT) is True
    timeline = _timeline(core.client.call_log[-1][2])
    assert timeline.count(LATE) == 1 and OLD not in timeline
    assert sent == [OutboundMessage("只答新留言")]
    assert _rows(core) == [
        ("user", OLD), ("assistant", "普通回复"), ("user", LATE), ("assistant", "只答新留言"),
    ]
    assert core.store.get_state(PENDING_INBOX_KEY) == "0"
