"""补课中并发提交：通知完成顺序不能改变已落盘的消息顺序。"""

from threading import Event, Thread

import pytest

from app.mod_host import OutboundMessage, PENDING_INBOX_KEY
from app.session import TurnCoordinator
from tests.test_core import _clock, make_core  # noqa: F401


WAIT = 5


@pytest.mark.parametrize("fail_first", [False, True], ids=["normal", "notification-error"])
def test_catchup_waits_for_earlier_submit_before_processing_later_one(
    make_core, monkeypatch, caplog, fail_first,
):
    core = make_core(replies=("补课回答", "答甲", "答乙"), clock=_clock)
    core.raw_log.append("user", "离线留言")
    core.store.set_state(PENDING_INBOX_KEY, "1")
    generating, resume_generation = Event(), Event()
    notifying, resume_notification = Event(), Event()
    worker_waiting, replied = Event(), Event()
    notifications, sent, trace, errors = [], [], [], []
    generate = core._generate_host_turn

    def blocked_generation(request, **kwargs):
        generating.set()
        if not resume_generation.wait(3 * WAIT):
            raise TimeoutError("补课未放行")
        return generate(request, **kwargs)

    def notify(text):
        notifications.append(text)
        if text == "新消息甲":
            notifying.set()
            if not resume_notification.wait(4 * WAIT):
                errors.append("甲通知未放行")
            if fail_first:
                raise RuntimeError("甲通知故障")

    def gate(turn):
        trace.append((turn.msg_ids, turn.text))
        return True

    def reply(text):
        trace.append(text)
        if text == "答乙":
            replied.set()

    def submit(text):
        try:
            coordinator.submit(text)
        except BaseException as exc:
            errors.append(exc)

    monkeypatch.setattr(core, "_generate_host_turn", blocked_generation)
    coordinator = TurnCoordinator(
        core, base_window=0, gate=gate, on_user_message=notify,
        on_reply=reply, on_error=errors.append,
    )
    first, second = [Thread(target=submit, args=(text,), daemon=True) for text in ("新消息甲", "新消息乙")]
    try:
        catchup = coordinator._enqueue_catchup(dispatch=sent.append)
        assert generating.wait(WAIT)
        # Future 完成早于下一次调度。只在生成已阻塞后安装探针，等工作线程
        # 真正检查完可运行队列并准备休眠，避免用短超时猜测乙是否抢跑。
        wait = coordinator._wakeup.wait

        def observe_wait(timeout=None):
            worker_waiting.set()
            return wait(timeout=timeout)

        monkeypatch.setattr(coordinator._wakeup, "wait", observe_wait)
        first.start()
        assert notifying.wait(WAIT)
        second.start()
        second.join(WAIT)
        assert not second.is_alive(), "乙应能独立完成通知和提交"
        assert not errors
        assert notifications == ["新消息甲", "新消息乙"]
        assert [(row.msg_id, row.text) for row in core.raw_log.read_all()] == [
            (1, "离线留言"), (2, "新消息甲"), (3, "新消息乙"),
        ]
        resume_generation.set()
        assert catchup.result(WAIT) is True
        assert worker_waiting.wait(WAIT), trace
        assert first.is_alive() and not errors
        assert trace == []
        assert core.client.calls == 1
        assert sent == [OutboundMessage("补课回答")]
        _, history, dynamic = core.client.call_log[0]
        assert dynamic.count("离线留言") == 1
        assert "新消息" not in dynamic + "".join(item["text"] for item in history)

        resume_notification.set()
        first.join(WAIT)
        assert not first.is_alive()
        assert replied.wait(WAIT), (trace, errors)
    finally:
        resume_notification.set()
        resume_generation.set()
        for thread in (first, second):
            if thread.ident is not None:
                thread.join(WAIT)
        # close 内部无超时地 join 工作线程，测试自身必须能报告卡死。
        closer = Thread(target=coordinator.close, daemon=True)
        closer.start()
        closer.join(WAIT)
        assert not any(t.is_alive() for t in (first, second, closer, coordinator._worker))

    assert not errors
    failures = [r for r in caplog.records if "on_user_message callback failed" in r.getMessage()]
    assert len(failures) == int(fail_first)
    assert trace == [((2,), "新消息甲"), "答甲", ((3,), "新消息乙"), "答乙"]
    assert core.client.calls == 3
    assert [(row.role, row.text) for row in core.raw_log.read_all()] == [
        ("user", "离线留言"), ("user", "新消息甲"), ("user", "新消息乙"),
        ("assistant", "补课回答"), ("assistant", "答甲"), ("assistant", "答乙"),
    ]
    assert core.store.get_state(PENDING_INBOX_KEY) == "0"


def _observe_shutdown(coordinator, monkeypatch):
    closing, waiting = Event(), Event()
    wakeup = coordinator._wakeup
    signal, wait = wakeup.set, wakeup.wait

    def observe_signal():
        signal()
        if coordinator._stop:
            closing.set()

    def observe_wait(timeout=None):
        # 关闭信号已消费，工作线程正在等最后一个提交发布或失败。
        if coordinator._stop and not wakeup.is_set():
            waiting.set()
        return wait(timeout=timeout)

    monkeypatch.setattr(wakeup, "set", observe_signal)
    monkeypatch.setattr(wakeup, "wait", observe_wait)
    return closing, waiting


