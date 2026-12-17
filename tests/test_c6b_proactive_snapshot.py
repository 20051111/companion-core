"""主动回合应跳过未处理输入，但保留在该输入之后落盘的已完成回复。"""

from threading import Event

import pytest

from app.mod_host import OutboundMessage
from app.session import TurnCoordinator
from tests.test_c6b_concurrent_fifo import WAIT, _finish_close, _thread
from tests.test_core import _clock, _strip_history_item, make_core  # noqa: F401


@pytest.mark.parametrize("hold_notification", [False, True], ids=["published", "notifying"])
def test_proactive_snapshot_keeps_completed_reply_across_queued_input(
    make_core, monkeypatch, hold_notification,
):
    brief, scene = "仅当次内部简报", "  custom/交错:42  "
    core = make_core(replies=("答甲", "主动发言", "答乙"), clock=_clock)
    generating, release_generation = Event(), Event()
    notifying, release_notification = Event(), Event()
    finished = Event()
    turns, deliveries, errors = [], [], []
    chat = core.client.chat

    def blocked_chat(*args, **kwargs):
        if not generating.is_set():
            generating.set()
            if not release_generation.wait(3 * WAIT):
                raise TimeoutError("甲生成未放行")
        return chat(*args, **kwargs)

    def notify(text):
        if text == "消息乙":
            notifying.set()
            if hold_notification and not release_notification.wait(4 * WAIT):
                errors.append("乙通知未放行")

    def gate(turn):
        turns.append((turn.msg_ids, turn.text))
        return True

    def reply(text):
        deliveries.append(text)
        if text == "答乙":
            finished.set()

    monkeypatch.setattr(core.client, "chat", blocked_chat)
    coordinator = TurnCoordinator(
        core, base_window=0, gate=gate, on_user_message=notify,
        on_reply=reply, on_error=errors.append,
    )
    second = _thread(coordinator.submit, errors, "消息乙")
    closer = _thread(coordinator.close, errors)
    try:
        coordinator.submit("消息甲")
        assert generating.wait(WAIT), errors
        proactive = coordinator._enqueue_proactive(brief, scene=scene, dispatch=deliveries.append)
        second.start()
        assert notifying.wait(WAIT), errors
        if not hold_notification:
            second.join(WAIT)
            assert not second.is_alive() and not errors
        assert [(r.msg_id, r.text) for r in core.raw_log.read_all()] == [(1, "消息甲"), (2, "消息乙")]
        assert not proactive.done()
        release_generation.set()
        assert proactive.result(WAIT) is True, errors
        if hold_notification:
            assert second.is_alive() and turns == [((1,), "消息甲")]
        release_notification.set()
        assert finished.wait(WAIT), errors
    finally:
        release_generation.set()
        release_notification.set()
        _finish_close(coordinator, closer, second)

    assert not errors
    assert turns == [((1,), "消息甲"), ((2,), "消息乙")]
    assert deliveries == ["答甲", OutboundMessage("主动发言", (), scene), "答乙"]
    assert [(r.msg_id, r.role, r.text) for r in core.raw_log.read_all()] == [
        (1, "user", "消息甲"), (2, "user", "消息乙"), (3, "assistant", "答甲"),
        (4, "assistant", "主动发言"), (5, "assistant", "答乙"),
    ]
    first, (header, history, dynamic), last = core.client.call_log
    assert header == first[0] == last[0] == core.context_builder.system_instruction
    assert brief not in header and dynamic.count(brief) == 1
    assert "消息乙" not in header + dynamic
    assert [_strip_history_item(item) for item in history] == [
        {"role": "user", "text": "消息甲"}, {"role": "assistant", "text": "答甲"},
    ]
    assert "消息甲" in first[2] and "消息乙" in last[2]
    assert brief not in first[2] + last[2]
