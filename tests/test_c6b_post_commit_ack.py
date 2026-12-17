"""C6b：普通回复提交后的水位确认失败，不得吞掉已落盘回复，也不得阻塞后续回合。

故障只在 assistant 行**已经真正落盘之后**的确认阶段注入：append 之前的预留写入一律放行，
因此不会误伤写前预留（跨回合恢复仍然依赖它）。
"""

import logging
from contextlib import closing
from threading import Event

import pytest

from app.mod_host import PENDING_INBOX_KEY
from app.session import TurnCoordinator
from tests.test_core import _clock, make_core  # noqa: F401


WAIT = 5
SECRET = "sk-" + "post-commit-ack" * 3
MARKERS = f"{PENDING_INBOX_KEY}.proactive_ids"
OLD = "被闸门拒绝的旧留言"
NEW = "放行后的普通输入"
LATE = "生成期间到达的晚到留言"
REPLY = "普通回合的已提交回复"
CATCHUP = "重启后的统一补答"
FOLLOW = "后续回合的回复"
MAX_ATTEMPTS = 12
FAULT_LIMIT = 25


def _rows(core):
    return [(row.role, row.text) for row in core.raw_log.read_all()]


def _state(core):
    return core.store.get_state(PENDING_INBOX_KEY), core.store.get_state(MARKERS)


def _timeline(dynamic):
    _, start, body = dynamic.partition("&lt;catchup_timeline&gt;")
    timeline, end, _ = body.partition("&lt;/catchup_timeline&gt;")
    assert start and end
    return timeline


class _AckFault:
    """只在确认阶段（assistant 行落盘之后）注入 set_state 故障。"""

    def __init__(self, core, *, persistent):
        self.persistent = persistent  # None = 不注入；False = 首次失败；True = 持续失败
        self.armed = False
        self.closed = False
        self.pre_writes = 0
        self.attempts = 0
        self.failures = 0
        self._write = core.store.set_state
        self._append = core.raw_log.append

    def append(self, *args, **kwargs):
        row = self._append(*args, **kwargs)
        role = args[0] if args else kwargs.get("role")
        if role == "assistant":
            self.armed = True
        return row

    def set_state(self, key, value):
        if not self.armed:
            self.pre_writes += 1  # 预留阶段：绝不放故障进去
            return self._write(key, value)
        if self.closed or self.persistent is None:
            return self._write(key, value)
        self.attempts += 1
        # FAULT_LIMIT 只是防死循环的安全阀：超过它就不再抛错，交给断言判定「有界」。
        if (self.persistent or not self.failures) and self.attempts <= FAULT_LIMIT:
            self.failures += 1
            raise OSError(SECRET)
        return self._write(key, value)


def _run(core, monkeypatch, caplog, *, late, persistent):
    fault = _AckFault(core, persistent=persistent)
    events, errors, sent, gated = [], [], [], []
    entered, release = Event(), Event()
    block = {"on": late}
    chat = core.client.chat

    def gate(turn):
        gated.append(turn.text)
        if fault.armed:
            fault.closed = True  # 确认阶段已结束：后续写入（如下一批的拒绝存档）不再注入
        return turn.text not in (OLD, LATE)

    def lifecycle(name, args):
        events.append(name)

    def on_reply(text):
        events.append(("reply", text))
        sent.append(text)

    def blocked_chat(**kwargs):
        if block["on"]:
            block["on"] = False
            entered.set()
            if not release.wait(WAIT):
                raise TimeoutError("宿主生成未获放行")
        return chat(**kwargs)

    caplog.clear()
    with monkeypatch.context() as patch:
        patch.setattr(core.raw_log, "append", fault.append)
        patch.setattr(core.store, "set_state", fault.set_state)
        patch.setattr(core.client, "chat", blocked_chat)
        with closing(TurnCoordinator(
            core, base_window=0, gate=gate, on_reply=on_reply,
            on_error=errors.append, lifecycle=lifecycle,
        )) as coord:
            coord.submit(OLD)
            coord.barrier()
            assert gated == [OLD] and core.client.calls == 0
            assert _rows(core) == [("user", OLD)]
            coord.submit(NEW)
            if late:
                try:
                    assert entered.wait(WAIT)
                    coord.submit(LATE)
                    assert _rows(core) == [("user", OLD), ("user", NEW), ("user", LATE)]
                finally:
                    release.set()
            coord.barrier()
            fault.closed = True

    return {
        "rows": _rows(core),
        "events": list(events),
        "errors": list(errors),
        "sent": list(sent),
        "gated": list(gated),
        "state": _state(core),
        "calls": core.client.calls,
        "warnings": [record for record in caplog.records if record.levelno >= logging.WARNING],
        "log_text": caplog.text,
        "fault": fault,
    }


