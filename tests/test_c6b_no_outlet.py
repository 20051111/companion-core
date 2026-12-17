"""C6b：缺少出站回调不能等同于回调已执行并返回 None。"""

import logging
from contextlib import closing
from unittest.mock import Mock

import pytest

from app.mod_host import OutboundMessage
from app.session import TurnCoordinator
from tests.test_core import _clock, make_core  # noqa: F401


WAIT = 5
BRIEF = "仅内部可见的提醒"
PENDING = "私密离线留言"
SCENE = "内部场景标记"


def _snapshot(core):
    path = core.raw_log.path
    return path.read_bytes() if path.exists() else None


def _request(coordinator, kind, dispatch=None):
    if kind == "catchup":
        future = coordinator._enqueue_catchup(scene=SCENE, dispatch=dispatch)
    else:
        future = coordinator._enqueue_proactive(BRIEF, scene=SCENE, dispatch=dispatch)
    return future.result(WAIT)


@pytest.mark.parametrize("kind", ["proactive", "catchup"])
def test_missing_outlet_fails_before_generation_and_allows_retry(make_core, caplog, kind):
    core = make_core(replies=("重试回复", "普通回复"), clock=_clock)
    expected = []
    if kind == "catchup":
        core.raw_log.append("user", PENDING)
        core.store.set_state("pending_inbox", "1")
        expected.append(("user", PENDING))
    before = _snapshot(core)
    watermark = core.store.get_state("pending_inbox")
    sent = []
    errors = []
    with closing(TurnCoordinator(core, base_window=0, gate=lambda turn: True,
                                 now=_clock, on_error=errors.append)) as coordinator:
        caplog.clear()
        with caplog.at_level(logging.DEBUG):
            assert _request(coordinator, kind) is False
        record, = caplog.records
        assert record.levelno >= logging.WARNING
        assert all(private not in caplog.text for private in (BRIEF, PENDING, SCENE))
        assert core.client.calls == 0
        assert _snapshot(core) == before
        assert core.store.get_state("pending_inbox") == watermark

        assert _request(coordinator, kind, sent.append) is True
        if kind == "catchup":
            assert core.store.get_state("pending_inbox") == "0"
            assert _request(coordinator, kind, sent.append) is False
        assert sent == [OutboundMessage("重试回复", (), SCENE)]
        assert core.client.calls == 1
        coordinator.submit("普通输入")
        coordinator.barrier()
    assert not errors
    assert core.client.calls == 2
    assert [(row.role, row.text) for row in core.raw_log.read_all()] == expected + [
        ("assistant", "重试回复"), ("user", "普通输入"), ("assistant", "普通回复"),
    ]


@pytest.mark.parametrize("explicit", [True, False], ids=["dispatch-first", "on-reply"])
def test_called_outlet_returning_none_is_success(make_core, caplog, explicit):
    core = make_core(replies=("主动回复",), clock=_clock)
    dispatch = Mock(return_value=None)
    on_reply = Mock(return_value=None)
    with closing(TurnCoordinator(core, now=_clock, on_reply=on_reply)) as coordinator:
        caplog.clear()
        assert _request(coordinator, "proactive", dispatch if explicit else None) is True
    if explicit:
        dispatch.assert_called_once_with(OutboundMessage("主动回复", (), SCENE))
        on_reply.assert_not_called()
    else:
        on_reply.assert_called_once_with("主动回复")
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert core.client.calls == 1
    assert [(row.role, row.text) for row in core.raw_log.read_all()] == [("assistant", "主动回复")]


def test_empty_catchup_without_outlet_is_silent(make_core, caplog):
    core = make_core(clock=_clock)
    before = _snapshot(core)
    watermark = core.store.get_state("pending_inbox")
    with closing(TurnCoordinator(core, now=_clock, gate=lambda turn: True)) as coordinator:
        caplog.clear()
        with caplog.at_level(logging.DEBUG):
            assert _request(coordinator, "catchup") is False
    assert not caplog.records
    assert core.client.calls == 0
    assert _snapshot(core) == before
    assert core.store.get_state("pending_inbox") == watermark