def _thread(target, errors, *args):
    def run():
        try:
            target(*args)
        except BaseException as exc:
            errors.append(exc)

    return Thread(target=run, daemon=True)


def _finish_close(coordinator, closer, *submitters):
    if closer.ident is None:
        closer.start()
    threads = (*submitters, closer, coordinator._worker)
    for thread in threads:
        if thread.ident is not None:
            thread.join(WAIT)
    assert not any(thread.is_alive() for thread in threads), "关闭未能排空提交并退出"


def test_close_drains_out_of_order_notifications_during_catchup(make_core, monkeypatch):
    core = make_core(clock=_clock)
    core.raw_log.append("user", "离线留言")
    core.store.set_state(PENDING_INBOX_KEY, "1")
    generating, resume_generation = Event(), Event()
    notifying, resume_notification = Event(), Event()
    notifications, gated, errors = [], [], []

    def generate(request, **kwargs):
        generating.set()
        if not resume_generation.wait(4 * WAIT):
            errors.append("补课未放行")
        return None

    def notify(text):
        notifications.append(text)
        if text == "甲":
            notifying.set()
            if not resume_notification.wait(5 * WAIT):
                errors.append("甲通知未放行")

    def gate(turn):
        gated.append((turn.msg_ids, turn.text))
        return False

    monkeypatch.setattr(core, "_generate_host_turn", generate)
    coordinator = TurnCoordinator(
        core, base_window=0, gate=gate, on_user_message=notify, on_error=errors.append,
    )
    closing, waiting = _observe_shutdown(coordinator, monkeypatch)
    first, second = [_thread(coordinator.submit, errors, text) for text in ("甲", "乙")]
    closer = _thread(coordinator.close, errors)
    try:
        catchup = coordinator._enqueue_catchup(dispatch=lambda message: None)
        assert generating.wait(WAIT)
        first.start()
        assert notifying.wait(WAIT)
        second.start()
        second.join(WAIT)
        assert not second.is_alive() and not errors
        assert notifications == ["甲", "乙"]
        assert [(row.msg_id, row.text) for row in core.raw_log.read_all()] == [
            (1, "离线留言"), (2, "甲"), (3, "乙"),
        ]
        closer.start()
        assert closing.wait(WAIT)
        coordinator.submit("关闭中")
        resume_generation.set()
        assert catchup.result(WAIT) is False
        assert waiting.wait(WAIT), "关闭时应等待甲发布"
        assert closer.is_alive() and first.is_alive() and gated == []
    finally:
        resume_generation.set()
        resume_notification.set()
        _finish_close(coordinator, closer, first, second)

    coordinator.submit("关闭后")
    assert not errors
    assert notifications == ["甲", "乙"]
    assert gated == [((2,), "甲"), ((3,), "乙")]
    assert [row.text for row in core.raw_log.read_all()] == ["离线留言", "甲", "乙"]


def test_notification_can_close_and_still_publish_its_own_input(make_core):
    core = make_core(clock=_clock)
    returned = Event()
    gated, errors = [], []

    def notify(text):
        coordinator.close()
        returned.set()

    def gate(turn):
        gated.append((turn.msg_ids, turn.text))
        return False

    coordinator = TurnCoordinator(
        core, base_window=0, gate=gate, on_user_message=notify, on_error=errors.append,
    )
    submitter = _thread(coordinator.submit, errors, "甲")
    closer = _thread(coordinator.close, errors)
    try:
        submitter.start()
        assert returned.wait(WAIT), "通知重入 close 不应等待自身发布"
        submitter.join(WAIT)
        coordinator._worker.join(WAIT)
        assert not submitter.is_alive() and not coordinator._worker.is_alive()
    finally:
        _finish_close(coordinator, closer, submitter)
    assert not errors
    assert gated == [((1,), "甲")]
    assert core.store.get_state(PENDING_INBOX_KEY) == "1"


def test_close_wakes_when_last_accepted_ingest_fails(make_core, monkeypatch):
    core = make_core(clock=_clock)
    ingesting, release = Event(), Event()
    failures, errors, notifications = [], [], []
    failure = OSError("写入失败")

    def fail_ingest(text, media):
        ingesting.set()
        if not release.wait(4 * WAIT):
            raise TimeoutError("写入未放行")
        raise failure

    monkeypatch.setattr(core, "ingest_user", fail_ingest)
    coordinator = TurnCoordinator(
        core, base_window=0, on_user_message=notifications.append, on_error=errors.append,
    )
    closing, waiting = _observe_shutdown(coordinator, monkeypatch)
    submitter = _thread(coordinator.submit, failures, "甲")
    closer = _thread(coordinator.close, errors)
    try:
        submitter.start()
        assert ingesting.wait(WAIT)
        closer.start()
        assert closing.wait(WAIT)
        assert waiting.wait(WAIT), "工作线程应等待已接受的写入完成"
        assert closer.is_alive()
    finally:
        release.set()
        _finish_close(coordinator, closer, submitter)
    assert failures == [failure]
    assert not errors and not notifications
    assert not core.raw_log.read_all()