@pytest.mark.parametrize("late", [False, True], ids=["no-late", "late"])
@pytest.mark.parametrize("mode", ["first", "persistent"], ids=["first", "persistent"])
def test_ordinary_reply_survives_post_commit_ack_failure(make_core, monkeypatch, caplog, late, mode):
    model_replies = (REPLY, CATCHUP, FOLLOW) if late else (REPLY, FOLLOW)
    control = make_core("control", replies=model_replies, clock=_clock)
    expected = _run(control, monkeypatch, caplog, late=late, persistent=None)
    assert expected["warnings"] == []
    assert expected["errors"] == [] and expected["sent"] == [REPLY]

    core = make_core("faulted", replies=model_replies, clock=_clock)
    observed = _run(core, monkeypatch, caplog, late=late, persistent=(mode == "persistent"))
    fault = observed["fault"]

    # 1) 已提交回复恰一次落盘，历史行未被改写或重排。
    want = [("user", OLD), ("user", NEW)]
    if late:
        want.append(("user", LATE))
    want.append(("assistant", REPLY))
    assert observed["rows"] == want
    assert observed["rows"] == expected["rows"]
    assert observed["calls"] == 1  # 没有因为确认失败而重复生成

    # 2) on_turn_end 与 on_reply 按序各一次，且没有被错误通知替代。
    assert observed["errors"] == []
    assert observed["sent"] == [REPLY]
    assert observed["events"].count("on_turn_end") == 1
    assert observed["events"].count(("reply", REPLY)) == 1
    assert observed["events"].index("on_turn_end") < observed["events"].index(("reply", REPLY))
    assert observed["gated"] == ([OLD, NEW, LATE] if late else [OLD, NEW])

    # 3) 持久化重试有界，且预留阶段（append 之前）没有被误伤。
    assert fault.armed
    assert 1 <= fault.failures
    assert fault.attempts <= MAX_ATTEMPTS
    if mode == "first":
        assert fault.failures == 1
        assert observed["state"] == expected["state"]  # 重试后与无故障基线一致
    if late:
        assert fault.pre_writes >= 1  # 写前预留真实发生过且未被注入故障

    # 4) 恰一条脱敏日志。
    assert len(observed["warnings"]) == 1
    assert SECRET not in observed["log_text"]
    for token in (OLD, NEW, LATE, REPLY, CATCHUP, FOLLOW):
        assert token not in observed["log_text"]

    # 5) 重建协调器：不重放已答积压；晚到输入只恢复未覆盖后缀；后续回合仍可处理。
    dispatched, replies, errors = [], [], []
    with closing(TurnCoordinator(
        core, base_window=0, gate=lambda turn: True,
        on_reply=replies.append, on_error=errors.append,
    )) as restored:
        calls_before_catchup = core.client.calls
        outcome = restored._enqueue_catchup(dispatch=dispatched.append).result(WAIT)
        if late:
            assert outcome is True
            timeline = _timeline(core.client.call_log[-1][2])
            assert timeline.count(LATE) == 1
            assert all(text not in timeline for text in (OLD, NEW, REPLY))
            assert dispatched and dispatched[0].text == CATCHUP
            assert restored._enqueue_catchup(dispatch=dispatched.append).result(WAIT) is False
        else:
            assert outcome is False
            assert dispatched == []
            assert core.client.calls == calls_before_catchup

        before_rows = _rows(core)
        before_bytes = core.raw_log.path.read_bytes()
        restored.submit(FOLLOW)
        restored.barrier()
        rows = _rows(core)
        assert rows[:len(before_rows)] == before_rows
        assert core.raw_log.path.read_bytes().startswith(before_bytes)
        assert ("user", FOLLOW) in rows
        assert any(role == "assistant" for role, _ in rows[len(before_rows):])
        assert errors == []
        assert FOLLOW in replies
